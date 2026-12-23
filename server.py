"""Multi-account OpenAI-compatible Gemini Web API server with Tool Calling and load balancing."""

from __future__ import annotations

import base64
import importlib
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests import AsyncSession
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from profiles import (
    BASE_DIR,
    COOKIES_CACHE_DIR,
    create_profile,
    import_firefox_to_profile,
    list_profiles,
    load_global_config,
)

os.environ["GEMINI_COOKIE_PATH"] = str(COOKIES_CACHE_DIR)

from pool import AccountPool  # noqa: E402

CONFIG = load_global_config()
requested_thinking_level: ContextVar[int | None] = ContextVar("requested_thinking_level", default=None)

_original_stream = AsyncSession.stream


def thinking_level_stream(self, *args, **kwargs):
    level = requested_thinking_level.get()
    is_generate = len(args) >= 2 and str(args[1]).endswith("/StreamGenerate")
    if level is None or not is_generate:
        return _original_stream(self, *args, **kwargs)

    form = kwargs.get("data")
    if not isinstance(form, dict) or not isinstance(form.get("f.req"), str):
        raise ValueError("Cannot apply thinking level to Gemini generation request")

    envelope = json.loads(form["f.req"])
    request_body = json.loads(envelope[1])
    request_body[80] = level
    envelope[1] = json.dumps(request_body)
    form["f.req"] = json.dumps(envelope)

    headers = kwargs.get("headers")
    header_key = "x-goog-ext-525001261-jspb"
    if isinstance(headers, dict) and header_key in headers:
        model_header = json.loads(headers[header_key])
        if len(model_header) <= 15:
            raise ValueError("Gemini model header has no thinking-level slot")
        model_header[15] = level
        headers[header_key] = json.dumps(model_header)

    return _original_stream(self, *args, **kwargs)


AsyncSession.stream = thinking_level_stream


class GoogleSession(AsyncSession):
    async def get(self, url, **kwargs):
        # Validate redirect destinations explicitly so a local proxy remains usable.
        kwargs["allow_redirects"] = False
        for _ in range(10):
            parsed = urlsplit(str(url))
            hostname = parsed.hostname or ""
            if parsed.scheme != "https" or not (hostname == "google.com" or hostname.endswith(".google.com")):
                raise ValueError("Unexpected Gemini redirect destination")
            response = await super().get(url, **kwargs)
            if response.status_code not in (301, 302, 303, 307, 308):
                return response
            location = response.headers.get("location")
            if not location:
                return response
            url = urljoin(str(url), location)
        raise ValueError("Too many Gemini redirects")


importlib.import_module("gemini_webapi.utils.get_access_token").AsyncSession = GoogleSession

pool = AccountPool(requested_thinking_level)


def _bootstrap_legacy_profile_if_needed() -> None:
    """If no profile exists yet and config.json has firefox_profile, auto-create 'default'."""
    if list_profiles():
        return
    ff_path = CONFIG.get("firefox_profile")
    if not ff_path:
        return
    try:
        create_profile("default", firefox_profile=ff_path, note="Auto-migrated from config.json")
        import_firefox_to_profile("default", ff_path)
        logging.info("Bootstrapped 'default' profile from legacy firefox_profile: %s", ff_path)
    except Exception:
        logging.warning("Legacy firefox_profile auto-bootstrap skipped", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _bootstrap_legacy_profile_if_needed()
    await pool.startup()
    try:
        yield
    finally:
        await pool.shutdown()


app = FastAPI(title="Gemini Web API (Multi-Profile)", lifespan=lifespan)


def authorize(authorization: str = Header(default="")):
    api_key = load_global_config().get("api_key", CONFIG.get("api_key", ""))
    if not api_key or not secrets.compare_digest(authorization, "Bearer " + api_key):
        raise HTTPException(401, "Invalid API token")


class Message(BaseModel):
    role: str
    content: str | list[dict] | None = None
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


def normalize_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not tools:
        return []
    tool_defs = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if item.get("type") == "function" and isinstance(item.get("function"), dict) else item
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        entry: dict[str, Any] = {
            "name": name.strip(),
            "description": fn.get("description") or "",
        }
        if isinstance(fn.get("parameters"), dict):
            entry["parameters"] = fn["parameters"]
        tool_defs.append(entry)
    return tool_defs


def build_tool_instructions(tool_defs: list[dict[str, Any]], tool_choice: str | dict[str, Any] | None) -> str:
    if not tool_defs or tool_choice == "none":
        return ""
    constraint = ""
    if tool_choice == "required":
        constraint = "\n- IMPORTANT: You MUST call at least one tool from Available tools. Do not reply with plain text only."
    elif isinstance(tool_choice, dict):
        fn = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else tool_choice
        fn_name = fn.get("name") if isinstance(fn, dict) else None
        if isinstance(fn_name, str) and fn_name.strip():
            constraint = f'\n- IMPORTANT: You MUST call the tool "{fn_name.strip()}". Do not call other tools.'
    spec = json.dumps(tool_defs, ensure_ascii=False, separators=(",", ":"))
    return (
        "# Tool Calling\n"
        "You have access to the following external tools. When you need to invoke a tool, output ONLY one or more "
        "fenced `tool_call` blocks in this exact JSON format:\n"
        "```tool_call\n"
        '{"name":"<tool_name>","arguments":{...}}\n'
        "```\n"
        "Rules:\n"
        "- Only call tools listed in Available tools, using their exact names and parameter schemas.\n"
        "- When calling tool(s), output ONLY the ```tool_call``` block(s) with no surrounding XML tags or extra text, "
        "and wait for `[Tool result ...]` before giving your final answer.\n"
        "- When you do NOT need to call any tool (or after receiving tool results and ready to answer), respond normally "
        "following the system instructions and do NOT output any ```tool_call``` block."
        f"{constraint}\n\n"
        f"Available tools:\n{spec}"
    )


def format_history_tool_call(tc: dict[str, Any]) -> str:
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
    name = fn.get("name", "")
    raw_args = fn.get("arguments", {})
    if isinstance(raw_args, str):
        try:
            args_obj = json.loads(raw_args)
        except json.JSONDecodeError:
            args_obj = raw_args
    else:
        args_obj = raw_args if raw_args is not None else {}
    payload = json.dumps({"name": name, "arguments": args_obj}, ensure_ascii=False)
    return f"```tool_call\n{payload}\n```"


def extract_tool_calls_from_payload(data: Any, allowed_names: set[str], strict_keys: bool = False) -> list[dict[str, Any]]:
    items = data if isinstance(data, list) else [data]
    extracted = []
    for item in items:
        if not isinstance(item, dict):
            return [] if strict_keys else extracted
        if strict_keys and not set(item.keys()).issubset({"name", "arguments", "args"}):
            return []
        name = item.get("name")
        if not isinstance(name, str) or name not in allowed_names:
            if strict_keys:
                return []
            continue
        raw_args = item.get("arguments", item.get("args", {}))
        if isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args)
                args_str = json.dumps(parsed_args, ensure_ascii=False)
            except json.JSONDecodeError:
                args_str = raw_args
        elif raw_args is None:
            args_str = "{}"
        else:
            args_str = json.dumps(raw_args, ensure_ascii=False)
        extracted.append({
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": args_str,
            },
        })
    return extracted


