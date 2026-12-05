"""Completely separate Developer Mode memory, project, and conversation store.

Backed exclusively by config.DEV_MEMORY_FILE and config.DEV_CONVERSATIONS_FILE.
Never reads or writes Assistant Mode's memory.json, conversations.jsonl, or
conversations.fts.db.
"""

from __future__ import annotations

import copy
from datetime import datetime
import json
import os
import sys
import tempfile
import threading
import time
import uuid

import config

_lock = threading.RLock()

_INITIAL_DEV_MEMORY_FILE = config.DEV_MEMORY_FILE
_INITIAL_DEV_CONVERSATIONS_FILE = config.DEV_CONVERSATIONS_FILE

DEV_MEMORY_FILE = _INITIAL_DEV_MEMORY_FILE
DEV_CONVERSATIONS_FILE = _INITIAL_DEV_CONVERSATIONS_FILE


def _get_memory_file() -> str:
    if DEV_MEMORY_FILE != _INITIAL_DEV_MEMORY_FILE:
        return DEV_MEMORY_FILE
    return getattr(config, "DEV_MEMORY_FILE", DEV_MEMORY_FILE)


def _get_conversations_file() -> str:
    if DEV_CONVERSATIONS_FILE != _INITIAL_DEV_CONVERSATIONS_FILE:
        return DEV_CONVERSATIONS_FILE
    return getattr(config, "DEV_CONVERSATIONS_FILE", DEV_CONVERSATIONS_FILE)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _atomic_write_json(path: str, payload: dict) -> None:
    """Write JSON atomically via a temp file in the same directory."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_dev_", suffix=".json", dir=parent)
    fd_owned = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd_owned = True
            json.dump(payload, f, indent=2, ensure_ascii=False)
        for attempt in range(5):
            try:
                os.replace(tmp_path, abs_path)
                break
            except PermissionError:
                if sys.platform != "win32" or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        if not fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_json_dict(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError):
        return {}


def _normalize_project_path(path: str | None) -> str:
    if path is None or isinstance(path, bool):
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    if os.name == "nt" and len(raw) == 2 and raw[0].isalpha() and raw[1] == ":":
        raw = f"{raw}\\"
    return os.path.abspath(os.path.expanduser(raw))


def _project_key(path: str | None) -> str:
    norm = _normalize_project_path(path)
    return os.path.normcase(norm) if norm else ""


def _clean_notes_list(raw_notes) -> list[str]:
    if not isinstance(raw_notes, list):
        return []
    return [
        str(item).strip()
        for item in raw_notes
        if item is not None and str(item).strip()
    ]


def _load_memory_store() -> dict:
    raw = _read_json_dict(_get_memory_file())

    projects_out: list[dict] = []
    seen_keys: set[str] = set()
    raw_projects = raw.get("projects", [])
    if isinstance(raw_projects, list):
        for item in raw_projects:
            if not isinstance(item, dict):
                continue
            norm_path = _normalize_project_path(item.get("path"))
            if not norm_path:
                continue
            key = os.path.normcase(norm_path)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            name = str(item.get("name") or "").strip() or os.path.basename(norm_path.rstrip("/\\")) or norm_path
            last_opened = str(item.get("last_opened") or "").strip()
            projects_out.append({
                "path": norm_path,
                "name": name,
                "last_opened": last_opened,
            })

    active_project = _normalize_project_path(raw.get("active_project"))
    global_notes = _clean_notes_list(raw.get("global_notes", []))

    project_notes: dict[str, list[str]] = {}
    raw_proj_notes = raw.get("project_notes", {})
    if isinstance(raw_proj_notes, dict):
        for k, v in raw_proj_notes.items():
            pkey = _project_key(k)
            if not pkey:
                continue
            cleaned = _clean_notes_list(v)
            if cleaned:
                existing = project_notes.setdefault(pkey, [])
                existing_lower = {n.lower() for n in existing}
                for note in cleaned:
                    if note.lower() not in existing_lower:
                        existing.append(note)
                        existing_lower.add(note.lower())

    return {
        "projects": projects_out,
        "active_project": active_project,
        "global_notes": global_notes,
        "project_notes": project_notes,
    }


def _save_memory_store(store: dict) -> None:
    _atomic_write_json(_get_memory_file(), store)


def _load_conversations_store() -> dict:
    raw = _read_json_dict(_get_conversations_file())
    convs_out: list[dict] = []
    seen_ids: set[str] = set()
    raw_convs = raw.get("conversations", [])
    if isinstance(raw_convs, list):
        for item in raw_convs:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            msgs_out: list[dict] = []
            raw_msgs = item.get("messages", [])
            if isinstance(raw_msgs, list):
                for m in raw_msgs:
                    if not isinstance(m, dict):
                        continue
                    mod_files = m.get("modified_files")
                    msgs_out.append({
                        "role": str(m.get("role") or "user").strip().lower() or "user",
                        "content": "" if m.get("content") is None else str(m.get("content")),
                        "timestamp": str(m.get("timestamp") or ""),
                        "model": m.get("model"),
                        "effort": m.get("effort"),
                        "modified_files": [str(p) for p in mod_files] if isinstance(mod_files, list) else [],
                    })
            convs_out.append({
                "id": cid,
                "title": str(item.get("title") or "").strip() or "New Chat",
                "project_dir": _normalize_project_path(item.get("project_dir")) if item.get("project_dir") else "",
                "created_at": str(item.get("created_at") or ""),
                "updated_at": str(item.get("updated_at") or item.get("created_at") or ""),
                "messages": msgs_out,
            })

    active_id = raw.get("active_conversation_id")
    active_id = str(active_id).strip() if active_id else None
    if active_id and active_id not in seen_ids:
        active_id = None

    return {
        "active_conversation_id": active_id,
        "conversations": convs_out,
    }


def _save_conversations_store(store: dict) -> None:
    _atomic_write_json(_get_conversations_file(), store)


# ---------------------------------------------------------------------------
# Projects API
# ---------------------------------------------------------------------------

def list_projects() -> list[dict]:
    """Return tracked Developer Mode projects sorted by last_opened descending."""
    with _lock:
        store = _load_memory_store()
        projects = list(store["projects"])
        projects.sort(key=lambda p: p.get("last_opened") or "", reverse=True)
        return copy.deepcopy(projects)


def add_project(path: str, name: str | None = None, set_active: bool = False) -> dict:
    """Register or update a project folder in dev_memory.json."""
    norm_path = _normalize_project_path(path)
    if not norm_path:
        raise ValueError("Project path cannot be empty.")

    with _lock:
        store = _load_memory_store()
        target_key = os.path.normcase(norm_path)
        now = _now_iso()
        explicit_name = str(name).strip() if name is not None and str(name).strip() else None
        derived_name = os.path.basename(norm_path.rstrip("/\\")) or norm_path

        updated_entry = None
        for entry in store["projects"]:
            if os.path.normcase(entry["path"]) == target_key:
                entry["path"] = norm_path
                if explicit_name is not None:
                    entry["name"] = explicit_name
                elif not entry.get("name"):
                    entry["name"] = derived_name
                entry["last_opened"] = now
                updated_entry = entry
                break

        if updated_entry is None:
            updated_entry = {
                "path": norm_path,
                "name": explicit_name or derived_name,
                "last_opened": now,
            }
            store["projects"].append(updated_entry)

        if set_active:
            store["active_project"] = norm_path
            config.CODING_WORKSPACE_DIR = norm_path

        _save_memory_store(store)
        return copy.deepcopy(updated_entry)


def remove_project(path: str) -> bool:
    """Remove a project from the tracked list; clears active_project if it matches."""
    target_key = _project_key(path)
    if not target_key:
        return False

    with _lock:
        store = _load_memory_store()
        orig_len = len(store["projects"])
        store["projects"] = [
            p for p in store["projects"] if os.path.normcase(p["path"]) != target_key
        ]
        removed = len(store["projects"]) != orig_len
        if store["active_project"] and os.path.normcase(store["active_project"]) == target_key:
            store["active_project"] = ""
            removed = True
        if removed:
            _save_memory_store(store)
        return removed


def get_active_project() -> str:
    """Return the active Developer Mode project path (or '' if unset)."""
    with _lock:
        store = _load_memory_store()
        return store.get("active_project", "")


def set_active_project(path: str | None) -> str:
    """Set the active Developer Mode project and sync config.CODING_WORKSPACE_DIR."""
    norm_path = _normalize_project_path(path)
    with _lock:
        store = _load_memory_store()
        if not norm_path:
            store["active_project"] = ""
            _save_memory_store(store)
            return ""

        target_key = os.path.normcase(norm_path)
        now = _now_iso()
        derived_name = os.path.basename(norm_path.rstrip("/\\")) or norm_path
        found = False
        for entry in store["projects"]:
            if os.path.normcase(entry["path"]) == target_key:
                entry["path"] = norm_path
                entry["last_opened"] = now
                found = True
                break
        if not found:
            store["projects"].append({
                "path": norm_path,
                "name": derived_name,
                "last_opened": now,
            })

        store["active_project"] = norm_path
        _save_memory_store(store)
        config.CODING_WORKSPACE_DIR = norm_path
        return norm_path


# ---------------------------------------------------------------------------
# Developer Notes / Memory API (global or per project_dir)
# ---------------------------------------------------------------------------

def load_dev_notes(project_dir: str | None = None) -> list[str]:
    """Return saved developer notes for a project_dir or globally when project_dir is None."""
    with _lock:
        store = _load_memory_store()
        pkey = _project_key(project_dir)
        if not pkey:
            return list(store["global_notes"])
        return list(store["project_notes"].get(pkey, []))


def add_dev_note(note: str, project_dir: str | None = None) -> bool:
    """Save a developer note globally or scoped to project_dir; returns True if added."""
    if note is None or isinstance(note, bool):
        return False
    clean = (note if isinstance(note, str) else str(note)).strip()
    if not clean:
        return False

    with _lock:
        store = _load_memory_store()
        pkey = _project_key(project_dir)
        if not pkey:
            notes = store["global_notes"]
        else:
            notes = store["project_notes"].setdefault(pkey, [])

        if clean.lower() in (existing.lower() for existing in notes):
            return False

        notes.append(clean)
        _save_memory_store(store)
        return True


def forget_dev_note(note_or_index: int | str, project_dir: str | None = None) -> str:
    """Remove a developer note by 1-based index, exact match, or unique substring."""
    with _lock:
        store = _load_memory_store()
        pkey = _project_key(project_dir)
        notes = store["global_notes"] if not pkey else store["project_notes"].get(pkey, [])

        if not notes:
            return "No saved developer notes to forget."

        if isinstance(note_or_index, bool):
            return "Invalid developer note identifier."

        idx = None
        if isinstance(note_or_index, int):
            idx = note_or_index
        elif isinstance(note_or_index, str):
            stripped = note_or_index.strip()
            if not stripped:
                return "No developer note or index specified."
            idx_candidate = stripped.lstrip("#").strip()
            if idx_candidate.isascii() and idx_candidate.isdigit():
                idx = int(idx_candidate)
        else:
            return "Invalid developer note identifier."

        def _commit() -> None:
            if pkey and not notes:
                store["project_notes"].pop(pkey, None)
            _save_memory_store(store)

        if idx is not None:
            if 1 <= idx <= len(notes):
                removed = notes.pop(idx - 1)
                _commit()
                return f'Forgot developer note #{idx}: "{removed}"'
            return f"Developer note index {idx} is out of range (1-{len(notes)})."

        needle = note_or_index.strip().lower()
        for i, existing in enumerate(notes):
            if existing.lower() == needle:
                removed = notes.pop(i)
                _commit()
                return f'Forgot developer note: "{removed}"'

        matches = [(i, existing) for i, existing in enumerate(notes) if needle in existing.lower()]
        if len(matches) == 1:
            match_idx, removed = matches[0]
            notes.pop(match_idx)
            _commit()
            return f'Forgot developer note: "{removed}"'
        if len(matches) > 1:
            preview = "; ".join(f"[{i + 1}] {text}" for i, text in matches[:5])
            return (
                f"Multiple developer notes match '{note_or_index}': {preview}. "
                "Please specify the number or exact text."
            )

        return f"No saved developer note matching '{note_or_index}'."


def build_dev_memory_block(project_dir: str | None = None) -> str:
    """Build a prompt block combining global and project-scoped developer notes."""
    with _lock:
        store = _load_memory_store()
        global_notes = list(store["global_notes"])
        pkey = _project_key(project_dir)
        project_notes = list(store["project_notes"].get(pkey, [])) if pkey else []

    if not global_notes and not project_notes:
        return ""

    sections: list[str] = []
    if global_notes:
        lines = "\n".join(f"- {n}" for n in global_notes)
        sections.append(f"Developer Notes (Global):\n{lines}")
    if project_notes:
        norm_proj = _normalize_project_path(project_dir)
        proj_label = os.path.basename(norm_proj.rstrip("/\\")) or norm_proj
        lines = "\n".join(f"- {n}" for n in project_notes)
        sections.append(f"Developer Notes (Project: {proj_label}):\n{lines}")
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Conversations API
# ---------------------------------------------------------------------------

def create_conversation(
    project_dir: str | None = None,
    title: str | None = None,
    set_active: bool = True,
) -> dict:
    """Create and persist a new Developer Mode conversation.

    When ``project_dir`` is ``None``, automatically binds to ``get_active_project()``.
    """
    with _lock:
        resolved_project = get_active_project() if project_dir is None else project_dir
        store = _load_conversations_store()
        now = _now_iso()
        conv = {
            "id": f"dev_{uuid.uuid4().hex[:12]}",
            "title": (str(title).strip() if title is not None else "") or "New Chat",
            "project_dir": _normalize_project_path(resolved_project) if resolved_project else "",
            "created_at": now,
            "updated_at": now,
            "messages": [],
        }
        store["conversations"].append(conv)
        if set_active:
            store["active_conversation_id"] = conv["id"]
        _save_conversations_store(store)
        return copy.deepcopy(conv)


def list_conversations(project_dir: str | None = None) -> list[dict]:
    """Return Developer Mode conversations (newest first), optionally filtered by project_dir."""
    filter_key = _project_key(project_dir) if (project_dir is not None and str(project_dir).strip()) else ""
    with _lock:
        store = _load_conversations_store()
        convs = store["conversations"]
        if filter_key:
            convs = [c for c in convs if _project_key(c.get("project_dir")) == filter_key]
        # Preserve reverse-creation order on identical timestamps, then sort newest updated_at first
        ordered = list(reversed(convs))
        ordered.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
        return copy.deepcopy(ordered)


def get_conversation(conv_id: str | None) -> dict | None:
    """Return a conversation dict by ID, or None if not found."""
    if not conv_id:
        return None
    cid = str(conv_id).strip()
    with _lock:
        store = _load_conversations_store()
        for conv in store["conversations"]:
            if conv["id"] == cid:
                return copy.deepcopy(conv)
        return None


def rename_conversation(conv_id: str, title: str) -> bool:
    """Rename an existing conversation; returns True if updated."""
    clean_title = ("" if title is None else str(title)).strip()
    if not conv_id or not clean_title:
        return False
    cid = str(conv_id).strip()
    with _lock:
        store = _load_conversations_store()
        for conv in store["conversations"]:
            if conv["id"] == cid:
                conv["title"] = clean_title
                conv["updated_at"] = _now_iso()
                _save_conversations_store(store)
                return True
        return False


def delete_conversation(conv_id: str) -> bool:
    """Delete a conversation by ID; clears active_conversation_id if it matched."""
    if not conv_id:
        return False
    cid = str(conv_id).strip()
    with _lock:
        store = _load_conversations_store()
        orig_len = len(store["conversations"])
        store["conversations"] = [c for c in store["conversations"] if c["id"] != cid]
        if len(store["conversations"]) == orig_len:
            return False
        if store.get("active_conversation_id") == cid:
            store["active_conversation_id"] = None
        _save_conversations_store(store)
        return True


def append_message(
    conv_id: str,
    role: str,
    content: str,
    model: str | None = None,
    effort: str | None = None,
    modified_files: list[str] | None = None,
) -> dict:
    """Append a message to a conversation, persist it, and return the message dict."""
    cid = str(conv_id or "").strip()
    if not cid:
        raise KeyError("Conversation ID cannot be empty.")

    with _lock:
        store = _load_conversations_store()
        target = None
        for conv in store["conversations"]:
            if conv["id"] == cid:
                target = conv
                break
        if target is None:
            raise KeyError(f"Conversation '{cid}' not found.")

        now = _now_iso()
        msg = {
            "role": str(role or "user").strip().lower() or "user",
            "content": "" if content is None else str(content),
            "timestamp": now,
            "model": model,
            "effort": effort,
            "modified_files": [str(p) for p in modified_files] if modified_files else [],
        }
        target["messages"].append(msg)
        target["updated_at"] = now
        _save_conversations_store(store)
        return copy.deepcopy(msg)


def get_active_conversation_id() -> str | None:
    """Return the active Developer Mode conversation ID, or None."""
    with _lock:
        store = _load_conversations_store()
        return store.get("active_conversation_id")


def set_active_conversation_id(conv_id: str | None) -> str | None:
    """Set (or clear with None/'') the active Developer Mode conversation ID."""
    with _lock:
        store = _load_conversations_store()
        if conv_id is None or not str(conv_id).strip():
            store["active_conversation_id"] = None
            _save_conversations_store(store)
            return None
        cid = str(conv_id).strip()
        if not any(c["id"] == cid for c in store["conversations"]):
            raise KeyError(f"Conversation '{cid}' not found.")
        store["active_conversation_id"] = cid
        _save_conversations_store(store)
        return cid


def get_or_select_project_conversation(project_dir: str) -> dict | None:
    """Select the newest conversation for ``project_dir``, or clear active ID if none exist.

    Returns a copy of the selected conversation dict, or ``None`` if the project has
    no conversations yet (clearing ``active_conversation_id`` to ``None`` so the next
    message creates a new conversation bound to that project).
    """
    pkey = _project_key(project_dir)
    with _lock:
        store = _load_conversations_store()
        if not pkey:
            if store.get("active_conversation_id") is not None:
                store["active_conversation_id"] = None
                _save_conversations_store(store)
            return None

        matching = [
            c for c in store["conversations"] if _project_key(c.get("project_dir")) == pkey
        ]
        if not matching:
            if store.get("active_conversation_id") is not None:
                store["active_conversation_id"] = None
                _save_conversations_store(store)
            return None

        ordered = list(reversed(matching))
        ordered.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
        newest = ordered[0]
        if store.get("active_conversation_id") != newest["id"]:
            store["active_conversation_id"] = newest["id"]
            _save_conversations_store(store)
        return copy.deepcopy(newest)
