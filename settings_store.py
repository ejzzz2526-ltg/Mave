"""Persistent settings store for Mave (.env + os.environ + live config sync)."""

import os
import re
import sys
import tempfile
import threading

from dotenv import dotenv_values

import config
import tools_spotify

DEFAULT_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

MANAGED_KEYS = (
    "GEMINI_API_KEY",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
    "MAVE_DEBUG",
    "MAVE_VOICE_NAME",
    "MAVE_INPUT_DEVICE",
    "MAVE_LIVE_MODEL",
    "MAVE_CODING_MODEL",
    "MAVE_CODING_EFFORT",
    "MAVE_UI_MODE",
    "MAVE_ACCESS_MODE",
    "MAVE_WORKSPACE_DIR",
    "MAVE_PTT_MODE",
    "MAVE_PTT_SHORTCUT",
    "MAVE_BARGE_IN",
    "MAVE_REMINDER_AUDIO",
)

BOOL_KEYS = frozenset({
    "MAVE_DEBUG",
    "MAVE_PTT_MODE",
    "MAVE_BARGE_IN",
    "MAVE_REMINDER_AUDIO",
})

SPOTIFY_KEYS = frozenset({
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
})

_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_lock = threading.RLock()


def _default_settings():
    return {
        "GEMINI_API_KEY": "",
        "SPOTIFY_CLIENT_ID": "",
        "SPOTIFY_CLIENT_SECRET": "",
        "SPOTIFY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
        "MAVE_DEBUG": False,
        "MAVE_VOICE_NAME": "Pulcherrima",
        "MAVE_INPUT_DEVICE": "",
        "MAVE_LIVE_MODEL": getattr(config, "DEFAULT_LIVE_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025"),
        "MAVE_CODING_MODEL": getattr(config, "DEFAULT_CODING_MODEL", "gemini-2.5-pro"),
        "MAVE_CODING_EFFORT": "medium",
        "MAVE_UI_MODE": "assistant",
        "MAVE_ACCESS_MODE": "with_permission",
        "MAVE_WORKSPACE_DIR": os.path.expanduser("~"),
        "MAVE_PTT_MODE": False,
        "MAVE_PTT_SHORTCUT": getattr(config, "DEFAULT_PTT_SHORTCUT", "F8"),
        "MAVE_BARGE_IN": False,
        "MAVE_REMINDER_AUDIO": True,
    }


def _to_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _normalize_settings(raw_values):
    defaults = _default_settings()
    normalized = {}

    for key in MANAGED_KEYS:
        val = raw_values.get(key)
        if key in BOOL_KEYS:
            normalized[key] = _to_bool(val, defaults[key])
            continue

        text = "" if val is None else str(val).replace("\r", "").replace("\n", "").strip()
        if key == "SPOTIFY_REDIRECT_URI":
            normalized[key] = text or defaults[key]
        elif key == "MAVE_VOICE_NAME":
            normalized[key] = text if text in config.VOICE_STYLES else defaults[key]
        elif key == "MAVE_INPUT_DEVICE":
            if text.lower() in ("none", "default", "system default"):
                normalized[key] = ""
            else:
                normalized[key] = text
        elif key == "MAVE_LIVE_MODEL":
            normalized[key] = text or defaults[key]
        elif key == "MAVE_CODING_MODEL":
            normalized[key] = text or defaults[key]
        elif key == "MAVE_CODING_EFFORT":
            normalized[key] = config._normalize_effort_level(text, default=defaults[key])
        elif key == "MAVE_UI_MODE":
            normalized[key] = config._normalize_ui_mode(text, default=defaults[key])
        elif key == "MAVE_ACCESS_MODE":
            normalized[key] = config._normalize_access_mode(text, default=defaults[key])
        elif key == "MAVE_PTT_SHORTCUT":
            if val is None or isinstance(val, bool):
                normalized[key] = defaults[key]
            else:
                normalized[key] = config._normalize_ptt_shortcut(text, default=defaults[key])
        elif key == "MAVE_WORKSPACE_DIR":
            if text:
                if os.name == "nt" and len(text) == 2 and text[0].isalpha() and text[1] == ":":
                    text = f"{text}\\"
                normalized[key] = os.path.expanduser(text)
            else:
                normalized[key] = defaults[key]
        else:
            normalized[key] = text

    return normalized