def parse_tool_calls(text: str, allowed_names: set[str]) -> tuple[str, list[dict[str, Any]]]:
    if not text or not allowed_names:
        return text, []

    tool_calls: list[dict[str, Any]] = []
    clean_parts: list[str] = []
    last_end = 0
    block_pattern = re.compile(r"```tool_call\s*\n(.*?)\n?```", re.DOTALL)
    for match in block_pattern.finditer(text):
        raw = match.group(1).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        parsed = extract_tool_calls_from_payload(data, allowed_names, strict_keys=False)
        if not parsed:
            continue
        clean_parts.append(text[last_end:match.start()])
        last_end = match.end()
        tool_calls.extend(parsed)
    if tool_calls:
        clean_parts.append(text[last_end:])
        return "".join(clean_parts).strip(), tool_calls

    json_pattern = re.compile(r"```(?:json)?\s*\n(.*?)\n?```", re.DOTALL)
    last_end = 0
    clean_parts = []
    for match in json_pattern.finditer(text):
        raw = match.group(1).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        parsed = extract_tool_calls_from_payload(data, allowed_names, strict_keys=True)
        if not parsed:
            continue
        clean_parts.append(text[last_end:match.start()])
        last_end = match.end()
        tool_calls.extend(parsed)
    if tool_calls:
        clean_parts.append(text[last_end:])
        return "".join(clean_parts).strip(), tool_calls

    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            data = None
        if data is not None:
            parsed = extract_tool_calls_from_payload(data, allowed_names, strict_keys=True)
            if parsed:
                return "", parsed

    return text, []


