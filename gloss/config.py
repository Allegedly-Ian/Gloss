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
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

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
    cleaned = (url or "").strip()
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


def resolve_data_paths(
    data_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> tuple[Path, Path, Path]:
    """Resolve `(data_dir, db_path, secrets_path)` outside the repository by default."""
    env_data_dir = os.environ.get("GLOSS_DATA_DIR")
    env_db_path = os.environ.get("GLOSS_DB_PATH")

    effective_data_dir = Path(data_dir) if data_dir is not None else (
        Path(env_data_dir) if env_data_dir else None
    )
    effective_db_path = Path(db_path) if db_path is not None else (
        Path(env_db_path) if env_db_path else None
    )

    if effective_data_dir is None and effective_db_path is not None:
        effective_data_dir = effective_db_path.expanduser().resolve().parent
    elif effective_data_dir is None:
        xdg_home = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg_home).expanduser() if xdg_home else (Path.home() / ".local" / "share")
        effective_data_dir = (base / "gloss").resolve()
    else:
        effective_data_dir = effective_data_dir.expanduser().resolve()

    effective_data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(effective_data_dir, 0o700)
    except OSError:
        pass

    if effective_db_path is None:
        effective_db_path = effective_data_dir / "gloss.db"
    else:
        effective_db_path = effective_db_path.expanduser().resolve()
        effective_db_path.parent.mkdir(parents=True, exist_ok=True)

    secrets_path = effective_data_dir / "secrets.json"
    return effective_data_dir, effective_db_path, secrets_path


