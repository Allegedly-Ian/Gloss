"""Configuration and secret management for Gloss.

Non-secret configuration is stored in SQLite (`settings` table).
Sensitive secrets (API keys, PDF Library password, Bearer token override,
and OAuth 2.1 tokens) are stored in `secrets.json` inside a `0700` data directory
with `0600` file permissions, masked in all public API responses, and never logged.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

_SECRETS_LOCKS_REGISTRY_LOCK = threading.Lock()
_SECRETS_PATH_LOCKS: dict[str, threading.RLock] = {}


def _get_secrets_path_lock(secrets_path: Path) -> threading.RLock:
    key = str(secrets_path.resolve())
    with _SECRETS_LOCKS_REGISTRY_LOCK:
        lock = _SECRETS_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SECRETS_PATH_LOCKS[key] = lock
        return lock


def validate_http_url(
    url: str,
    *,
    field_name: str = "URL",
    allow_empty: bool = True,
) -> str:
    """Validate that `url` is an `http` or `https` URL with host and no query/fragment/controls."""
    if not isinstance(url, str):
        raise ValueError(f"'{field_name}' must be a string.")
    cleaned = url.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError(f"'{field_name}' cannot be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"'{field_name}' contains invalid control characters.")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(
            f"Unsupported URL scheme for '{field_name}'. Only 'http' and 'https' URLs are allowed."
        )
    if not parsed.netloc or not parsed.hostname:
        raise ValueError(f"'{field_name}' must include a valid host.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"'{field_name}' must not contain query parameters or URL fragments.")
    return cleaned

VALID_PROVIDERS: frozenset[str] = frozenset({"gemini", "anthropic", "openai"})
MASK_PREFIX = "••••••••"

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gemini": {
        "label": "Google Gemini",
        "default_base_url": "https://generativelanguage.googleapis.com",
        "frontier_models": ["gemini-2.5-pro", "gemini-2.5-flash"],
        "fast_models": ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
    },
    "anthropic": {
        "label": "Anthropic Claude",
        "default_base_url": "https://api.anthropic.com",
        "frontier_models": ["claude-opus-4-1", "claude-sonnet-4-0"],
        "fast_models": ["claude-3-5-haiku-latest", "claude-sonnet-4-0"],
    },
    "openai": {
        "label": "OpenAI / Compatible",
        "default_base_url": "https://api.openai.com",
        "frontier_models": ["gpt-4.1", "o3"],
        "fast_models": ["gpt-4.1-mini", "gpt-4.1-nano"],
    },
}

DEFAULT_PUBLIC_SETTINGS: dict[str, Any] = {
    "frontier": {
        "provider": "gemini",
        "model": "gemini-2.5-pro",
        "base_url": "",
    },
    "fast": {
        "provider": "gemini",
        "model": "gemini-2.5-flash",
        "base_url": "",
    },
    "example_slot": "fast",
    "library_url": "",
    "scheduler_enabled": True,
    "scheduler_interval_seconds": 3600,
}

DEFAULT_SECRETS: dict[str, Any] = {
    "api_keys": {
        "gemini": "",
        "anthropic": "",
        "openai": "",
    },
    "library_password": "",
    "library_bearer_token": "",
    "oauth_sessions": {},
}


def normalize_library_url(url: str) -> str:
    """Normalize a PDF Library base URL by stripping trailing slashes and `/mcp`."""
    cleaned = (url or "").strip() if isinstance(url, str) else ""
    while cleaned.endswith("/"):
        cleaned = cleaned[:-1]
    if cleaned.lower().endswith("/mcp"):
        cleaned = cleaned[:-4]
    while cleaned.endswith("/"):
        cleaned = cleaned[:-1]
    return cleaned


def mask_secret(value: str) -> str:
    """Return a masked placeholder for a secret without revealing short values."""
    secret = value or ""
    if not secret:
        return ""
    if len(secret) <= 4:
        return MASK_PREFIX
    if len(secret) <= 8:
        return f"{MASK_PREFIX}{secret[-2:]}"
    return f"{MASK_PREFIX}{secret[-4:]}"


def is_masked_placeholder(value: Any) -> bool:
    """Check whether an incoming string is an echoed masked placeholder."""
    return isinstance(value, str) and value.startswith(MASK_PREFIX)


def _coerce_clean_path_arg(value: str | Path | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    return raw if raw else None


def resolve_data_paths(
    data_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> tuple[Path, Path, Path]:
    """Resolve `(data_dir, db_path, secrets_path)` outside the repository by default."""
    env_data_dir = _coerce_clean_path_arg(os.environ.get("GLOSS_DATA_DIR"))
    env_db_path = _coerce_clean_path_arg(os.environ.get("GLOSS_DB_PATH"))

    clean_data_arg = _coerce_clean_path_arg(data_dir)
    clean_db_arg = _coerce_clean_path_arg(db_path)

    explicit_data_dir = clean_data_arg if clean_data_arg is not None else env_data_dir
    explicit_db_raw = clean_db_arg if clean_db_arg is not None else env_db_path

    is_memory_db = explicit_db_raw == ":memory:"
    effective_db_path: Path | None = None
    if explicit_db_raw is not None:
        effective_db_path = Path(":memory:") if is_memory_db else Path(explicit_db_raw)

    derived_from_db_parent = False
    if explicit_data_dir is not None:
        effective_data_dir = Path(explicit_data_dir).expanduser().resolve()
    elif effective_db_path is not None and not is_memory_db:
        effective_data_dir = effective_db_path.expanduser().resolve().parent
        derived_from_db_parent = True
    else:
        xdg_home = _coerce_clean_path_arg(os.environ.get("XDG_DATA_HOME"))
        base = Path(xdg_home).expanduser() if xdg_home else (Path.home() / ".local" / "share")
        effective_data_dir = (base / "gloss").resolve()

    existed_before = effective_data_dir.exists()
    effective_data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Never tighten permissions on a pre-existing parent directory (e.g., $HOME or /tmp) when only --db was passed.
    if not derived_from_db_parent or not existed_before:
        try:
            os.chmod(effective_data_dir, 0o700)
        except OSError:
            pass

    if effective_db_path is None:
        effective_db_path = effective_data_dir / "gloss.db"
    elif not is_memory_db:
        effective_db_path = effective_db_path.expanduser().resolve()
        db_parent_existed = effective_db_path.parent.exists()
        effective_db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not db_parent_existed:
            try:
                os.chmod(effective_db_path.parent, 0o700)
            except OSError:
                pass

    secrets_path = effective_data_dir / "secrets.json"
    return effective_data_dir, effective_db_path, secrets_path


class ConfigStore:
    """Thread-safe configuration and `0600` secret file manager."""

    def __init__(
        self,
        db: "Database",
        secrets_path: Path,
        *,
        ephemeral_only: bool = False,
    ) -> None:
        self._db = db
        self.secrets_path = Path(secrets_path)
        self._lock = _get_secrets_path_lock(self.secrets_path)
        self._library_creds_epoch = 0
        self.ephemeral_only = bool(ephemeral_only)
        self._ephemeral_api_keys: dict[str, str] = {}
        self._ensure_secrets_file()

    def _ensure_secrets_file(self) -> None:
        with self._lock:
            parent_existed = self.secrets_path.parent.exists()
            self.secrets_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not parent_existed:
                try:
                    os.chmod(self.secrets_path.parent, 0o700)
                except OSError:
                    pass
            if not self.secrets_path.exists():
                if not self.ephemeral_only:
                    self._write_secrets_unlocked(copy.deepcopy(DEFAULT_SECRETS))
            else:
                try:
                    os.chmod(self.secrets_path, 0o600)
                except OSError:
                    pass

    def _effective_api_keys_unlocked(self, secrets_data: dict[str, Any]) -> dict[str, str]:
        effective: dict[str, str] = {}
        disk_keys = secrets_data.get("api_keys")
        for provider in ("gemini", "anthropic", "openai"):
            if provider in self._ephemeral_api_keys:
                effective[provider] = self._ephemeral_api_keys[provider]
            elif isinstance(disk_keys, dict) and isinstance(disk_keys.get(provider), str):
                effective[provider] = disk_keys[provider]
            else:
                effective[provider] = ""
        return effective

    def _read_secrets_unlocked(self) -> dict[str, Any]:
        if not self.secrets_path.exists():
            return copy.deepcopy(DEFAULT_SECRETS)
        try:
            raw = self.secrets_path.read_text(encoding="utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        result = copy.deepcopy(DEFAULT_SECRETS)
        if isinstance(parsed.get("api_keys"), dict):
            for provider in VALID_PROVIDERS:
                val = parsed["api_keys"].get(provider)
                if isinstance(val, str):
                    result["api_keys"][provider] = val
        if isinstance(parsed.get("library_password"), str):
            result["library_password"] = parsed["library_password"]
        if isinstance(parsed.get("library_bearer_token"), str):
            result["library_bearer_token"] = parsed["library_bearer_token"]
        if isinstance(parsed.get("oauth_sessions"), dict):
            clean_sessions: dict[str, dict[str, Any]] = {}
            for k, v in parsed["oauth_sessions"].items():
                if isinstance(k, str) and isinstance(v, dict):
                    clean_sessions[k] = v
            result["oauth_sessions"] = clean_sessions
        return result

    def _write_secrets_unlocked(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        tmp_path: Path | None = None
        fd: int | None = None
        for _ in range(16):
            candidate = self.secrets_path.with_name(
                f".{self.secrets_path.name}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
            )
            try:
                fd = os.open(
                    str(candidate),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError("Could not create exclusive temporary secrets file.")
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("Short write while persisting secrets.json.")
                written += n
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(tmp_path, self.secrets_path)
            tmp_path = None
            try:
                os.chmod(self.secrets_path, 0o600)
            except OSError:
                pass
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def _load_stored_settings_unlocked(self) -> dict[str, Any]:
        raw_map = self._db.get_all_settings()
        merged = copy.deepcopy(DEFAULT_PUBLIC_SETTINGS)
        for key in ("frontier", "fast"):
            slot = raw_map.get(key)
            if isinstance(slot, dict):
                raw_prov = slot.get("provider")
                provider = raw_prov.strip().lower() if isinstance(raw_prov, str) else merged[key]["provider"]
                if provider in VALID_PROVIDERS:
                    merged[key]["provider"] = provider
                raw_model = slot.get("model")
                model = raw_model.strip() if isinstance(raw_model, str) else ""
                if model:
                    merged[key]["model"] = model
                raw_base = slot.get("base_url")
                if isinstance(raw_base, str):
                    cleaned_base = raw_base.strip().rstrip("/")
                    if cleaned_base:
                        try:
                            validate_http_url(cleaned_base, field_name=f"{key}.base_url")
                            merged[key]["base_url"] = cleaned_base
                        except ValueError:
                            merged[key]["base_url"] = ""
                    else:
                        merged[key]["base_url"] = ""

        if raw_map.get("example_slot") in ("fast", "frontier"):
            merged["example_slot"] = raw_map["example_slot"]
        if isinstance(raw_map.get("library_url"), str):
            norm_lib = normalize_library_url(raw_map["library_url"])
            if norm_lib:
                try:
                    validate_http_url(norm_lib, field_name="library_url")
                    merged["library_url"] = norm_lib
                except ValueError:
                    merged["library_url"] = ""
            else:
                merged["library_url"] = ""
        if isinstance(raw_map.get("scheduler_enabled"), bool):
            merged["scheduler_enabled"] = raw_map["scheduler_enabled"]
        raw_interval = raw_map.get("scheduler_interval_seconds")
        if not isinstance(raw_interval, bool) and isinstance(raw_interval, (int, float)):
            interval = int(raw_interval)
            merged["scheduler_interval_seconds"] = max(1, interval)
        return merged

    def get_slot_config(self, slot_name: str) -> dict[str, str]:
        """Return `{provider, model, base_url, api_key}` for `frontier` or `fast`."""
        if slot_name not in ("frontier", "fast"):
            raise ValueError(f"Unknown LLM slot: {slot_name}")
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets_data = self._read_secrets_unlocked()
            effective_keys = self._effective_api_keys_unlocked(secrets_data)
            slot = dict(settings[slot_name])
            provider = slot["provider"]
            slot["api_key"] = effective_keys.get(provider, "")
            return slot

    def is_slot_configured(self, slot_name: str) -> bool:
        slot = self.get_slot_config(slot_name)
        return bool(slot.get("provider") in VALID_PROVIDERS and slot.get("model") and slot.get("api_key"))

    def get_missing_active_providers(self) -> list[dict[str, Any]]:
        """Return distinct active slot providers (`frontier` / `fast`) lacking an API key."""
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets_data = self._read_secrets_unlocked()
            effective_keys = self._effective_api_keys_unlocked(secrets_data)
            missing_by_provider: dict[str, dict[str, Any]] = {}
            for slot_name in ("frontier", "fast"):
                slot = settings[slot_name]
                provider = slot.get("provider", "")
                model = slot.get("model", "")
                if provider not in VALID_PROVIDERS:
                    continue
                if model and effective_keys.get(provider, ""):
                    continue
                entry = missing_by_provider.get(provider)
                if entry is None:
                    entry = {
                        "provider": provider,
                        "label": PROVIDER_PRESETS[provider]["label"],
                        "slots": [],
                    }
                    missing_by_provider[provider] = entry
                entry["slots"].append(slot_name)
            return list(missing_by_provider.values())

    def get_library_credentials(self) -> dict[str, Any]:
        """Return internal library URL, password, bearer override, and cached OAuth session."""
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets_data = self._read_secrets_unlocked()
            base_url = normalize_library_url(settings["library_url"])
            raw_session = secrets_data["oauth_sessions"].get(base_url, {}) if base_url else {}
            session = copy.deepcopy(raw_session) if isinstance(raw_session, dict) else {}
            return {
                "library_url": base_url,
                "library_password": secrets_data["library_password"],
                "library_bearer_token": secrets_data["library_bearer_token"],
                "oauth_session": session,
                "creds_epoch": self._library_creds_epoch,
            }

    def update_oauth_session(
        self,
        base_url: str,
        session_patch: dict[str, Any] | None,
        *,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Atomically update or clear cached OAuth 2.1 registration/tokens for `base_url`."""
        norm_url = normalize_library_url(base_url)
        if not norm_url:
            return {}
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._library_creds_epoch:
                return {}
            secrets_data = self._read_secrets_unlocked()
            sessions = secrets_data.setdefault("oauth_sessions", {})
            if session_patch is None:
                sessions.pop(norm_url, None)
                updated: dict[str, Any] = {}
            else:
                prev = sessions.get(norm_url)
                existing = dict(prev) if isinstance(prev, dict) else {}
                for k, v in session_patch.items():
                    if v is None:
                        existing.pop(k, None)
                    else:
                        existing[k] = v
                sessions[norm_url] = existing
                updated = copy.deepcopy(existing)
            self._write_secrets_unlocked(secrets_data)
            return updated

    def get_scheduler_config(self) -> tuple[bool, int]:
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            return bool(settings["scheduler_enabled"]), int(settings["scheduler_interval_seconds"])

    def redact_all_secrets(self, text: str) -> str:
        """Scrub all stored and ephemeral API keys plus PDF Library credentials (including encoded forms)."""
        if not text:
            return ""
        with self._lock:
            secrets_data = self._read_secrets_unlocked()
            ephemeral_keys = list(self._ephemeral_api_keys.values())
        raw_candidates: list[str] = []
        api_keys = secrets_data.get("api_keys")
        if isinstance(api_keys, dict):
            for val in api_keys.values():
                if isinstance(val, str) and len(val) >= 3:
                    raw_candidates.append(val)
        for val in ephemeral_keys:
            if isinstance(val, str) and len(val) >= 3:
                raw_candidates.append(val)
        for key in ("library_password", "library_bearer_token"):
            val = secrets_data.get(key)
            if isinstance(val, str) and len(val) >= 3:
                raw_candidates.append(val)
        oauth_sessions = secrets_data.get("oauth_sessions")
        if isinstance(oauth_sessions, dict):
            for sess in oauth_sessions.values():
                if not isinstance(sess, dict):
                    continue
                for tok_key in ("access_token", "refresh_token", "client_secret"):
                    val = sess.get(tok_key)
                    if isinstance(val, str) and len(val) >= 3:
                        raw_candidates.append(val)

        expanded: set[str] = set()
        for secret in raw_candidates:
            expanded.add(secret)
            for variant in (
                urllib.parse.quote(secret, safe=""),
                urllib.parse.quote_plus(secret),
                json.dumps(secret)[1:-1],
            ):
                if len(variant) >= 3:
                    expanded.add(variant)

        cleaned = text
        for secret in sorted(expanded, key=len, reverse=True):
            cleaned = cleaned.replace(secret, "[REDACTED]")
        return cleaned

    def get_public_settings(self) -> dict[str, Any]:
        """Return settings dictionary safe for `GET /api/settings` with all secrets masked."""
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets_data = self._read_secrets_unlocked()
            effective_keys = self._effective_api_keys_unlocked(secrets_data)
            disk_keys = secrets_data.get("api_keys") or {}

            providers_public: dict[str, dict[str, Any]] = {}
            for provider in ("gemini", "anthropic", "openai"):
                key_val = effective_keys.get(provider, "")
                is_ephemeral = bool(key_val and provider in self._ephemeral_api_keys)
                providers_public[provider] = {
                    "has_key": bool(key_val),
                    "masked_key": mask_secret(key_val),
                    "ephemeral": is_ephemeral,
                    "persisted": bool(key_val and not is_ephemeral and disk_keys.get(provider, "")),
                    "presets": PROVIDER_PRESETS[provider],
                }

            frontier_slot = settings["frontier"]
            fast_slot = settings["fast"]
            frontier_configured = bool(
                frontier_slot.get("provider") in VALID_PROVIDERS
                and frontier_slot.get("model")
                and effective_keys.get(frontier_slot["provider"], "")
            )
            fast_configured = bool(
                fast_slot.get("provider") in VALID_PROVIDERS
                and fast_slot.get("model")
                and effective_keys.get(fast_slot["provider"], "")
            )
            needs_api_key_prompt = not (frontier_configured and fast_configured)

            base_url = settings["library_url"]
            pw = secrets_data["library_password"]
            bearer = secrets_data["library_bearer_token"]
            raw_session = secrets_data["oauth_sessions"].get(base_url, {}) if base_url else {}
            oauth_session = raw_session if isinstance(raw_session, dict) else {}
            raw_exp = oauth_session.get("expires_at")
            expires_at = 0.0
            if not isinstance(raw_exp, bool) and isinstance(raw_exp, (int, float, str)):
                try:
                    expires_at = float(raw_exp)
                except ValueError:
                    expires_at = 0.0
            has_live_oauth = bool(
                oauth_session.get("access_token")
                and (expires_at <= 0.0 or expires_at > time.time() or oauth_session.get("refresh_token"))
            )
            library_connected = bool(base_url and (bearer or has_live_oauth))

            return {
                "frontier": settings["frontier"],
                "fast": settings["fast"],
                "providers": providers_public,
                "frontier_configured": frontier_configured,
                "fast_configured": fast_configured,
                "needs_api_key_prompt": needs_api_key_prompt,
                "ephemeral_only": self.ephemeral_only,
                "library_url": base_url,
                "library_has_password": bool(pw),
                "library_masked_password": mask_secret(pw),
                "library_has_bearer_token": bool(bearer),
                "library_masked_bearer_token": mask_secret(bearer),
                "library_connected": library_connected,
                "library_configured": bool(base_url and (pw or bearer or has_live_oauth)),
                "example_slot": settings["example_slot"],
                "scheduler_enabled": settings["scheduler_enabled"],
                "scheduler_interval_seconds": settings["scheduler_interval_seconds"],
            }

    def update_settings(
        self,
        patch: dict[str, Any],
        *,
        persist: bool | None = None,
    ) -> dict[str, Any]:
        """Update non-secret settings and secrets (preserving omitted/masked secret fields)."""
        if not isinstance(patch, dict):
            raise ValueError("Settings payload must be a JSON object.")

        if persist is not None:
            if not isinstance(persist, bool):
                raise ValueError("'persist' must be a boolean.")
            persist_requested = persist
        elif "persist" in patch and patch["persist"] is not None:
            if not isinstance(patch["persist"], bool):
                raise ValueError("'persist' must be a boolean.")
            persist_requested = patch["persist"]
        else:
            persist_requested = True

        with self._lock:
            current = self._load_stored_settings_unlocked()
            secrets_data = self._read_secrets_unlocked()
            settings_to_save: dict[str, Any] = {}
            secrets_dirty = False
            library_creds_changed = False
            effective_persist_keys = (not self.ephemeral_only) and persist_requested
            pending_api_keys: dict[str, str] = {}

            for slot_name in ("frontier", "fast"):
                if slot_name in patch and patch[slot_name] is not None:
                    slot_in = patch[slot_name]
                    if not isinstance(slot_in, dict):
                        raise ValueError(f"'{slot_name}' must be an object.")
                    slot_next = dict(current[slot_name])
                    if "provider" in slot_in and slot_in["provider"] is not None:
                        if not isinstance(slot_in["provider"], str):
                            raise ValueError(f"'{slot_name}.provider' must be a string.")
                        provider = slot_in["provider"].strip().lower()
                        if provider not in VALID_PROVIDERS:
                            raise ValueError(
                                f"Unsupported provider '{provider}'. Expected one of: gemini, anthropic, openai."
                            )
                        slot_next["provider"] = provider
                    if "model" in slot_in and slot_in["model"] is not None:
                        if not isinstance(slot_in["model"], str):
                            raise ValueError(f"'{slot_name}.model' must be a string.")
                        model = slot_in["model"].strip()
                        if not model:
                            raise ValueError(f"'{slot_name}.model' cannot be empty.")
                        slot_next["model"] = model
                    if "base_url" in slot_in and slot_in["base_url"] is not None:
                        clean_base = validate_http_url(
                            slot_in["base_url"],
                            field_name=f"{slot_name}.base_url",
                            allow_empty=True,
                        ).rstrip("/")
                        slot_next["base_url"] = clean_base
                    settings_to_save[slot_name] = slot_next

            if "example_slot" in patch and patch["example_slot"] is not None:
                if not isinstance(patch["example_slot"], str):
                    raise ValueError("'example_slot' must be a string.")
                ex_slot = patch["example_slot"].strip().lower()
                if ex_slot not in ("fast", "frontier"):
                    raise ValueError("'example_slot' must be 'fast' or 'frontier'.")
                settings_to_save["example_slot"] = ex_slot

            prev_lib_url = current["library_url"]
            next_lib_url = prev_lib_url
            if "library_url" in patch and patch["library_url"] is not None:
                if not isinstance(patch["library_url"], str):
                    raise ValueError("'library_url' must be a string.")
                norm_lib = normalize_library_url(patch["library_url"])
                if norm_lib:
                    validate_http_url(norm_lib, field_name="library_url", allow_empty=False)
                next_lib_url = norm_lib
                settings_to_save["library_url"] = next_lib_url

            if "scheduler_enabled" in patch and patch["scheduler_enabled"] is not None:
                if not isinstance(patch["scheduler_enabled"], bool):
                    raise ValueError("'scheduler_enabled' must be a boolean.")
                settings_to_save["scheduler_enabled"] = patch["scheduler_enabled"]

            if "scheduler_interval_seconds" in patch and patch["scheduler_interval_seconds"] is not None:
                raw_int = patch["scheduler_interval_seconds"]
                if isinstance(raw_int, bool) or not isinstance(raw_int, int):
                    raise ValueError("'scheduler_interval_seconds' must be a positive integer.")
                if raw_int < 1:
                    raise ValueError("'scheduler_interval_seconds' must be >= 1.")
                settings_to_save["scheduler_interval_seconds"] = raw_int

            if "api_keys" in patch and patch["api_keys"] is not None:
                api_keys_in = patch["api_keys"]
                if not isinstance(api_keys_in, dict):
                    raise ValueError("'api_keys' must be an object.")
                for provider, raw_key in api_keys_in.items():
                    if not isinstance(provider, str):
                        raise ValueError("Provider names in 'api_keys' must be strings.")
                    prov = provider.strip().lower()
                    if prov not in VALID_PROVIDERS:
                        raise ValueError(f"Unsupported provider '{provider}' in api_keys.")
                    if raw_key is None or is_masked_placeholder(raw_key):
                        continue
                    if not isinstance(raw_key, str):
                        raise ValueError(f"API key for '{prov}' must be a string.")
                    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_key):
                        raise ValueError(f"API key for '{prov}' contains invalid control characters.")
                    pending_api_keys[prov] = raw_key.strip()

            # Switching to a different non-empty Library host clears old host's password/bearer
            # unless the caller supplied new credentials in the same patch.
            lib_host_changed = bool(prev_lib_url and next_lib_url != prev_lib_url)
            pw_explicitly_set = (
                "library_password" in patch
                and patch["library_password"] is not None
                and not is_masked_placeholder(patch["library_password"])
            )
            bearer_explicitly_set = (
                "library_bearer_token" in patch
                and patch["library_bearer_token"] is not None
                and not is_masked_placeholder(patch["library_bearer_token"])
            )
            if lib_host_changed:
                library_creds_changed = True
                if not pw_explicitly_set and secrets_data["library_password"]:
                    secrets_data["library_password"] = ""
                    secrets_dirty = True
                if not bearer_explicitly_set and secrets_data["library_bearer_token"]:
                    secrets_data["library_bearer_token"] = ""
                    secrets_dirty = True

            if "library_password" in patch:
                raw_pw = patch["library_password"]
                if raw_pw is not None and not is_masked_placeholder(raw_pw):
                    if not isinstance(raw_pw, str):
                        raise ValueError("'library_password' must be a string.")
                    new_pw = raw_pw
                    pw_changed = new_pw != secrets_data["library_password"]
                    has_cached_tokens = any(
                        isinstance(sess, dict)
                        and (sess.get("access_token") or sess.get("refresh_token"))
                        for sess in secrets_data.get("oauth_sessions", {}).values()
                    )
                    if pw_changed or (not new_pw and has_cached_tokens):
                        secrets_data["library_password"] = new_pw
                        for sess in secrets_data.get("oauth_sessions", {}).values():
                            if isinstance(sess, dict):
                                for tok_key in (
                                    "access_token",
                                    "refresh_token",
                                    "expires_at",
                                    "expires_in",
                                    "token_type",
                                ):
                                    sess.pop(tok_key, None)
                        secrets_dirty = True
                        library_creds_changed = True

            if "library_bearer_token" in patch:
                raw_tok = patch["library_bearer_token"]
                if raw_tok is not None and not is_masked_placeholder(raw_tok):
                    if not isinstance(raw_tok, str):
                        raise ValueError("'library_bearer_token' must be a string.")
                    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_tok):
                        raise ValueError("'library_bearer_token' contains invalid control characters.")
                    new_tok = raw_tok.strip()
                    if new_tok != secrets_data["library_bearer_token"]:
                        secrets_data["library_bearer_token"] = new_tok
                        secrets_dirty = True
                        library_creds_changed = True

            if pending_api_keys:
                if effective_persist_keys:
                    for prov, cleaned in pending_api_keys.items():
                        self._ephemeral_api_keys.pop(prov, None)
                        secrets_data["api_keys"][prov] = cleaned
                    secrets_dirty = True
                else:
                    for prov, cleaned in pending_api_keys.items():
                        if cleaned == "" and not secrets_data["api_keys"].get(prov, ""):
                            self._ephemeral_api_keys.pop(prov, None)
                        else:
                            self._ephemeral_api_keys[prov] = cleaned

            if secrets_dirty:
                self._write_secrets_unlocked(secrets_data)
            if settings_to_save:
                self._db.set_settings(settings_to_save)
            if library_creds_changed:
                self._library_creds_epoch += 1

            return self.get_public_settings()