def build_prompt_and_files(
    messages: list[Message],
    tool_defs: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
):
    prompt_parts = []
    files = []
    temporary_paths = []
    tool_prompt = build_tool_instructions(tool_defs or [], tool_choice)
    if tool_prompt:
        prompt_parts.append(tool_prompt)
    elif tool_defs and tool_choice == "none":
        prompt_parts.append("IMPORTANT: Do NOT call any tools. Respond with text only.")

    multi = len(messages) > 1 or bool(tool_prompt)
    for message in messages:
        content = message.content
        text_chunks = []
        if isinstance(content, str):
            if content:
                text_chunks.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind in ("text", "input_text"):
                    text = str(part.get("text", ""))
                    if text:
                        text_chunks.append(text)
                    continue
                if kind == "image_url":
                    image = part.get("image_url")
                    url = image.get("url") if isinstance(image, dict) else image
                elif kind == "file":
                    file_data = part.get("file", part.get("file_data"))
                    url = file_data.get("data") if isinstance(file_data, dict) else file_data
                else:
                    raise HTTPException(400, "Only text, image_url, and file content parts are supported")
                if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
                    raise HTTPException(400, "image_url/file must be a base64 data URL")
                header, encoded = url.split(",", 1)
                mime = header[5:].split(";", 1)[0] or "application/octet-stream"
                try:
                    payload = base64.b64decode(encoded, validate=True)
                except ValueError as exc:
                    raise HTTPException(400, "Invalid base64 image data") from exc
                suffix = mimetypes.guess_extension(mime) or ".bin"
                handle = tempfile.NamedTemporaryFile(prefix="gemini-upload-", suffix=suffix, delete=False)
                handle.write(payload)
                handle.close()
                temporary_paths.append(handle.name)
                files.append(handle.name)

        text_body = "\n".join(text_chunks)
        if message.role == "assistant" and message.tool_calls:
            tc_blocks = "\n".join(format_history_tool_call(tc) for tc in message.tool_calls if isinstance(tc, dict))
            combined = "\n".join(part for part in (text_body, tc_blocks) if part)
            if combined:
                prompt_parts.append(f"assistant: {combined}")
        elif message.role in ("tool", "function"):
            label_parts = [p for p in (message.name, f"id={message.tool_call_id}" if message.tool_call_id else None) if p]
            label = ", ".join(label_parts) or "tool"
            prompt_parts.append(f"[Tool result ({label})]: {text_body}")
        elif text_body:
            prompt_parts.append(f"{message.role}: {text_body}" if multi else text_body)

    return "\n\n".join(part for part in prompt_parts if part), files, temporary_paths


class Completion(BaseModel):
    model: str = "default"
    messages: list[Message] = Field(min_length=1)
    stream: bool = False
    reasoning_effort: Literal["low", "medium", "high", "standard", "extended"] = "low"
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None


@app.get("/health")
async def health():
    summary = pool.status_summary()
    return {
        "status": "ok" if summary["ready_profiles"] > 0 else "degraded",
        "initialized": summary["ready_profiles"] > 0,
        "ready_profiles": summary["ready_profiles"],
        "enabled_profiles": summary["enabled_profiles"],
        "total_profiles": summary["total_profiles"],
        "in_flight": summary["total_in_flight"],
    }


@app.get("/admin/status", dependencies=[Depends(authorize)])
async def admin_status():
    return pool.status_summary()


@app.post("/admin/reload", dependencies=[Depends(authorize)])
async def admin_reload():
    result = await pool.reload()
    return {"ok": True, **result}


@app.post("/admin/refresh", dependencies=[Depends(authorize)])
async def admin_refresh(profile: str | None = Query(default=None)):
    try:
        results = await pool.refresh(profile)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    return {"ok": all(r.get("ok") for r in results) if results else True, "results": results}


@app.get("/v1/models", dependencies=[Depends(authorize)])
async def models():
    entries = [{"id": name, "object": "model", "owned_by": "google"} for name in pool.list_all_models()]
    return {"object": "list", "data": entries}


@app.post("/v1/chat/completions", dependencies=[Depends(authorize)])
async def completion(request: Completion, response: Response):
    tool_defs = normalize_tools(request.tools)
    allowed_tool_names = {t["name"] for t in tool_defs} if request.tool_choice != "none" else set()
    prompt, files, temporary_paths = build_prompt_and_files(request.messages, tool_defs, request.tool_choice)
    try:
        output, used_profile = await pool.generate(
            requested_model=request.model,
            reasoning_effort=request.reasoning_effort,
            prompt=prompt,
            files=files or None,
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except Exception:
        logging.exception("Gemini generation failed across available profiles")
        raise HTTPException(502, "Gemini generation failed")
    finally:
        for path in temporary_paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    raw_text = output.text or ""
    clean_text, tool_calls = parse_tool_calls(raw_text, allowed_tool_names) if allowed_tool_names else (raw_text, [])
    identifier = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    common = {"id": identifier, "created": created, "model": request.model}
    extra_headers = {"X-Gemini-Profile": used_profile}

    if request.stream:
        async def events():
            if tool_calls:
                if clean_text:
                    chunk = {**common, "object": "chat.completion.chunk", "choices": [{
                        "index": 0, "delta": {"role": "assistant", "content": clean_text}, "finish_reason": None
                    }]}
                    yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
                stream_tool_calls = [{"index": idx, **tc} for idx, tc in enumerate(tool_calls)]
                tc_delta = {"tool_calls": stream_tool_calls} if clean_text else {"role": "assistant", "content": None, "tool_calls": stream_tool_calls}
                for delta, finish in [(tc_delta, None), ({}, "tool_calls")]:
                    chunk = {**common, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            else:
                for delta, finish in [({"role": "assistant", "content": raw_text}, None), ({}, "stop")]:
                    chunk = {**common, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers=extra_headers)

    response.headers["X-Gemini-Profile"] = used_profile
    if tool_calls:
        message_payload: dict[str, Any] = {
            "role": "assistant",
            "content": clean_text or None,
            "tool_calls": tool_calls,
        }
        return {**common, "object": "chat.completion", "choices": [{"index": 0, "message": message_payload, "finish_reason": "tool_calls"}]}
    return {**common, "object": "chat.completion", "choices": [{"index": 0, "message": {
        "role": "assistant", "content": raw_text
    }, "finish_reason": "stop"}]}
