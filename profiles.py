"""Multi-account Gemini profile storage and Firefox cookie importer."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
PROFILES_DIR = BASE_DIR / "profiles"
COOKIES_CACHE_DIR = BASE_DIR / "cookies"

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def ensure_secure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    ensure_secure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        tmp_path.chmod(mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_global_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def validate_profile_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not PROFILE_NAME_RE.match(cleaned):
        raise ValueError(
            "Invalid profile name. Use 1-64 chars matching [A-Za-z0-9._-], starting with a letter or digit."
        )
    return cleaned


@dataclass
class ProfileMeta:
    name: str
    enabled: bool = True
    weight: int = 1
    max_concurrency: int = 2
    proxy: str | None = None
    firefox_profile: str | None = None
    note: str = ""
    refresh_interval: int = 600
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_imported_at: float | None = None
    last_refreshed_at: float | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProfileMeta":
        return cls(
            name=validate_profile_name(str(data["name"])),
            enabled=bool(data.get("enabled", True)),
            weight=max(1, int(data.get("weight", 1))),
            max_concurrency=max(1, int(data.get("max_concurrency", 2))),
            proxy=data.get("proxy") or None,
            firefox_profile=data.get("firefox_profile") or None,
            note=str(data.get("note", "") or ""),
            refresh_interval=max(60, int(data.get("refresh_interval", 600))),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
            last_imported_at=float(data["last_imported_at"]) if data.get("last_imported_at") else None,
            last_refreshed_at=float(data["last_refreshed_at"]) if data.get("last_refreshed_at") else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def profile_dir(name: str) -> Path:
    return PROFILES_DIR / validate_profile_name(name)


def profile_meta_path(name: str) -> Path:
    return profile_dir(name) / "profile.json"


def profile_cookies_path(name: str) -> Path:
    return profile_dir(name) / "cookies.json"


def profile_exists(name: str) -> bool:
    try:
        return profile_meta_path(name).is_file()
    except ValueError:
        return False


def load_profile_meta(name: str) -> ProfileMeta:
    path = profile_meta_path(name)
    if not path.is_file():
        raise FileNotFoundError(f"Profile '{name}' does not exist")
    return ProfileMeta.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_profile_meta(meta: ProfileMeta) -> ProfileMeta:
    meta.updated_at = time.time()
    atomic_write_json(profile_meta_path(meta.name), meta.to_dict(), mode=0o600)
    return meta


def list_profiles() -> list[ProfileMeta]:
    if not PROFILES_DIR.is_dir():
        return []
    result: list[ProfileMeta] = []
    for entry in sorted(PROFILES_DIR.iterdir(), key=lambda p: p.name):
        meta_file = entry / "profile.json"
        if entry.is_dir() and meta_file.is_file():
            try:
                result.append(ProfileMeta.from_dict(json.loads(meta_file.read_text(encoding="utf-8"))))
            except Exception:
                continue
    return result


def create_profile(
    name: str,
    *,
    proxy: str | None = None,
    firefox_profile: str | None = None,
    weight: int = 1,
    max_concurrency: int = 2,
    note: str = "",
    refresh_interval: int = 600,
    enabled: bool = True,
) -> ProfileMeta:
    valid_name = validate_profile_name(name)
    if profile_exists(valid_name):
        raise FileExistsError(f"Profile '{valid_name}' already exists")
    now = time.time()
    meta = ProfileMeta(
        name=valid_name,
        enabled=enabled,
        weight=max(1, int(weight)),
        max_concurrency=max(1, int(max_concurrency)),
        proxy=proxy or None,
        firefox_profile=firefox_profile or None,
        note=note or "",
        refresh_interval=max(60, int(refresh_interval)),
        created_at=now,
        updated_at=now,
    )
    ensure_secure_dir(profile_dir(valid_name))
    save_profile_meta(meta)
    return meta


def update_profile(
    name: str,
    *,
    enabled: bool | None = None,
    weight: int | None = None,
    max_concurrency: int | None = None,
    proxy: str | None = ...,  # type: ignore[assignment]
    firefox_profile: str | None = ...,  # type: ignore[assignment]
    note: str | None = None,
    refresh_interval: int | None = None,
) -> ProfileMeta:
    meta = load_profile_meta(name)
    if enabled is not None:
        meta.enabled = bool(enabled)
    if weight is not None:
        meta.weight = max(1, int(weight))
    if max_concurrency is not None:
        meta.max_concurrency = max(1, int(max_concurrency))
    if proxy is not ...:
        meta.proxy = proxy or None
    if firefox_profile is not ...:
        meta.firefox_profile = firefox_profile or None
    if note is not None:
        meta.note = note
    if refresh_interval is not None:
        meta.refresh_interval = max(60, int(refresh_interval))
    return save_profile_meta(meta)


def load_profile_cookies(name: str) -> list[dict[str, Any]]:
    path = profile_cookies_path(name)
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("cookies"), list):
        return data["cookies"]
    if isinstance(data, list):
        return data
    return []


def extract_cookie_value(cookies: list[dict[str, Any]], cookie_name: str) -> str | None:
    preferred = None
    fallback = None
    for item in cookies:
        if not isinstance(item, dict) or item.get("name") != cookie_name:
            continue
        val = item.get("value")
        if not isinstance(val, str) or not val:
            continue
        domain = str(item.get("domain") or item.get("host") or "").lower()
        if domain in (".google.com", "google.com"):
            preferred = val
        elif fallback is None:
            fallback = val
    return preferred or fallback


def mask_cookie(value: str | None) -> str:
    if not value:
        return "-"
    if len(value) <= 14:
        return value[:4] + "***"
    return f"{value[:8]}...{value[-6:]}"


def clear_cached_cookie_file(psid: str | None) -> None:
    if not psid:
        return
    cache_file = COOKIES_CACHE_DIR / f".cached_cookies_{psid}.json"
    try:
        cache_file.unlink(missing_ok=True)
    except OSError:
        pass


def save_profile_cookies(
    name: str,
    cookies: list[dict[str, Any]],
    *,
    mark_imported: bool = False,
    mark_refreshed: bool = False,
    clear_old_cache: bool = False,
    source_mtime: float | None = None,
) -> dict[str, Any]:
    meta = load_profile_meta(name)
    old_cookies = load_profile_cookies(name)
    old_psid = extract_cookie_value(old_cookies, "__Secure-1PSID")

    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in cookies:
        if not isinstance(item, dict):
            continue
        c_name = item.get("name")
        c_val = item.get("value")
        if not isinstance(c_name, str) or not c_name or not isinstance(c_val, str):
            continue
        domain = str(item.get("domain") or item.get("host") or ".google.com")
        path = str(item.get("path") or "/")
        expires = item.get("expires")
        key = (c_name, domain, path)
        if key in seen:
            continue
        seen.add(key)
        entry: dict[str, Any] = {
            "name": c_name,
            "value": c_val,
            "domain": domain,
            "path": path,
        }
        if expires is not None:
            entry["expires"] = expires
        normalized.append(entry)

    psid = extract_cookie_value(normalized, "__Secure-1PSID")
    psidts = extract_cookie_value(normalized, "__Secure-1PSIDTS")
    if not psid:
        raise ValueError("Missing required cookie '__Secure-1PSID'")

    if clear_old_cache:
        if old_psid and old_psid != psid:
            clear_cached_cookie_file(old_psid)
        cache_file = COOKIES_CACHE_DIR / f".cached_cookies_{psid}.json"
        # Only clear cache for the same 1PSID if Firefox DB is newer than the rotated cache
        if cache_file.is_file() and (source_mtime is None or source_mtime >= cache_file.stat().st_mtime):
            clear_cached_cookie_file(psid)

    payload = {
        "updated_at": time.time(),
        "cookies": normalized,
    }
    atomic_write_json(profile_cookies_path(name), payload, mode=0o600)

    now = time.time()
    if mark_imported:
        meta.last_imported_at = now
    if mark_refreshed:
        meta.last_refreshed_at = now
    save_profile_meta(meta)

    return {
        "profile": name,
        "cookie_count": len(normalized),
        "psid_masked": mask_cookie(psid),
        "has_1psidts": bool(psidts),
    }


def delete_profile(name: str) -> None:
    valid_name = validate_profile_name(name)
    pdir = profile_dir(valid_name)
    if not pdir.is_dir():
        raise FileNotFoundError(f"Profile '{valid_name}' does not exist")
    old_cookies = load_profile_cookies(valid_name)
    old_psid = extract_cookie_value(old_cookies, "__Secure-1PSID")
    clear_cached_cookie_file(old_psid)
    shutil.rmtree(pdir)


def read_cookies_from_firefox(firefox_profile_path: str | Path) -> list[dict[str, Any]]:
    """Read Google cookies from a Firefox profile directory.

    Copies cookies.sqlite (+ WAL/SHM if present) into a temporary directory first
    so importing succeeds even while Firefox is still open.
    """
    src_dir = Path(firefox_profile_path).expanduser()
    src_db = src_dir / "cookies.sqlite"
    if not src_db.is_file():
        raise FileNotFoundError(f"Firefox cookies database not found: {src_db}")

    with tempfile.TemporaryDirectory(prefix="gemini-ff-cookies-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        dst_db = tmp_path / "cookies.sqlite"
        shutil.copy2(src_db, dst_db)
        for suffix in ("-wal", "-shm"):
            sidecar = src_dir / f"cookies.sqlite{suffix}"
            if sidecar.is_file():
                try:
                    shutil.copy2(sidecar, tmp_path / f"cookies.sqlite{suffix}")
                except OSError:
                    pass

        conn = sqlite3.connect(f"file:{dst_db}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT name, value, host, path, expiry FROM moz_cookies "
                "WHERE host = 'google.com' OR host LIKE '%.google.com'"
            ).fetchall()
        finally:
            conn.close()

    cookies: list[dict[str, Any]] = []
    for c_name, c_val, host, c_path, expiry in rows:
        entry: dict[str, Any] = {
            "name": c_name,
            "value": c_val,
            "domain": host,
            "path": c_path or "/",
        }
        if expiry:
            entry["expires"] = expiry
        cookies.append(entry)

    if not extract_cookie_value(cookies, "__Secure-1PSID"):
        raise ValueError(
            f"No '__Secure-1PSID' cookie found in {src_dir}. Make sure you logged into gemini.google.com in Firefox."
        )
    return cookies


def discover_firefox_profiles() -> list[dict[str, Any]]:
    """Find candidate Firefox profile directories containing cookies.sqlite."""
    candidates: list[Path] = []
    global_cfg = load_global_config()
    if global_cfg.get("firefox_profile"):
        candidates.append(Path(global_cfg["firefox_profile"]).expanduser())

    home = Path.home()
    search_roots = [
        home / "snap" / "firefox" / "common",
        home / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
        home / ".mozilla" / "firefox",
    ]
    for root in search_roots:
        if not root.is_dir():
            continue
        if (root / "cookies.sqlite").is_file():
            candidates.append(root)
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "cookies.sqlite").is_file():
                candidates.append(child)

    seen: set[Path] = set()
    discovered: list[dict[str, Any]] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not (resolved / "cookies.sqlite").is_file():
            continue
        seen.add(resolved)
        has_psid = False
        psid_masked = "-"
        try:
            cookies = read_cookies_from_firefox(resolved)
            psid = extract_cookie_value(cookies, "__Secure-1PSID")
            has_psid = bool(psid)
            psid_masked = mask_cookie(psid)
        except Exception:
            pass
        discovered.append({
            "path": str(resolved),
            "has_gemini_cookie": has_psid,
            "psid_masked": psid_masked,
        })
    return discovered


def import_firefox_to_profile(
    name: str,
    firefox_profile_path: str | Path | None = None,
) -> dict[str, Any]:
    meta = load_profile_meta(name)
    global_cfg = load_global_config()
    ff_path = firefox_profile_path or meta.firefox_profile or global_cfg.get("firefox_profile")
    if not ff_path:
        raise ValueError(
            "No Firefox profile path specified. Pass --firefox-profile or set it on the profile / config.json."
        )
    ff_dir = Path(ff_path).expanduser()
    db_files = [ff_dir / name for name in ("cookies.sqlite", "cookies.sqlite-wal") if (ff_dir / name).is_file()]
    source_mtime = max((p.stat().st_mtime for p in db_files), default=None)
    cookies = read_cookies_from_firefox(ff_dir)
    if firefox_profile_path and str(ff_dir) != meta.firefox_profile:
        meta.firefox_profile = str(ff_dir)
        save_profile_meta(meta)
    result = save_profile_cookies(
        name,
        cookies,
        mark_imported=True,
        mark_refreshed=True,
        clear_old_cache=True,
        source_mtime=source_mtime,
    )
    result["firefox_profile"] = str(ff_dir)
    return result
