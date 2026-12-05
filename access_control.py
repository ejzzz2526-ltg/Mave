"""Thread-safe machine access control and permission guardrails for Mave."""

from __future__ import annotations

import os
import threading
from typing import Callable

import config

ACCESS_MODES: tuple[str, ...] = ("restricted", "with_permission", "full_control")
DEFAULT_ACCESS_MODE: str = "with_permission"

ACCESS_MODE_LABELS: dict[str, str] = {
    "restricted": "Restricted",
    "with_permission": "With Permission",
    "full_control": "Full Control",
}

ACCESS_MODE_DESCRIPTIONS: dict[str, str] = {
    "restricted": (
        "Read-only status and file reads strictly scoped to Mave's safe mave_files sandbox. "
        "Blocks all file writes, folder creation, and system controls."
    ),
    "with_permission": (
        "Allows non-destructive file reads across your drives directly (still protecting secrets, "
        "kernel pseudo-filesystems, and Mave internals), and asks for confirmation before file "
        "writes, folder creation, or system control actions."
    ),
    "full_control": (
        "Allows entire-drive file operations and system controls without prompting, while preserving "
        "core safety protections for secrets, critical OS system directories, Mave internals, and "
        "critical system processes."
    ),
}

READ_ACTIONS: frozenset[str] = frozenset({"list_files", "read_file", "system_status"})
CONTROLLED_ACTIONS: frozenset[str] = frozenset({
    "write_file",
    "create_folder",
    "open_app",
    "close_app",
    "set_system_volume",
    "set_system_mute",
})

_MODE_ALIASES: dict[str, str] = {
    "restricted": "restricted",
    "with_permission": "with_permission",
    "with permission": "with_permission",
    "with-permission": "with_permission",
    "permission": "with_permission",
    "prompt": "with_permission",
    "ask": "with_permission",
    "full_control": "full_control",
    "full control": "full_control",
    "full-control": "full_control",
    "full": "full_control",
}


def normalize_access_mode(mode: str) -> str:
    """Normalize a user or config access-mode string into a canonical mode key."""
    if not isinstance(mode, str):
        raise ValueError(f"Invalid access mode: {mode!r}. Expected one of {ACCESS_MODES}.")
    cleaned = " ".join(mode.strip().lower().split())
    if cleaned in _MODE_ALIASES:
        return _MODE_ALIASES[cleaned]
    underscored = cleaned.replace("-", "_").replace(" ", "_")
    if underscored in ACCESS_MODES:
        return underscored
    raise ValueError(f"Invalid access mode: {mode!r}. Expected one of {ACCESS_MODES}.")


def _initial_access_mode() -> str:
    raw = getattr(config, "ACCESS_MODE", None) or os.getenv("MAVE_ACCESS_MODE", DEFAULT_ACCESS_MODE)
    try:
        return normalize_access_mode(raw)
    except ValueError:
        return DEFAULT_ACCESS_MODE


_lock = threading.RLock()
_access_mode: str = _initial_access_mode()
_permission_handler: Callable[[str, str], bool] | None = None


def get_access_mode() -> str:
    """Return the active access mode ('restricted', 'with_permission', or 'full_control')."""
    with _lock:
        return _access_mode


def set_access_mode(mode: str) -> str:
    """Validate and set the active access mode in a thread-safe manner."""
    normalized = normalize_access_mode(mode)
    with _lock:
        global _access_mode
        _access_mode = normalized
        if hasattr(config, "ACCESS_MODE"):
            config.ACCESS_MODE = normalized
    return normalized


def set_permission_handler(callback: Callable[[str, str], bool] | None) -> None:
    """Register (or clear) the interactive confirmation callback(action_title, detail) -> bool."""
    if callback is not None and not callable(callback):
        raise TypeError("Permission handler must be callable or None.")
    with _lock:
        global _permission_handler
        _permission_handler = callback


def get_permission_handler() -> Callable[[str, str], bool] | None:
    """Return the currently registered permission handler, if any."""
    with _lock:
        return _permission_handler


def authorize(action_type: str, summary: str, detail: str = "") -> tuple[bool, str]:
    """Check whether `action_type` is permitted under the active access control mode.

    Returns `(True, "")` if permitted, or `(False, reason)` if denied.
    """
    action_key = (action_type or "").strip().lower()
    action_title = (summary or action_key or "System Action").strip()
    action_detail = (detail or "").strip()

    with _lock:
        mode = _access_mode
        handler = _permission_handler

    if mode == "full_control":
        return True, ""

    if action_key in READ_ACTIONS:
        return True, ""

    if mode == "restricted":
        return (
            False,
            f"'{action_title}' is blocked because Access Control is set to Restricted. "
            "Switch Access Control to 'With Permission' or 'Full Control' in Options to allow this.",
        )

    # Default / 'with_permission' mode: prompt the user for any mutating or system-control action.
    if handler is None:
        return (
            False,
            f"Permission denied by user: no permission prompt handler is registered for '{action_title}'.",
        )

    try:
        approved = bool(handler(action_title, action_detail))
    except Exception as exc:
        return (
            False,
            f"Permission denied by user: confirmation prompt failed for '{action_title}' ({exc}).",
        )

    if not approved:
        return False, f"Permission denied by user for '{action_title}'."

    return True, ""
