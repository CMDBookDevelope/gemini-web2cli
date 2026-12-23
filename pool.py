"""Async multi-account Gemini client pool with auto-refresh and load balancing."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from gemini_webapi import GeminiClient
from gemini_webapi.constants import GRPC
from gemini_webapi.exceptions import AuthError
from gemini_webapi.types import RPCData
from gemini_webapi.utils import rotate_1psidts

from profiles import (
    ProfileMeta,
    extract_cookie_value,
    list_profiles,
    load_global_config,
    load_profile_cookies,
    mask_cookie,
    profile_cookies_path,
    save_profile_cookies,
)

logger = logging.getLogger("gemini-api.pool")

LEVEL_BY_EFFORT = {
    "low": 1,
    "medium": 4,
    "high": 2,
    "standard": 1,
    "extended": 2,
}


class AccountWorker:
    """Manages one Gemini profile's independent client, auto-refresh, and concurrency."""

    def __init__(self, meta: ProfileMeta, default_proxy: str | None = None) -> None:
        self.meta = meta
        self.default_proxy = default_proxy
        self.client: GeminiClient | None = None
        self.init_lock = asyncio.Lock()
        self.semaphore = asyncio.Semaphore(max(1, meta.max_concurrency))

        self.status: str = "disabled" if not meta.enabled else "pending"
        self.in_flight: int = 0
        self.total_requests: int = 0
        self.total_errors: int = 0
        self.consecutive_failures: int = 0
        self.cooldown_until: float = 0.0
        self.last_used_at: float = 0.0
        self.last_error: str | None = None
        self.last_init_attempt_at: float = 0.0
        self.last_refreshed_at: float | None = meta.last_refreshed_at
        self.cookies_mtime: float = 0.0
        self.psid_masked: str = "-"

        self.available_models: list[str] = []
        self.thinking_aliases: dict[str, tuple[str, str]] = {}

    @property
    def name(self) -> str:
        return self.meta.name

    @property
    def effective_proxy(self) -> str | None:
        if self.meta.proxy:
            if self.meta.proxy.lower() in ("direct", "none", "off"):
                return None
            return self.meta.proxy
        return self.default_proxy

    def is_ready(self) -> bool:
        return self.meta.enabled and self.client is not None and self.status == "ready"

    def is_in_cooldown(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.cooldown_until > now

    def supports_model(self, requested_model: str) -> bool:
        if requested_model == "default":
            return True
        if requested_model in self.thinking_aliases:
            return True
        if not self.available_models:
            return True
        return requested_model in self.available_models

    def resolve_model_and_effort(self, requested_model: str, default_effort: str) -> tuple[str, str]:
        return self.thinking_aliases.get(requested_model, (requested_model, default_effort))

    async def init(self, force: bool = False) -> bool:
        async with self.init_lock:
            if not self.meta.enabled:
                self.status = "disabled"
                return False
            if self.client is not None and not force:
                return True

            self.last_init_attempt_at = time.time()
            cookies_file = profile_cookies_path(self.meta.name)
            if not cookies_file.is_file():
                self.status = "no_cookies"
                self.last_error = "No cookies imported yet. Run: gemini-api profile import-firefox " + self.meta.name
                return False

            try:
                cookies_list = load_profile_cookies(self.meta.name)
                psid = extract_cookie_value(cookies_list, "__Secure-1PSID")
                psidts = extract_cookie_value(cookies_list, "__Secure-1PSIDTS")
                self.psid_masked = mask_cookie(psid)
                if not psid:
                    self.status = "no_cookies"
                    self.last_error = "Missing __Secure-1PSID in profile cookies.json"
                    return False

                self.cookies_mtime = cookies_file.stat().st_mtime
            except Exception as exc:
                self.status = "error"
                self.last_error = f"Failed to read cookies.json: {exc}"
                return False

            if self.client is not None:
                await self._close_client_unlocked()

            self.status = "initializing"
            candidate = GeminiClient(psid, psidts, proxy=self.effective_proxy)
            for item in cookies_list:
                c_name = item.get("name")
                c_val = item.get("value")
                domain = item.get("domain") or ".google.com"
                path = item.get("path") or "/"
                if isinstance(c_name, str) and isinstance(c_val, str):
                    candidate.cookies.set(c_name, c_val, domain=domain, path=path, secure=True)

            try:
                await asyncio.wait_for(
                    candidate.init(
                        timeout=120,
                        auto_refresh=True,
                        refresh_interval=max(60, self.meta.refresh_interval),
                    ),
                    timeout=90,
                )
                models, aliases = await self._discover_models(candidate)
                self.client = candidate
                self.available_models = models
                self.thinking_aliases = aliases
                self.status = "ready"
                self.consecutive_failures = 0
                self.cooldown_until = 0.0
                self.last_error = None
                self.last_refreshed_at = time.time()
                self.sync_cookies_to_disk(mark_refreshed=True)
                logger.info(
                    "Profile '%s' initialized (proxy=%s, models=%d, aliases=%d, psid=%s)",
                    self.meta.name,
                    self.effective_proxy or "none",
                    len(models),
                    len(aliases),
                    self.psid_masked,
                )
                return True
            except AuthError as exc:
                await self._safe_close(candidate)
                self.status = "auth_error"
                self.last_error = f"AuthError: {exc}"
                self.consecutive_failures += 1
                self.cooldown_until = time.time() + 300
                logger.error("Profile '%s' auth failed: %s", self.meta.name, exc)
                return False
            except Exception as exc:
                await self._safe_close(candidate)
                self.status = "error"
                self.last_error = str(exc) or exc.__class__.__name__
                self.consecutive_failures += 1
                self.cooldown_until = time.time() + min(300, 15 * (2 ** min(self.consecutive_failures - 1, 4)))
                logger.exception("Profile '%s' initialization failed", self.meta.name)
                return False

    async def _discover_models(self, client: GeminiClient) -> tuple[list[str], dict[str, tuple[str, str]]]:
        models = [m.model_name for m in (client.list_models() or []) if m.is_available]
        discovered_aliases: dict[str, tuple[str, str]] = {}
        try:
            response = await client._batch_execute([RPCData(rpcid=GRPC.GET_USER_STATUS, payload="[1]")])
            for payload in client._parse_rpc_results(response.text, GRPC.GET_USER_STATUS):
                policies = payload[24] if len(payload) > 24 else None
                if not isinstance(policies, list) or len(policies) < 2:
                    continue
                for policy in policies[1]:
                    if len(policy) < 4 or policy[3] != [1] or not isinstance(policy[1], list):
                        continue
                    mode = policy[0][1]
                    supported_levels = {entry[0] for entry in policy[1] if isinstance(entry, list) and entry}
                    for model in client.list_models() or []:
                        if not model.is_available or model.model_number != mode:
                            continue
                        for effort, number in (("low", 1), ("medium", 4), ("high", 2)):
                            if number in supported_levels:
                                discovered_aliases[f"{model.model_name}-{effort}"] = (model.model_name, effort)
        except Exception:
            logger.warning("Profile '%s' thinking alias discovery failed; using base models", self.meta.name, exc_info=True)
        return models, discovered_aliases

    def sync_cookies_to_disk(self, *, mark_refreshed: bool = False) -> bool:
        if self.client is None:
            return False
        live_session = getattr(self.client, "client", None)
        jar = getattr(getattr(live_session, "cookies", None), "jar", None) or getattr(
            getattr(self.client, "cookies", None), "jar", None
        )
        if jar is None:
            return False

        extracted: list[dict[str, Any]] = []
        for cookie in jar:
            domain = (cookie.domain or "").lstrip(".").lower()
            if domain == "google.com" or domain.endswith(".google.com"):
                entry: dict[str, Any] = {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain or ".google.com",
                    "path": cookie.path or "/",
                }
                if cookie.expires is not None:
                    entry["expires"] = cookie.expires
                extracted.append(entry)

        if not extract_cookie_value(extracted, "__Secure-1PSID"):
            return False

        try:
            save_profile_cookies(
                self.meta.name,
                extracted,
                mark_imported=False,
                mark_refreshed=mark_refreshed,
                clear_old_cache=False,
            )
            cookies_file = profile_cookies_path(self.meta.name)
            if cookies_file.is_file():
                self.cookies_mtime = cookies_file.stat().st_mtime
            return True
        except Exception:
            logger.warning("Failed to persist rotated cookies for profile '%s'", self.meta.name, exc_info=True)
            return False

    async def refresh_now(self) -> dict[str, Any]:
        if not self.meta.enabled:
            return {"profile": self.meta.name, "ok": False, "error": "profile is disabled"}
        if self.client is None:
            ok = await self.init(force=True)
            return {
                "profile": self.meta.name,
                "ok": ok,
                "status": self.status,
                "error": self.last_error,
            }
        try:
            async with self.client._lock:
                live = getattr(self.client, "_live_client", None) or self.client.client
                new_1psidts = await rotate_1psidts(live, verbose=False)
            self.last_refreshed_at = time.time()
            self.sync_cookies_to_disk(mark_refreshed=True)
            if self.status in ("cooldown", "error"):
                self.status = "ready"
                self.consecutive_failures = 0
                self.cooldown_until = 0.0
                self.last_error = None
            return {
                "profile": self.meta.name,
                "ok": True,
                "rotated_1psidts": bool(new_1psidts),
                "status": self.status,
            }
        except AuthError as exc:
            self.mark_auth_error(exc)
            return {"profile": self.meta.name, "ok": False, "status": self.status, "error": str(exc)}
        except Exception as exc:
            self.mark_failure(exc)
            return {"profile": self.meta.name, "ok": False, "status": self.status, "error": str(exc)}

    def mark_success(self) -> None:
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.last_error = None
        if self.status == "cooldown":
            self.status = "ready"

    def mark_auth_error(self, exc: Exception) -> None:
        self.total_errors += 1
        self.consecutive_failures += 1
        self.status = "auth_error"
        self.last_error = f"AuthError: {exc}"
        self.cooldown_until = time.time() + 300

    def mark_failure(self, exc: Exception) -> None:
        self.total_errors += 1
        self.consecutive_failures += 1
        self.last_error = str(exc) or exc.__class__.__name__
        backoff = min(300, 15 * (2 ** min(self.consecutive_failures - 1, 4)))
        self.cooldown_until = time.time() + backoff
        if self.status == "ready":
            self.status = "cooldown"

    async def _safe_close(self, client: GeminiClient) -> None:
        try:
            await client.close()
        except Exception:
            pass

    async def _close_client_unlocked(self) -> None:
        if self.client is not None:
            client = self.client
            self.client = None
            await self._safe_close(client)

    async def close(self) -> None:
        async with self.init_lock:
            self.sync_cookies_to_disk(mark_refreshed=False)
            await self._close_client_unlocked()

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        cooldown_left = max(0, int(self.cooldown_until - now)) if self.cooldown_until > now else 0
        display_status = self.status
        if display_status == "cooldown" and cooldown_left == 0 and self.client is not None:
            display_status = "ready"
        return {
            "name": self.meta.name,
            "enabled": self.meta.enabled,
            "status": display_status,
            "weight": self.meta.weight,
            "max_concurrency": self.meta.max_concurrency,
            "in_flight": self.in_flight,
            "total_requests": self.total_requests,
            "total_errors": self.total_errors,
            "consecutive_failures": self.consecutive_failures,
            "cooldown_remaining_sec": cooldown_left,
            "proxy": self.effective_proxy or "",
            "firefox_profile": self.meta.firefox_profile or "",
            "psid_masked": self.psid_masked,
            "models_count": len(self.available_models),
            "aliases_count": len(self.thinking_aliases),
            "refresh_interval": self.meta.refresh_interval,
            "last_imported_at": self.meta.last_imported_at,
            "last_refreshed_at": self.last_refreshed_at,
            "last_used_at": self.last_used_at or None,
            "last_error": self.last_error,
            "note": self.meta.note,
        }


class AccountPool:
    """Async multi-account pool with weighted least-loaded + round-robin load balancing."""

    def __init__(self, thinking_level_var: ContextVar[int | None]) -> None:
        self.thinking_level_var = thinking_level_var
        self.workers: dict[str, AccountWorker] = {}
        self.reload_lock = asyncio.Lock()
        self._rr_cursor: int = 0
        self._maintainer_task: asyncio.Task | None = None
        self._closed: bool = False

    async def startup(self) -> None:
        self._closed = False
        await self.reload()
        if self._maintainer_task is None or self._maintainer_task.done():
            self._maintainer_task = asyncio.create_task(self._maintenance_loop())

    async def shutdown(self) -> None:
        self._closed = True
        if self._maintainer_task is not None:
            self._maintainer_task.cancel()
            try:
                await self._maintainer_task
            except asyncio.CancelledError:
                pass
            self._maintainer_task = None
        await asyncio.gather(*(w.close() for w in self.workers.values()), return_exceptions=True)
        self.workers.clear()

    async def reload(self) -> dict[str, Any]:
        async with self.reload_lock:
            global_cfg = load_global_config()
            default_proxy = global_cfg.get("proxy") or None
            disk_profiles = {meta.name: meta for meta in list_profiles()}

            removed: list[str] = []
            added: list[str] = []
            reinitialized: list[str] = []
            updated: list[str] = []

            # 1. Close removed profiles
            for name in list(self.workers.keys()):
                if name not in disk_profiles:
                    worker = self.workers.pop(name)
                    await worker.close()
                    removed.append(name)

            to_init: list[AccountWorker] = []

            # 2. Add or reconcile existing profiles
            for name, meta in disk_profiles.items():
                existing = self.workers.get(name)
                cookies_file = profile_cookies_path(name)
                current_mtime = cookies_file.stat().st_mtime if cookies_file.is_file() else 0.0

                if existing is None:
                    worker = AccountWorker(meta, default_proxy=default_proxy)
                    self.workers[name] = worker
                    added.append(name)
                    if meta.enabled:
                        to_init.append(worker)
                    continue

                needs_reinit = False
                old_proxy = existing.effective_proxy
                existing.default_proxy = default_proxy
                old_concurrency = existing.meta.max_concurrency
                old_refresh = existing.meta.refresh_interval
                was_enabled = existing.meta.enabled
                existing.meta = meta

                if not meta.enabled:
                    if existing.client is not None:
                        await existing.close()
                    existing.status = "disabled"
                    updated.append(name)
                    continue

                if old_concurrency != meta.max_concurrency and existing.in_flight == 0:
                    existing.semaphore = asyncio.Semaphore(max(1, meta.max_concurrency))

                if (
                    not was_enabled
                    or existing.client is None
                    or old_proxy != existing.effective_proxy
                    or old_refresh != meta.refresh_interval
                    or (current_mtime > 0 and current_mtime != existing.cookies_mtime)
                ):
                    needs_reinit = True

                if needs_reinit:
                    reinitialized.append(name)
                    to_init.append(existing)
                else:
                    updated.append(name)

            if to_init:
                async def _staggered_init(idx: int, worker: AccountWorker) -> bool:
                    # Stagger multi-account init slightly to avoid synchronized Google hits (anti-risk-control)
                    if idx > 0:
                        await asyncio.sleep(random.uniform(0.6, 1.8) * min(idx, 5))
                    return await worker.init(force=True)

                await asyncio.gather(
                    *(_staggered_init(i, w) for i, w in enumerate(to_init)),
                    return_exceptions=True,
                )

            return {
                "total": len(self.workers),
                "ready": sum(1 for w in self.workers.values() if w.is_ready()),
                "added": added,
                "removed": removed,
                "reinitialized": reinitialized,
                "updated": updated,
            }

    async def _maintenance_loop(self) -> None:
        """Persist rotated cookies periodically and retry recovering transiently failed workers."""
        while not self._closed:
            await asyncio.sleep(120)
            if self._closed:
                break
            now = time.time()
            retry_candidates: list[AccountWorker] = []
            for worker in list(self.workers.values()):
                if not worker.meta.enabled:
                    continue
                if worker.client is not None:
                    worker.sync_cookies_to_disk(mark_refreshed=False)
                    if worker.status == "cooldown" and not worker.is_in_cooldown(now):
                        worker.status = "ready"
                elif worker.status in ("pending", "error") and not worker.is_in_cooldown(now):
                    retry_candidates.append(worker)
            if retry_candidates:
                await asyncio.gather(*(w.init(force=False) for w in retry_candidates), return_exceptions=True)

    def _select_worker(self, requested_model: str, exclude: set[str]) -> AccountWorker | None:
        now = time.time()
        all_workers = [w for w in self.workers.values() if w.meta.enabled and w.name not in exclude]
        if not all_workers:
            return None

        # Recover workers whose cooldown already expired
        for w in all_workers:
            if w.status == "cooldown" and w.client is not None and not w.is_in_cooldown(now):
                w.status = "ready"

        healthy = [
            w for w in all_workers
            if w.client is not None and w.status == "ready" and not w.is_in_cooldown(now) and w.supports_model(requested_model)
        ]
        if not healthy:
            # Fallback 1: healthy worker regardless of model alias table
            healthy = [
                w for w in all_workers
                if w.client is not None and w.status == "ready" and not w.is_in_cooldown(now)
            ]
        if not healthy:
            # Fallback 2: cooldown worker with earliest cooldown expiry (skip auth_error)
            cooling = [
                w for w in all_workers
                if w.client is not None and w.status == "cooldown"
            ]
            if cooling:
                return min(cooling, key=lambda w: w.cooldown_until)
            return None

        ordered = sorted(healthy, key=lambda w: w.meta.name)
        n = len(ordered)
        start = self._rr_cursor % n
        self._rr_cursor = (self._rr_cursor + 1) % max(1, n * 1000)

        def rank(idx_worker: tuple[int, AccountWorker]) -> tuple[int, float, int]:
            idx, w = idx_worker
            saturated = 1 if w.in_flight >= w.meta.max_concurrency else 0
            load_ratio = w.in_flight / max(1, w.meta.weight)
            rr_dist = (idx - start) % n
            return (saturated, load_ratio, rr_dist)

        _, chosen = min(enumerate(ordered), key=rank)
        return chosen

    async def generate(
        self,
        *,
        requested_model: str,
        reasoning_effort: str,
        prompt: str,
        files: list[str] | None,
    ) -> tuple[Any, str]:
        # Lazy init if any enabled profile has not been initialized yet
        pending = [w for w in self.workers.values() if w.meta.enabled and w.client is None and w.status == "pending"]
        if pending:
            await asyncio.gather(*(w.init(force=False) for w in pending), return_exceptions=True)

        enabled_count = sum(1 for w in self.workers.values() if w.meta.enabled)
        if enabled_count == 0:
            raise RuntimeError("No enabled Gemini profiles configured. Use `gemini-api profile create` and `import-firefox`.")

        max_attempts = min(max(enabled_count, 1), 3)
        tried: set[str] = set()
        last_exc: Exception | None = None

        for _ in range(max_attempts):
            worker = self._select_worker(requested_model, tried)
            if worker is None:
                break
            tried.add(worker.name)

            model_name, effort = worker.resolve_model_and_effort(requested_model, reasoning_effort)
            level = LEVEL_BY_EFFORT.get(effort, 1)

            worker.in_flight += 1
            worker.total_requests += 1
            worker.last_used_at = time.time()
            try:
                async with worker.semaphore:
                    client = worker.client
                    if client is None:
                        raise RuntimeError(f"Profile '{worker.name}' client closed before execution")
                    token = self.thinking_level_var.set(level)
                    try:
                        output = await client.generate_content(
                            prompt,
                            files=files or None,
                            model=None if model_name == "default" else model_name,
                            temporary=True,
                            extended_thinking=effort in ("high", "extended", "medium"),
                        )
                    finally:
                        self.thinking_level_var.reset(token)
                worker.mark_success()
                return output, worker.name
            except AuthError as exc:
                last_exc = exc
                worker.mark_auth_error(exc)
                logger.warning("Profile '%s' hit AuthError; failing over if another account is available", worker.name)
            except Exception as exc:
                last_exc = exc
                worker.mark_failure(exc)
                logger.warning("Profile '%s' generation failed (%s); failing over if possible", worker.name, exc)
            finally:
                worker.in_flight = max(0, worker.in_flight - 1)

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No healthy Gemini profile available right now. Check `gemini-api status`.")

    async def refresh(self, name: str | None = None) -> list[dict[str, Any]]:
        if name is not None:
            worker = self.workers.get(name)
            if worker is None:
                raise KeyError(f"Profile '{name}' not loaded")
            return [await worker.refresh_now()]
        targets = [w for w in self.workers.values() if w.meta.enabled]
        if not targets:
            return []
        return list(await asyncio.gather(*(w.refresh_now() for w in targets)))

    def list_all_models(self) -> list[str]:
        seen: set[str] = set()
        models: list[str] = []
        for worker in self.workers.values():
            if not worker.is_ready():
                continue
            for m in worker.available_models:
                if m not in seen:
                    seen.add(m)
                    models.append(m)
        for worker in self.workers.values():
            if not worker.is_ready():
                continue
            for alias in worker.thinking_aliases:
                if alias not in seen:
                    seen.add(alias)
                    models.append(alias)
        return models

    def status_summary(self) -> dict[str, Any]:
        profiles = [w.snapshot() for _, w in sorted(self.workers.items())]
        return {
            "total_profiles": len(profiles),
            "enabled_profiles": sum(1 for p in profiles if p["enabled"]),
            "ready_profiles": sum(1 for p in profiles if p["status"] == "ready"),
            "total_in_flight": sum(p["in_flight"] for p in profiles),
            "total_requests": sum(p["total_requests"] for p in profiles),
            "total_errors": sum(p["total_errors"] for p in profiles),
            "models": self.list_all_models(),
            "profiles": profiles,
        }
