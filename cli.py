#!/usr/bin/env python3
"""CLI for managing multi-account Gemini Web API profiles, Firefox cookie imports, and runtime pool."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from profiles import (
    create_profile,
    delete_profile,
    discover_firefox_profiles,
    extract_cookie_value,
    import_firefox_to_profile,
    list_profiles,
    load_global_config,
    load_profile_cookies,
    mask_cookie,
    update_profile,
)

DEFAULT_API_URL = "http://127.0.0.1:8082"


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return "-"
    return dt.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def _api_request(
    method: str,
    path: str,
    *,
    api_url: str = DEFAULT_API_URL,
    timeout: int = 120,
) -> tuple[bool, Any]:
    cfg = load_global_config()
    api_key = cfg.get("api_key", "")
    url = api_url.rstrip("/") + path
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return True, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return False, f"HTTP {exc.code}: {body}"
    except Exception as exc:
        return False, str(exc)


def _try_reload(api_url: str, skip: bool) -> None:
    if skip:
        return
    ok, data = _api_request("POST", "/admin/reload", api_url=api_url)
    if ok:
        print(
            f"[server] reloaded: ready={data.get('ready')}/{data.get('total')} "
            f"(added={data.get('added')}, reinit={data.get('reinitialized')}, removed={data.get('removed')})"
        )
    else:
        print(f"[server] reload skipped (server unreachable or error: {data})", file=sys.stderr)


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))


def cmd_profile_create(args: argparse.Namespace) -> int:
    meta = create_profile(
        args.name,
        proxy=args.proxy,
        firefox_profile=args.firefox_profile,
        weight=args.weight,
        max_concurrency=args.max_concurrency,
        note=args.note or "",
        refresh_interval=args.refresh_interval,
        enabled=not args.disabled,
    )
    print(f"Created profile '{meta.name}' (weight={meta.weight}, max_concurrency={meta.max_concurrency}, proxy={meta.proxy or 'global'})")
    if args.import_firefox:
        res = import_firefox_to_profile(meta.name, args.firefox_profile)
        print(
            f"Imported {res['cookie_count']} cookies from {res['firefox_profile']} "
            f"(1PSID={res['psid_masked']}, 1PSIDTS={'yes' if res['has_1psidts'] else 'no'})"
        )
        _try_reload(args.api_url, args.no_reload)
    else:
        print(f"Next step: run `gemini-api profile import-firefox {meta.name}` to import cookies from Firefox.")
    return 0


def cmd_profile_import_firefox(args: argparse.Namespace) -> int:
    res = import_firefox_to_profile(args.name, args.firefox_profile)
    print(
        f"Imported {res['cookie_count']} cookies into profile '{res['profile']}' "
        f"from {res['firefox_profile']} (1PSID={res['psid_masked']}, 1PSIDTS={'yes' if res['has_1psidts'] else 'no'})"
    )
    _try_reload(args.api_url, args.no_reload)
    return 0


def cmd_profile_list(args: argparse.Namespace) -> int:
    metas = list_profiles()
    if not metas:
        print("No profiles found. Create one with: gemini-api profile create <name>")
        return 0

    live_map: dict[str, dict[str, Any]] = {}
    ok, status_data = _api_request("GET", "/admin/status", api_url=args.api_url, timeout=5)
    if ok and isinstance(status_data, dict):
        for item in status_data.get("profiles", []):
            live_map[item["name"]] = item

    rows = []
    for meta in metas:
        cookies = load_profile_cookies(meta.name)
        psid = mask_cookie(extract_cookie_value(cookies, "__Secure-1PSID"))
        live = live_map.get(meta.name)
        status = live["status"] if live else ("enabled" if meta.enabled else "disabled")
        inflight = f"{live['in_flight']}/{meta.max_concurrency}" if live else f"-/{meta.max_concurrency}"
        reqs = f"{live['total_requests']} (err {live['total_errors']})" if live else "-"
        refreshed = _fmt_time((live.get("last_refreshed_at") if live else None) or meta.last_refreshed_at)
        rows.append([
            meta.name,
            "on" if meta.enabled else "off",
            status,
            str(meta.weight),
            inflight,
            reqs,
            meta.proxy or "(global)",
            psid,
            refreshed,
            meta.note,
        ])
    _print_table(
        ["NAME", "EN", "STATUS", "WT", "CONC", "REQS", "PROXY", "1PSID", "REFRESHED", "NOTE"],
        rows,
    )
    return 0


def cmd_profile_update(args: argparse.Namespace) -> int:
    kwargs: dict[str, Any] = {}
    if args.weight is not None:
        kwargs["weight"] = args.weight
    if args.max_concurrency is not None:
        kwargs["max_concurrency"] = args.max_concurrency
    if args.refresh_interval is not None:
        kwargs["refresh_interval"] = args.refresh_interval
    if args.clear_proxy:
        kwargs["proxy"] = None
    elif args.proxy is not None:
        kwargs["proxy"] = args.proxy
    if args.firefox_profile is not None:
        kwargs["firefox_profile"] = args.firefox_profile
    if args.note is not None:
        kwargs["note"] = args.note

    meta = update_profile(args.name, **kwargs)
    print(
        f"Updated profile '{meta.name}' (enabled={meta.enabled}, weight={meta.weight}, "
        f"max_concurrency={meta.max_concurrency}, proxy={meta.proxy or 'global'}, refresh={meta.refresh_interval}s)"
    )
    _try_reload(args.api_url, args.no_reload)
    return 0


def cmd_profile_toggle(args: argparse.Namespace, enabled: bool) -> int:
    meta = update_profile(args.name, enabled=enabled)
    print(f"Profile '{meta.name}' {'enabled' if enabled else 'disabled'}.")
    _try_reload(args.api_url, args.no_reload)
    return 0


def cmd_profile_delete(args: argparse.Namespace) -> int:
    if not args.yes:
        ans = input(f"Delete profile '{args.name}' and its stored cookies? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return 1
    delete_profile(args.name)
    print(f"Deleted profile '{args.name}'.")
    _try_reload(args.api_url, args.no_reload)
    return 0


def cmd_profile_refresh(args: argparse.Namespace) -> int:
    query = f"?profile={urllib.parse.quote(args.name)}" if args.name else ""
    ok, data = _api_request("POST", f"/admin/refresh{query}", api_url=args.api_url, timeout=120)
    if not ok:
        print(f"Refresh failed: {data}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if data.get("ok") else 1
    for item in data.get("results", []):
        flag = "OK" if item.get("ok") else "FAIL"
        extra = f" error={item['error']}" if item.get("error") else f" status={item.get('status')}"
        print(f"[{flag}] {item.get('profile')}{extra}")
    return 0 if data.get("ok") else 1


def cmd_status(args: argparse.Namespace) -> int:
    ok, data = _api_request("GET", "/admin/status", api_url=args.api_url, timeout=10)
    if not ok:
        print(f"Server unreachable: {data}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(
        f"Profiles: ready={data['ready_profiles']} / enabled={data['enabled_profiles']} / total={data['total_profiles']} | "
        f"In-flight: {data['total_in_flight']} | Requests: {data['total_requests']} (errors: {data['total_errors']})"
    )
    print(f"Models ({len(data.get('models', []))}): {', '.join(data.get('models', [])) or '-'}")
    print()
    rows = []
    for p in data.get("profiles", []):
        cd = f"{p['cooldown_remaining_sec']}s" if p.get("cooldown_remaining_sec") else "-"
        rows.append([
            p["name"],
            p["status"],
            str(p["weight"]),
            f"{p['in_flight']}/{p['max_concurrency']}",
            f"{p['total_requests']}/{p['total_errors']}",
            cd,
            p["proxy"] or "direct",
            p["psid_masked"],
            _fmt_time(p.get("last_refreshed_at")),
            (p.get("last_error") or "")[:40],
        ])
    if rows:
        _print_table(
            ["PROFILE", "STATUS", "WT", "CONC", "REQ/ERR", "COOLDOWN", "PROXY", "1PSID", "REFRESHED", "LAST_ERROR"],
            rows,
        )
    return 0


def cmd_reload(args: argparse.Namespace) -> int:
    ok, data = _api_request("POST", "/admin/reload", api_url=args.api_url, timeout=120)
    if not ok:
        print(f"Reload failed: {data}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_firefox_profiles(args: argparse.Namespace) -> int:
    items = discover_firefox_profiles()
    if not items:
        print("No Firefox profiles with cookies.sqlite found.")
        return 0
    rows = [
        [item["path"], "YES" if item["has_gemini_cookie"] else "no", item["psid_masked"]]
        for item in items
    ]
    _print_table(["FIREFOX_PROFILE_PATH", "HAS_GEMINI_COOKIE", "1PSID"], rows)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gemini-api",
        description="Multi-account Gemini Web API profile & load-balancer CLI",
    )
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help=f"Server base URL (default: {DEFAULT_API_URL})")
    sub = parser.add_subparsers(dest="command", required=True)

    # profile subcommands
    p_profile = sub.add_parser("profile", aliases=["p"], help="Manage Gemini account profiles")
    psub = p_profile.add_subparsers(dest="profile_cmd", required=True)

    p_create = psub.add_parser("create", aliases=["new", "add"], help="Create a new account profile")
    p_create.add_argument("name", help="Profile name (e.g. acc1, work, main)")
    p_create.add_argument("--proxy", default=None, help="Per-profile proxy URL (or 'direct' to bypass global proxy)")
    p_create.add_argument("--firefox-profile", default=None, help="Firefox profile path to associate with this account")
    p_create.add_argument("--weight", type=int, default=1, help="Load balancing weight (default: 1)")
    p_create.add_argument("--max-concurrency", type=int, default=2, help="Max concurrent requests on this account (default: 2)")
    p_create.add_argument("--refresh-interval", type=int, default=600, help="Auto cookie refresh interval in seconds (default: 600)")
    p_create.add_argument("--note", default="", help="Optional memo/label")
    p_create.add_argument("--disabled", action="store_true", help="Create in disabled state")
    p_create.add_argument("--import-firefox", action="store_true", help="Immediately import cookies from Firefox")
    p_create.add_argument("--no-reload", action="store_true", help="Do not hot-reload the running server")
    p_create.set_defaults(func=cmd_profile_create)

    p_imp = psub.add_parser("import-firefox", aliases=["import"], help="Import Google cookies from Firefox into a profile")
    p_imp.add_argument("name", help="Target profile name")
    p_imp.add_argument("--firefox-profile", default=None, help="Override Firefox profile directory path")
    p_imp.add_argument("--no-reload", action="store_true", help="Do not hot-reload the running server")
    p_imp.set_defaults(func=cmd_profile_import_firefox)

    p_list = psub.add_parser("list", aliases=["ls"], help="List all profiles")
    p_list.set_defaults(func=cmd_profile_list)

    p_upd = psub.add_parser("update", aliases=["set"], help="Update profile proxy/weight/concurrency/note")
    p_upd.add_argument("name", help="Profile name")
    p_upd.add_argument("--proxy", default=None, help="Set per-profile proxy URL (or 'direct')")
    p_upd.add_argument("--clear-proxy", action="store_true", help="Clear per-profile proxy and inherit global proxy")
    p_upd.add_argument("--firefox-profile", default=None, help="Update associated Firefox profile path")
    p_upd.add_argument("--weight", type=int, default=None, help="Load balancing weight")
    p_upd.add_argument("--max-concurrency", type=int, default=None, help="Max concurrent requests")
    p_upd.add_argument("--refresh-interval", type=int, default=None, help="Auto-refresh interval (seconds)")
    p_upd.add_argument("--note", default=None, help="Profile note")
    p_upd.add_argument("--no-reload", action="store_true", help="Do not hot-reload the running server")
    p_upd.set_defaults(func=cmd_profile_update)

    p_en = psub.add_parser("enable", help="Enable a profile")
    p_en.add_argument("name", help="Profile name")
    p_en.add_argument("--no-reload", action="store_true", help="Do not hot-reload the running server")
    p_en.set_defaults(func=lambda a: cmd_profile_toggle(a, True))

    p_dis = psub.add_parser("disable", help="Disable a profile")
    p_dis.add_argument("name", help="Profile name")
    p_dis.add_argument("--no-reload", action="store_true", help="Do not hot-reload the running server")
    p_dis.set_defaults(func=lambda a: cmd_profile_toggle(a, False))

    p_del = psub.add_parser("delete", aliases=["rm"], help="Delete a profile and its cookies")
    p_del.add_argument("name", help="Profile name")
    p_del.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_del.add_argument("--no-reload", action="store_true", help="Do not hot-reload the running server")
    p_del.set_defaults(func=cmd_profile_delete)

    p_ref = psub.add_parser("refresh", help="Manually trigger cookie refresh for one or all profiles")
    p_ref.add_argument("name", nargs="?", default=None, help="Profile name (omit to refresh all enabled profiles)")
    p_ref.add_argument("--json", action="store_true", help="Output raw JSON")
    p_ref.set_defaults(func=cmd_profile_refresh)

    # Top-level convenience commands
    p_ls = sub.add_parser("ls", help="Alias for `profile list`")
    p_ls.set_defaults(func=cmd_profile_list)

    p_status = sub.add_parser("status", help="Show live server pool & load-balancer status")
    p_status.add_argument("--json", action="store_true", help="Output raw JSON")
    p_status.set_defaults(func=cmd_status)

    p_reload = sub.add_parser("reload", help="Hot-reload profiles from disk into the running server")
    p_reload.set_defaults(func=cmd_reload)

    p_ff = sub.add_parser("firefox-profiles", aliases=["ff"], help="Discover Firefox profile directories on this machine")
    p_ff.set_defaults(func=cmd_firefox_profiles)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