class ConfigStore:
    """Thread-safe configuration and `0600` secret file manager."""

    def __init__(self, db: "Database", secrets_path: Path) -> None:
        self._db = db
        self.secrets_path = Path(secrets_path)
        self._lock = threading.RLock()
        self._ensure_secrets_file()

    def _ensure_secrets_file(self) -> None:
        with self._lock:
            self.secrets_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.secrets_path.parent, 0o700)
            except OSError:
                pass
            if not self.secrets_path.exists():
                self._write_secrets_unlocked(copy.deepcopy(DEFAULT_SECRETS))
            else:
                try:
                    os.chmod(self.secrets_path, 0o600)
                except OSError:
                    pass

    def _read_secrets_unlocked(self) -> dict[str, Any]:
        if not self.secrets_path.exists():
            return copy.deepcopy(DEFAULT_SECRETS)
        try:
            raw = self.secrets_path.read_text(encoding="utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
        except (OSError, json.JSONDecodeError):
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
            result["oauth_sessions"] = parsed["oauth_sessions"]
        return result

    def _write_secrets_unlocked(self, data: dict[str, Any]) -> None:
        tmp_path = self.secrets_path.with_name(f".{self.secrets_path.name}.tmp.{os.getpid()}")
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.secrets_path)
        try:
            os.chmod(self.secrets_path, 0o600)
        except OSError:
            pass

    def _load_stored_settings_unlocked(self) -> dict[str, Any]:
        raw_map = self._db.get_all_settings()
        merged = copy.deepcopy(DEFAULT_PUBLIC_SETTINGS)
        for key in ("frontier", "fast"):
            slot = raw_map.get(key)
            if isinstance(slot, dict):
                provider = str(slot.get("provider") or merged[key]["provider"]).lower()
                if provider in VALID_PROVIDERS:
                    merged[key]["provider"] = provider
                model = str(slot.get("model") or "").strip()
                if model:
                    merged[key]["model"] = model
                base_url = str(slot.get("base_url") or "").strip().rstrip("/")
                merged[key]["base_url"] = base_url

        if raw_map.get("example_slot") in ("fast", "frontier"):
            merged["example_slot"] = raw_map["example_slot"]
        if isinstance(raw_map.get("library_url"), str):
            merged["library_url"] = normalize_library_url(raw_map["library_url"])
        if isinstance(raw_map.get("scheduler_enabled"), bool):
            merged["scheduler_enabled"] = raw_map["scheduler_enabled"]
        if isinstance(raw_map.get("scheduler_interval_seconds"), (int, float)):
            interval = int(raw_map["scheduler_interval_seconds"])
            merged["scheduler_interval_seconds"] = max(1, interval)
        return merged

    def get_slot_config(self, slot_name: str) -> dict[str, str]:
        """Return `{provider, model, base_url, api_key}` for `frontier` or `fast`."""
        if slot_name not in ("frontier", "fast"):
            raise ValueError(f"Unknown LLM slot: {slot_name}")
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets = self._read_secrets_unlocked()
            slot = dict(settings[slot_name])
            provider = slot["provider"]
            slot["api_key"] = secrets["api_keys"].get(provider, "")
            return slot

    def is_slot_configured(self, slot_name: str) -> bool:
        slot = self.get_slot_config(slot_name)
        return bool(slot.get("provider") in VALID_PROVIDERS and slot.get("model") and slot.get("api_key"))

    def get_library_credentials(self) -> dict[str, Any]:
        """Return internal library URL, password, bearer override, and cached OAuth session."""
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets = self._read_secrets_unlocked()
            base_url = normalize_library_url(settings["library_url"])
            session = copy.deepcopy(secrets["oauth_sessions"].get(base_url, {})) if base_url else {}
            return {
                "library_url": base_url,
                "library_password": secrets["library_password"],
                "library_bearer_token": secrets["library_bearer_token"],
                "oauth_session": session,
            }

    def update_oauth_session(self, base_url: str, session_patch: dict[str, Any] | None) -> dict[str, Any]:
        """Atomically update or clear cached OAuth 2.1 registration/tokens for `base_url`."""
        norm_url = normalize_library_url(base_url)
        if not norm_url:
            return {}
        with self._lock:
            secrets = self._read_secrets_unlocked()
            sessions = secrets.setdefault("oauth_sessions", {})
            if session_patch is None:
                sessions.pop(norm_url, None)
                updated: dict[str, Any] = {}
            else:
                existing = dict(sessions.get(norm_url) or {})
                for k, v in session_patch.items():
                    if v is None:
                        existing.pop(k, None)
                    else:
                        existing[k] = v
                sessions[norm_url] = existing
                updated = copy.deepcopy(existing)
            self._write_secrets_unlocked(secrets)
            return updated

    def get_scheduler_config(self) -> tuple[bool, int]:
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            return bool(settings["scheduler_enabled"]), int(settings["scheduler_interval_seconds"])

    def redact_all_secrets(self, text: str) -> str:
        """Scrub all stored API keys and PDF Library credentials from an outbound error string."""
        if not text:
            return ""
        with self._lock:
            secrets_data = self._read_secrets_unlocked()
        candidates: list[str] = []
        api_keys = secrets_data.get("api_keys")
        if isinstance(api_keys, dict):
            for val in api_keys.values():
                if isinstance(val, str) and len(val) >= 3:
                    candidates.append(val)
        for key in ("library_password", "library_bearer_token"):
            val = secrets_data.get(key)
            if isinstance(val, str) and len(val) >= 3:
                candidates.append(val)
        oauth_sessions = secrets_data.get("oauth_sessions")
        if isinstance(oauth_sessions, dict):
            for sess in oauth_sessions.values():
                if not isinstance(sess, dict):
                    continue
                for tok_key in ("access_token", "refresh_token", "client_secret"):
                    val = sess.get(tok_key)
                    if isinstance(val, str) and len(val) >= 3:
                        candidates.append(val)
        cleaned = text
        for secret in sorted(set(candidates), key=len, reverse=True):
            cleaned = cleaned.replace(secret, "[REDACTED]")
        return cleaned

    def get_public_settings(self) -> dict[str, Any]:
        """Return settings dictionary safe for `GET /api/settings` with all secrets masked."""
        with self._lock:
            settings = self._load_stored_settings_unlocked()
            secrets = self._read_secrets_unlocked()

            providers_public: dict[str, dict[str, Any]] = {}
            for provider in ("gemini", "anthropic", "openai"):
                key_val = secrets["api_keys"].get(provider, "")
                providers_public[provider] = {
                    "has_key": bool(key_val),
                    "masked_key": mask_secret(key_val),
                    "presets": PROVIDER_PRESETS[provider],
                }

            base_url = settings["library_url"]
            pw = secrets["library_password"]
            bearer = secrets["library_bearer_token"]
            oauth_session = secrets["oauth_sessions"].get(base_url, {}) if base_url else {}
            expires_at = float(oauth_session.get("expires_at") or 0.0)
            has_live_oauth = bool(
                oauth_session.get("access_token")
                and (expires_at <= 0.0 or expires_at > time.time() or oauth_session.get("refresh_token"))
            )
            library_connected = bool(base_url and (bearer or has_live_oauth))

            return {
                "frontier": settings["frontier"],
                "fast": settings["fast"],
                "providers": providers_public,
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

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Update non-secret settings and secrets (preserving omitted/masked secret fields)."""
        if not isinstance(patch, dict):
            raise ValueError("Settings payload must be a JSON object.")

        with self._lock:
            current = self._load_stored_settings_unlocked()
            secrets = self._read_secrets_unlocked()
            settings_to_save: dict[str, Any] = {}
            secrets_dirty = False

            for slot_name in ("frontier", "fast"):
                if slot_name in patch and patch[slot_name] is not None:
                    slot_in = patch[slot_name]
                    if not isinstance(slot_in, dict):
                        raise ValueError(f"'{slot_name}' must be an object.")
                    slot_next = dict(current[slot_name])
                    if "provider" in slot_in and slot_in["provider"] is not None:
                        provider = str(slot_in["provider"]).strip().lower()
                        if provider not in VALID_PROVIDERS:
                            raise ValueError(
                                f"Unsupported provider '{provider}'. Expected one of: gemini, anthropic, openai."
                            )
                        slot_next["provider"] = provider
                    if "model" in slot_in and slot_in["model"] is not None:
                        model = str(slot_in["model"]).strip()
                        if not model:
                            raise ValueError(f"'{slot_name}.model' cannot be empty.")
                        slot_next["model"] = model
                    if "base_url" in slot_in and slot_in["base_url"] is not None:
                        slot_next["base_url"] = str(slot_in["base_url"]).strip().rstrip("/")
                    settings_to_save[slot_name] = slot_next

            if "example_slot" in patch and patch["example_slot"] is not None:
                ex_slot = str(patch["example_slot"]).strip().lower()
                if ex_slot not in ("fast", "frontier"):
                    raise ValueError("'example_slot' must be 'fast' or 'frontier'.")
                settings_to_save["example_slot"] = ex_slot

            if "library_url" in patch and patch["library_url"] is not None:
                settings_to_save["library_url"] = normalize_library_url(str(patch["library_url"]))

            if "scheduler_enabled" in patch and patch["scheduler_enabled"] is not None:
                if not isinstance(patch["scheduler_enabled"], bool):
                    raise ValueError("'scheduler_enabled' must be a boolean.")
                settings_to_save["scheduler_enabled"] = patch["scheduler_enabled"]

            if "scheduler_interval_seconds" in patch and patch["scheduler_interval_seconds"] is not None:
                try:
                    interval = int(patch["scheduler_interval_seconds"])
                except (TypeError, ValueError) as exc:
                    raise ValueError("'scheduler_interval_seconds' must be a positive integer.") from exc
                if interval < 1:
                    raise ValueError("'scheduler_interval_seconds' must be >= 1.")
                settings_to_save["scheduler_interval_seconds"] = interval

            if "api_keys" in patch and patch["api_keys"] is not None:
                api_keys_in = patch["api_keys"]
                if not isinstance(api_keys_in, dict):
                    raise ValueError("'api_keys' must be an object.")
                for provider, raw_key in api_keys_in.items():
                    prov = str(provider).strip().lower()
                    if prov not in VALID_PROVIDERS:
                        raise ValueError(f"Unsupported provider '{provider}' in api_keys.")
                    if raw_key is None or is_masked_placeholder(raw_key):
                        continue
                    secrets["api_keys"][prov] = str(raw_key).strip()
                    secrets_dirty = True

            if "library_password" in patch:
                raw_pw = patch["library_password"]
                if raw_pw is not None and not is_masked_placeholder(raw_pw):
                    new_pw = str(raw_pw)
                    pw_changed = new_pw != secrets["library_password"]
                    has_cached_tokens = any(
                        isinstance(sess, dict)
                        and (sess.get("access_token") or sess.get("refresh_token"))
                        for sess in secrets.get("oauth_sessions", {}).values()
                    )
                    if pw_changed or (not new_pw and has_cached_tokens):
                        secrets["library_password"] = new_pw
                        for sess in secrets.get("oauth_sessions", {}).values():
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

            if "library_bearer_token" in patch:
                raw_tok = patch["library_bearer_token"]
                if raw_tok is not None and not is_masked_placeholder(raw_tok):
                    new_tok = str(raw_tok).strip()
                    if new_tok != secrets["library_bearer_token"]:
                        secrets["library_bearer_token"] = new_tok
                        secrets_dirty = True

            if settings_to_save:
                self._db.set_settings(settings_to_save)
            if secrets_dirty:
                self._write_secrets_unlocked(secrets)

            return self.get_public_settings()