def _to_env_string(key, value):
    if key in BOOL_KEYS:
        return "true" if _to_bool(value) else "false"
    if value is None:
        return ""
    return str(value).replace("\r", "").replace("\n", "").strip()


def _format_env_value(value):
    clean = str(value).replace("\r", "").replace("\n", "")
    if clean == "":
        return '""'
    needs_quotes = (
        clean != clean.strip()
        or any(ch in clean for ch in (" ", "\t", "#", '"', "'", "$", "=", "\\"))
    )
    if not needs_quotes:
        return clean
    escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _set_secure_permissions(path):
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _write_env_atomic(env_path, updates_str):
    target_path = os.path.abspath(env_path)
    parent_dir = os.path.dirname(target_path) or "."
    os.makedirs(parent_dir, exist_ok=True)

    existing_lines = []
    if os.path.isfile(target_path):
        with open(target_path, "r", encoding="utf-8-sig", errors="replace") as f:
            existing_lines = f.read().splitlines()

    remaining = dict(updates_str)
    written_keys = set()
    new_lines = []
    for line in existing_lines:
        match = _ENV_LINE_RE.match(line)
        if match:
            key = match.group(1)
            if key in remaining:
                new_lines.append(f"{key}={_format_env_value(remaining.pop(key))}")
                written_keys.add(key)
                continue
            if key in written_keys:
                # Drop stale duplicate lines for keys we just updated
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={_format_env_value(val)}")

    content = "\n".join(new_lines) + ("\n" if new_lines else "")

    fd, tmp_path = tempfile.mkstemp(prefix=".env.tmp.", dir=parent_dir)
    try:
        _set_secure_permissions(tmp_path)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target_path)
        _set_secure_permissions(target_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def apply_settings_to_config(settings):
    """Apply a normalized settings dictionary onto os.environ and config module."""
    norm = _normalize_settings(settings)

    for key in MANAGED_KEYS:
        os.environ[key] = _to_env_string(key, norm[key])

    config.GEMINI_API_KEY = norm["GEMINI_API_KEY"]
    config.SPOTIFY_CLIENT_ID = norm["SPOTIFY_CLIENT_ID"] or None
    config.SPOTIFY_CLIENT_SECRET = norm["SPOTIFY_CLIENT_SECRET"] or None
    config.SPOTIFY_REDIRECT_URI = norm["SPOTIFY_REDIRECT_URI"]
    config.DEBUG = bool(norm["MAVE_DEBUG"])
    config.GEMINI_VOICE_NAME = norm["MAVE_VOICE_NAME"]
    config.INPUT_DEVICE = config._parse_input_device(norm["MAVE_INPUT_DEVICE"])
    config.GEMINI_LIVE_MODEL = norm["MAVE_LIVE_MODEL"]
    config.GEMINI_CODING_MODEL = norm["MAVE_CODING_MODEL"]
    config.CODING_EFFORT_LEVEL = norm["MAVE_CODING_EFFORT"]
    config.UI_MODE = norm["MAVE_UI_MODE"]
    config.ACCESS_MODE = norm["MAVE_ACCESS_MODE"]
    config.CODING_WORKSPACE_DIR = norm["MAVE_WORKSPACE_DIR"]
    config.PTT_MODE = bool(norm["MAVE_PTT_MODE"])
    config.PTT_SHORTCUT = norm["MAVE_PTT_SHORTCUT"]
    config.BARGE_IN = bool(norm["MAVE_BARGE_IN"])
    config.REMINDER_AUDIO = bool(norm["MAVE_REMINDER_AUDIO"])

    access_mod = sys.modules.get("access_control")
    if access_mod is not None and hasattr(access_mod, "set_access_mode"):
        access_mod.set_access_mode(config.ACCESS_MODE)

    coding_mod = sys.modules.get("coding_agent")
    if coding_mod is not None and hasattr(coding_mod, "set_coding_effort"):
        coding_mod.set_coding_effort(config.CODING_EFFORT_LEVEL)

    return norm


def load_settings(env_path=None, apply_to_config=True) -> dict:
    """Load settings from .env (and os.environ when env_path is None) and sync config."""
    with _lock:
        target_path = os.path.abspath(env_path) if env_path else DEFAULT_ENV_PATH
        file_vals = dotenv_values(target_path) if os.path.isfile(target_path) else {}

        merged = _default_settings()
        for key in MANAGED_KEYS:
            if key in file_vals and file_vals[key] is not None:
                merged[key] = file_vals[key]
            elif env_path is None and key in os.environ:
                merged[key] = os.environ[key]

        if env_path is None and "MAVE_DEBUG" not in file_vals and "MAVE_DEBUG" not in os.environ:
            if "DEBUG" in os.environ:
                merged["MAVE_DEBUG"] = os.environ["DEBUG"]

        normalized = _normalize_settings(merged)
        if apply_to_config:
            apply_settings_to_config(normalized)
        return dict(normalized)


def save_settings(updates: dict, env_path=None) -> dict:
    """Persist managed updates to .env, os.environ, and live config attributes."""
    if not isinstance(updates, dict):
        raise TypeError("updates must be a dict")

    with _lock:
        target_path = os.path.abspath(env_path) if env_path else DEFAULT_ENV_PATH

        prev_spotify = (
            (getattr(config, "SPOTIFY_CLIENT_ID", None) or "").strip(),
            (getattr(config, "SPOTIFY_CLIENT_SECRET", None) or "").strip(),
            (getattr(config, "SPOTIFY_REDIRECT_URI", None) or "").strip(),
        )

        current = load_settings(env_path=target_path if env_path else None, apply_to_config=False)
        for key, value in updates.items():
            if key in MANAGED_KEYS:
                current[key] = value

        normalized = _normalize_settings(current)

        # Persist all managed keys present in updates plus any already in target_path
        existing_file_vals = dotenv_values(target_path) if os.path.isfile(target_path) else {}
        to_write = {}
        for key in MANAGED_KEYS:
            if key in updates or key in existing_file_vals:
                to_write[key] = _to_env_string(key, normalized[key])

        if to_write:
            _write_env_atomic(target_path, to_write)

        apply_settings_to_config(normalized)

        new_spotify = (
            normalized["SPOTIFY_CLIENT_ID"],
            normalized["SPOTIFY_CLIENT_SECRET"],
            normalized["SPOTIFY_REDIRECT_URI"],
        )
        if any(k in updates for k in SPOTIFY_KEYS) or new_spotify != prev_spotify:
            tools_spotify.reset_client()

        return dict(normalized)


def fetch_available_models(api_key: str) -> tuple[list[str], list[str]]:
    """Query Gemini models.list() and return (live_models, coding_models) with safe fallback."""
    fallback_live = list(getattr(config, "LIVE_MODELS", []))
    fallback_coding = list(getattr(config, "CODING_MODELS", []))

    key = (api_key or "").strip()
    if not key:
        return fallback_live, fallback_coding

    try:
        from google import genai

        client = genai.Client(api_key=key)
        live_models = []
        coding_models = []

        for model in client.models.list():
            raw_name = getattr(model, "name", "") or ""
            model_id = raw_name.split("/", 1)[1] if raw_name.startswith("models/") else raw_name
            model_id = model_id.strip()
            if not model_id:
                continue

            lower_id = model_id.lower()
            actions = [
                str(action).lower()
                for action in (getattr(model, "supported_actions", None) or [])
            ]

            if actions:
                is_live = any("bidi" in action for action in actions)
                supports_generate = "generatecontent" in actions
            else:
                is_live = "live" in lower_id or "native-audio" in lower_id
                supports_generate = "gemini" in lower_id and not is_live

            if is_live:
                live_models.append(model_id)

            is_excluded_for_coding = any(
                token in lower_id
                for token in (
                    "embedding",
                    "imagen",
                    "veo",
                    "aqa",
                    "-tts",
                    "native-audio",
                    "live",
                    "-image",
                )
            )
            if supports_generate and "gemini" in lower_id and not is_excluded_for_coding:
                coding_models.append(model_id)

        return (
            sorted(set(live_models)) if live_models else fallback_live,
            sorted(set(coding_models)) if coding_models else fallback_coding,
        )
    except Exception:
        return fallback_live, fallback_coding
