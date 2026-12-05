"""Isolated self-healing / self-fixing harness and debugging memory for Mave.

Maintains its own separate debugging memory (`debug_memory.json` via
`config.DEBUG_MEMORY_FILE`), strictly isolated from Assistant Mode's
`memory.py` (`memory.json`, `conversations.jsonl`, `conversations.fts.db`)
and Developer Mode's `dev_memory.py` (`dev_memory.json`,
`dev_conversations.json`).

Self-heal file tools are strictly scoped to Mave's own repository files,
never reading or modifying secrets, user data, runtime memory files,
virtual environments, caches, or git metadata. Every file modification
creates a `.bak` backup first and passes a mandatory `py_compile` +
`unittest` verification gate before completing or triggering a restart.
"""

from __future__ import annotations

import copy
from datetime import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from google import genai
from google.genai import types

import access_control
import coding_agent
import config

_memory_lock = threading.RLock()
_callback_lock = threading.RLock()
_heal_lock = threading.RLock()

_INITIAL_REPO_DIR = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
MAVE_REPO_DIR = _INITIAL_REPO_DIR

_INITIAL_DEBUG_MEMORY_FILE = getattr(
    config,
    "DEBUG_MEMORY_FILE",
    os.path.join(_INITIAL_REPO_DIR, "debug_memory.json"),
)
DEBUG_MEMORY_FILE = _INITIAL_DEBUG_MEMORY_FILE

DEFAULT_CODING_MODEL = getattr(config, "DEFAULT_CODING_MODEL", "gemini-2.5-pro")
DEFAULT_EFFORT_LEVEL = "medium"
EFFORT_LEVELS = ("low", "medium", "high")
EFFORT_TOOL_ROUNDS = {
    "low": 5,
    "medium": 10,
    "high": 16,
}
EFFORT_THINKING_BUDGETS = {
    "low": 1024,
    "medium": 4096,
    "high": 8192,
}

MAX_HEAL_HISTORY = 100
MAX_LISTED_ENTRIES = 200
MAX_READ_CHARS = 32000
MAX_TEST_OUTPUT_CHARS = 12000
DEFAULT_TEST_TIMEOUT = 120

_EXCLUDED_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "venv",
    ".venv",
    "__pycache__",
    "node_modules",
    ".ssh",
    ".gnupg",
    ".gpg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".password-store",
    ".pki",
    "mave_files",
})

_PROTECTED_EXACT_NAMES = frozenset({
    ".env",
    ".spotify_cache",
    "memory.json",
    "conversations.jsonl",
    "conversations.fts.db",
    "conversations.fts.db-wal",
    "conversations.fts.db-shm",
    "schedule.json",
    "dev_memory.json",
    "dev_conversations.json",
    "debug_memory.json",
    "credentials.json",
    "secrets.json",
    "token.json",
    "service-account.json",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "authorized_keys",
    "known_hosts",
})

_PROTECTED_PREFIXES = (
    ".env.",
    ".spotify_cache",
    "conversations.fts.db",
    "id_rsa.",
    "id_ed25519.",
    "id_ecdsa.",
    "id_dsa.",
)

_PROTECTED_EXTENSIONS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".kdbx",
    ".keystore",
)

_restart_callback = None
_status_callback = None


# ---------------------------------------------------------------------------
# Path / JSON / Callback Helpers
# ---------------------------------------------------------------------------

def _get_repo_root() -> str:
    return os.path.realpath(MAVE_REPO_DIR or _INITIAL_REPO_DIR)


def _get_debug_memory_file() -> str:
    if DEBUG_MEMORY_FILE != _INITIAL_DEBUG_MEMORY_FILE:
        return DEBUG_MEMORY_FILE
    return getattr(config, "DEBUG_MEMORY_FILE", DEBUG_MEMORY_FILE)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _atomic_write_json(path: str, payload: dict) -> None:
    """Write JSON atomically via a temp file in the target directory."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_heal_", suffix=".json", dir=parent)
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


def set_restart_callback(cb) -> None:
    """Register a callback() invoked when self-heal succeeds with auto_restart=True."""
    global _restart_callback
    if cb is not None and not callable(cb):
        raise TypeError("restart_callback must be callable or None.")
    with _callback_lock:
        _restart_callback = cb


def get_restart_callback():
    """Return the currently registered restart callback, if any."""
    with _callback_lock:
        return _restart_callback


def set_status_callback(cb) -> None:
    """Register a thread-safe callback(status_text) for self-heal progress updates."""
    global _status_callback
    if cb is not None and not callable(cb):
        raise TypeError("status_callback must be callable or None.")
    with _callback_lock:
        _status_callback = cb


def get_status_callback():
    """Return the currently registered status callback, if any."""
    with _callback_lock:
        return _status_callback


def _emit_status(text: str) -> None:
    with _callback_lock:
        cb = _status_callback
    if cb is not None:
        try:
            cb(text)
        except Exception as exc:
            print(f"[self_heal] status callback error: {exc}", flush=True)


# ---------------------------------------------------------------------------
# Isolated Debugging Memory API (debug_memory.json)
# ---------------------------------------------------------------------------

def _clean_notes(raw_notes) -> list[str]:
    if not isinstance(raw_notes, list):
        return []
    out: list[str] = []
    seen_lower: set[str] = set()
    for item in raw_notes:
        if item is None or isinstance(item, bool):
            continue
        text = str(item).strip()
        if not text:
            continue
        low = text.lower()
        if low in seen_lower:
            continue
        seen_lower.add(low)
        out.append(text)
    return out


def _clean_history(raw_history) -> list[dict]:
    if not isinstance(raw_history, list):
        return []
    out: list[dict] = []
    for item in raw_history:
        if not isinstance(item, dict):
            continue
        mod_files = item.get("modified_files")
        rb_files = item.get("rolled_back_files")
        tests_passed = item.get("tests_passed")
        out.append({
            "id": str(item.get("id") or "").strip() or uuid.uuid4().hex[:12],
            "timestamp": str(item.get("timestamp") or "").strip(),
            "issue": str(item.get("issue") or "").strip(),
            "status": str(item.get("status") or "").strip() or "unknown",
            "summary": str(item.get("summary") or "").strip(),
            "modified_files": [str(p) for p in mod_files] if isinstance(mod_files, list) else [],
            "rolled_back_files": [str(p) for p in rb_files] if isinstance(rb_files, list) else [],
            "tests_passed": bool(tests_passed) if isinstance(tests_passed, bool) else None,
            "restarted": bool(item.get("restarted", False)),
            "model": item.get("model"),
            "effort": item.get("effort"),
        })
    return out[-MAX_HEAL_HISTORY:]


def _load_debug_store() -> dict:
    raw = _read_json_dict(_get_debug_memory_file())
    return {
        "notes": _clean_notes(raw.get("notes", [])),
        "heal_history": _clean_history(raw.get("heal_history", [])),
    }


def _save_debug_store(store: dict) -> None:
    _atomic_write_json(_get_debug_memory_file(), store)


def load_debug_notes() -> list[str]:
    """Return all saved self-heal debugging notes from debug_memory.json."""
    with _memory_lock:
        store = _load_debug_store()
        return list(store["notes"])


def add_debug_note(note: str) -> bool:
    """Save a debugging note to debug_memory.json. Returns True if newly added."""
    if not isinstance(note, str):
        return False
    clean = note.strip()
    if not clean:
        return False

    with _memory_lock:
        store = _load_debug_store()
        if any(existing.lower() == clean.lower() for existing in store["notes"]):
            return False
        store["notes"].append(clean)
        _save_debug_store(store)
        return True


def forget_debug_note(note_or_index: int | str) -> str:
    """Remove a debugging note by 1-based index or matching text."""
    if isinstance(note_or_index, bool):
        return "Invalid debug note identifier."

    with _memory_lock:
        store = _load_debug_store()
        notes = store["notes"]
        if not notes:
            return "No debugging notes are saved."

        if isinstance(note_or_index, int):
            idx = note_or_index
            if 1 <= idx <= len(notes):
                removed = notes.pop(idx - 1)
                _save_debug_store(store)
                return f"Forgot debug note #{idx}: {removed}"
            return f"Debug note index {idx} is out of range (1-{len(notes)})."

        query = ("" if note_or_index is None else str(note_or_index)).strip()
        if not query:
            return "No debug note text or index given."

        if query.isascii() and query.isdigit():
            idx = int(query)
            if 1 <= idx <= len(notes):
                removed = notes.pop(idx - 1)
                _save_debug_store(store)
                return f"Forgot debug note #{idx}: {removed}"
            return f"Debug note index {idx} is out of range (1-{len(notes)})."

        low_query = query.lower()
        for i, item in enumerate(notes):
            if item.lower() == low_query:
                removed = notes.pop(i)
                _save_debug_store(store)
                return f"Forgot debug note: {removed}"

        kept = [item for item in notes if low_query not in item.lower()]
        removed_count = len(notes) - len(kept)
        if removed_count == 0:
            return f"No matching debug note found for '{query}'."
        store["notes"] = kept
        _save_debug_store(store)
        return f"Forgot {removed_count} matching debug note(s)."


def record_heal_attempt(
    issue: str,
    status: str,
    summary: str = "",
    modified_files: list[str] | None = None,
    rolled_back_files: list[str] | None = None,
    tests_passed: bool | None = None,
    restarted: bool = False,
    model: str | None = None,
    effort: str | None = None,
) -> dict:
    """Record a self-heal attempt in debug_memory.json and return the entry."""
    entry = {
        "id": uuid.uuid4().hex[:12],
        "timestamp": _now_iso(),
        "issue": ("" if issue is None else str(issue)).strip(),
        "status": ("" if status is None else str(status)).strip() or "unknown",
        "summary": ("" if summary is None else str(summary)).strip(),
        "modified_files": [str(p) for p in (modified_files or [])],
        "rolled_back_files": [str(p) for p in (rolled_back_files or [])],
        "tests_passed": bool(tests_passed) if isinstance(tests_passed, bool) else None,
        "restarted": bool(restarted),
        "model": model,
        "effort": effort,
    }
    with _memory_lock:
        store = _load_debug_store()
        store["heal_history"].append(entry)
        if len(store["heal_history"]) > MAX_HEAL_HISTORY:
            store["heal_history"] = store["heal_history"][-MAX_HEAL_HISTORY:]
        _save_debug_store(store)
    return copy.deepcopy(entry)


def list_heal_history(limit: int = 20) -> list[dict]:
    """Return recorded self-heal attempts, newest first."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []
    with _memory_lock:
        store = _load_debug_store()
        items = list(reversed(store["heal_history"]))
        return copy.deepcopy(items[:limit])


def build_debug_memory_block() -> str:
    """Build a prompt context block from debug_memory.json (notes + recent history)."""
    with _memory_lock:
        store = _load_debug_store()
        notes = list(store["notes"])
        recent = list(reversed(store["heal_history"][-5:]))

    sections: list[str] = []
    if notes:
        lines = [f"- {n}" for n in notes]
        sections.append("Saved self-heal debugging notes:\n" + "\n".join(lines))

    if recent:
        hist_lines = []
        for entry in recent:
            issue_preview = (entry.get("issue") or "")[:90]
            status = entry.get("status") or "unknown"
            mods = entry.get("modified_files") or []
            mod_note = f" [files: {', '.join(mods)}]" if mods else ""
            hist_lines.append(f"- [{status}] {issue_preview}{mod_note}")
        sections.append("Recent self-heal attempts:\n" + "\n".join(hist_lines))

    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Strictly Scoped Self-Heal File & Test Tools
# ---------------------------------------------------------------------------

def _is_within_dir(parent_dir: str, candidate: str) -> bool:
    try:
        common = os.path.commonpath([parent_dir, candidate])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(parent_dir)


def _normalize_repo_input(path: str | None) -> str:
    raw = path.strip() if isinstance(path, str) else ("" if path is None else str(path).strip())
    if "\x00" in raw:
        raise ValueError("Invalid path: null bytes are not allowed.")
    if os.sep == "/":
        raw = raw.replace("\\", "/")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise ValueError(f"'{path}' is a network/UNC path, which is not allowed.")
    drive, tail = os.path.splitdrive(raw)
    if ":" in tail:
        raise ValueError(f"'{path}' contains an unsupported ':' character.")
    if drive and not tail.startswith(("/", "\\")):
        raise ValueError(f"'{path}' is a drive-relative path, which is not allowed.")
    return raw


def _protected_runtime_paths() -> set[str]:
    protected: set[str] = {os.path.normcase(os.path.realpath(_get_debug_memory_file()))}
    for attr in (
        "MEMORY_FILE",
        "CONVERSATION_LOG_FILE",
        "SCHEDULE_FILE",
        "SPOTIFY_CACHE_PATH",
        "DEV_MEMORY_FILE",
        "DEV_CONVERSATIONS_FILE",
        "DEBUG_MEMORY_FILE",
    ):
        cfg_path = getattr(config, attr, None)
        if isinstance(cfg_path, str) and cfg_path:
            protected.add(os.path.normcase(os.path.realpath(cfg_path)))
            protected.add(os.path.normcase(os.path.abspath(cfg_path)))
    return protected


def _relative_parts(repo_root: str, candidate: str) -> list[str]:
    try:
        rel = os.path.relpath(candidate, repo_root)
    except ValueError:
        return []
    return [
        part
        for part in rel.replace("\\", "/").split("/")
        if part and part not in (".", "..")
    ]


def _is_protected_heal_path(real_target: str, raw_joined: str | None = None) -> bool:
    repo_root = _get_repo_root()
    protected_paths = _protected_runtime_paths()

    for candidate in (real_target, raw_joined):
        if not candidate:
            continue
        abs_cand = os.path.abspath(candidate)
        real_cand = os.path.realpath(candidate)
        if os.path.normcase(abs_cand) in protected_paths or os.path.normcase(real_cand) in protected_paths:
            return True

        parts = _relative_parts(repo_root, abs_cand)
        for idx, part in enumerate(parts):
            clean = part.lower().rstrip(". ")
            if not clean:
                continue
            if clean in _EXCLUDED_DIRS:
                return True
            if idx == len(parts) - 1:
                if clean in _PROTECTED_EXACT_NAMES:
                    return True
                if clean.startswith(_PROTECTED_PREFIXES):
                    return True
                if clean.endswith(_PROTECTED_EXTENSIONS):
                    return True
    return False


def _resolve_repo_path(path: str | None) -> tuple[str, str]:
    """Resolve `path` strictly within `MAVE_REPO_DIR` and reject protected files."""
    repo_root = _get_repo_root()
    norm_path = _normalize_repo_input(path)
    if norm_path in ("", "."):
        raw_joined = repo_root
    elif os.path.isabs(norm_path):
        raw_joined = os.path.abspath(norm_path)
    else:
        raw_joined = os.path.abspath(os.path.join(repo_root, norm_path))

    real_target = os.path.realpath(raw_joined)
    if not _is_within_dir(repo_root, raw_joined) or not _is_within_dir(repo_root, real_target):
        raise ValueError(f"Access denied: '{path}' is outside Mave's repository.")

    if _is_protected_heal_path(real_target, raw_joined):
        raise ValueError(f"Access denied: '{path}' is protected and cannot be accessed by self-heal.")

    return real_target, raw_joined


def _create_backup(target: str) -> str:
    """Create a `.bak` backup of `target` before overwriting."""
    base_backup = f"{target}.bak"
    if not os.path.lexists(base_backup):
        backup_path = base_backup
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = f"{target}.bak.{stamp}"
        counter = 1
        while os.path.lexists(backup_path):
            backup_path = f"{target}.bak.{stamp}.{counter}"
            counter += 1
    shutil.copy2(target, backup_path)
    return backup_path


def rollback_backups(backups: dict[str, str | None]) -> list[str]:
    """Restore modified files from `.bak` backups and remove newly created files."""
    repo_root = _get_repo_root()
    restored: list[str] = []
    for orig_path, backup_path in backups.items():
        try:
            rel = os.path.relpath(orig_path, repo_root).replace("\\", "/")
        except ValueError:
            rel = orig_path

        try:
            if backup_path is None:
                if os.path.lexists(orig_path) and os.path.isfile(orig_path):
                    os.remove(orig_path)
                    restored.append(rel)
            elif os.path.isfile(backup_path):
                parent = os.path.dirname(orig_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                shutil.copy2(backup_path, orig_path)
                restored.append(rel)
        except OSError as exc:
            print(f"[self_heal] Failed to roll back {orig_path}: {exc}", flush=True)
    return restored


def heal_list_files(directory: str = "") -> str:
    """List Mave repository files and folders inside `directory` (excluding protected paths)."""
    try:
        target, _ = _resolve_repo_path(directory)
    except ValueError as exc:
        return str(exc)

    if not os.path.isdir(target):
        return f"'{directory or '.'}' isn't a folder in Mave's repository."

    repo_root = _get_repo_root()
    try:
        entries = sorted(os.listdir(target))
    except OSError as exc:
        return f"Couldn't list '{directory or '.'}': {exc}"

    visible: list[str] = []
    for name in entries:
        full = os.path.join(target, name)
        real_entry = os.path.realpath(full)
        if not _is_within_dir(repo_root, real_entry):
            continue
        if _is_protected_heal_path(real_entry, full):
            continue
        visible.append(f"{name}/" if os.path.isdir(full) else name)

    if not visible:
        return "That folder is empty."

    lines = visible[:MAX_LISTED_ENTRIES]
    if len(visible) > MAX_LISTED_ENTRIES:
        lines.append(f"...and {len(visible) - MAX_LISTED_ENTRIES} more")
    return "\n".join(lines)


def heal_read_file(
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    """Read a Mave repository source/test/doc file (never secrets or runtime stores)."""
    if not (path or "").strip():
        return "No file path given."
    try:
        target, _ = _resolve_repo_path(path)
    except ValueError as exc:
        return str(exc)

    if not os.path.isfile(target):
        return f"'{path}' isn't a file in Mave's repository."

    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            if start_line is not None or end_line is not None:
                lines = f.read().splitlines()
                total = len(lines)
                s = 1 if start_line is None else max(1, int(start_line))
                e = total if end_line is None else min(total, int(end_line))
                if s > e or s > total:
                    return f"(no lines in requested range {s}-{e}; file has {total} lines)"
                selected = [f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1)]
                content = "\n".join(selected)
            else:
                content = f.read(MAX_READ_CHARS + 1)
    except (OSError, ValueError) as exc:
        return f"Couldn't read '{path}': {exc}"

    if len(content) > MAX_READ_CHARS:
        content = content[:MAX_READ_CHARS] + "\n...[truncated]"
    return content or "(that file is empty)"


def heal_write_file(
    path: str,
    content: str,
    overwrite: bool = True,
    _backup_tracker: dict[str, str | None] | None = None,
) -> str:
    """Write or update a Mave repository file, creating a `.bak` backup first."""
    clean_path = (path or "").strip()
    if not clean_path:
        return "No file path given."
    try:
        target, _ = _resolve_repo_path(clean_path)
    except ValueError as exc:
        return str(exc)

    if os.path.isdir(target):
        return f"'{clean_path}' is a folder, not a file."

    text_content = "" if content is None else str(content)
    exists = os.path.lexists(target)
    if exists and not overwrite:
        return (
            f"'{clean_path}' already exists. Refusing to overwrite without overwrite=True."
        )

    backup_note = ""
    backup_path: str | None = None
    if exists:
        try:
            backup_path = _create_backup(target)
            backup_note = f" (backup saved to {os.path.basename(backup_path)})"
        except OSError as exc:
            return f"Couldn't create .bak backup before writing '{clean_path}': {exc}"

    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(text_content)
    except OSError as exc:
        return f"Couldn't write '{clean_path}': {exc}"

    if _backup_tracker is not None and target not in _backup_tracker:
        _backup_tracker[target] = backup_path

    return f"Saved to {target}{backup_note}"


def _collect_repo_python_files(repo_root: str) -> list[str]:
    py_files: list[str] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(
            d for d in dirs
            if d.lower() not in _EXCLUDED_DIRS and not d.startswith(".")
        )
        for fname in sorted(files):
            if not fname.endswith(".py"):
                continue
            full = os.path.join(root, fname)
            real_full = os.path.realpath(full)
            if not _is_within_dir(repo_root, real_full):
                continue
            if _is_protected_heal_path(real_full, full):
                continue
            py_files.append(os.path.relpath(full, repo_root))
    return py_files


def _truncate_tail(text: str, max_chars: int = MAX_TEST_OUTPUT_CHARS) -> str:
    clean = (text or "").strip()
    if len(clean) <= max_chars:
        return clean
    return "...[earlier output truncated]\n" + clean[-max_chars:]


def heal_run_tests(timeout: int = DEFAULT_TEST_TIMEOUT) -> tuple[bool, str]:
    """Run py_compile on repo .py files and unittest discover on tests/ without shell=True.

    Returns ``(passed: bool, output: str)``.
    """
    repo_root = _get_repo_root()
    py_files = _collect_repo_python_files(repo_root)
    if not py_files:
        return False, f"No Python source files found in '{repo_root}'."

    env = os.environ.copy()
    env["MAVE_SELF_HEAL_TESTING"] = "1"

    compile_cmd = [sys.executable, "-m", "py_compile", *py_files]
    try:
        compile_proc = subprocess.run(
            compile_cmd,
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"py_compile timed out after {timeout}s."
    except OSError as exc:
        return False, f"Failed to run py_compile: {exc}"

    compile_out = "\n".join(
        part for part in (compile_proc.stdout.strip(), compile_proc.stderr.strip()) if part
    )
    if compile_proc.returncode != 0:
        return False, _truncate_tail(
            f"py_compile failed (exit {compile_proc.returncode}):\n{compile_out}"
        )

    tests_dir = os.path.join(repo_root, "tests")
    if not os.path.isdir(tests_dir):
        return False, "py_compile succeeded, but no 'tests' directory was found for unittest."

    test_cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    try:
        test_proc = subprocess.run(
            test_cmd,
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"unittest timed out after {timeout}s."
    except OSError as exc:
        return False, f"Failed to run unittest: {exc}"

    test_out = "\n".join(
        part for part in (test_proc.stdout.strip(), test_proc.stderr.strip()) if part
    )
    header = f"py_compile: OK ({len(py_files)} files)\nunittest (exit {test_proc.returncode}):"
    combined = f"{header}\n{test_out}".strip()
    return (test_proc.returncode == 0), _truncate_tail(combined)


def save_debug_note(note: str) -> str:
    """Tool wrapper to save a debugging note to debug_memory.json."""
    if add_debug_note(note):
        return "Saved debugging note to debug_memory.json."
    return "Debugging note skipped (empty or already saved)."


def list_debug_notes() -> str:
    """Tool wrapper to list saved debugging notes from debug_memory.json."""
    notes = load_debug_notes()
    if not notes:
        return "No debugging notes saved yet."
    return "\n".join(f"{idx}. {note}" for idx, note in enumerate(notes, 1))


# ---------------------------------------------------------------------------
# Gemini Self-Heal Tool Declarations & Execution Loop
# ---------------------------------------------------------------------------

SELF_HEAL_TOOLS = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="heal_list_files",
            description=(
                "List files and folders inside Mave's own repository directory. "
                "Protected runtime files (.env, memory files, venv/, __pycache__/, .git/) are hidden."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "directory": types.Schema(
                        type=types.Type.STRING,
                        description="Relative subdirectory inside Mave's repository (leave empty for repo root).",
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="heal_read_file",
            description=(
                "Read a source, test, or documentation file inside Mave's repository. "
                "Optionally pass 1-based start_line and end_line to read a slice of a large file."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description="Relative path inside Mave's repository, e.g. 'voice_assistant.py'.",
                    ),
                    "start_line": types.Schema(
                        type=types.Type.INTEGER,
                        description="Optional 1-based start line number.",
                    ),
                    "end_line": types.Schema(
                        type=types.Type.INTEGER,
                        description="Optional 1-based end line number.",
                    ),
                },
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="heal_write_file",
            description=(
                "Write or update a source/test file inside Mave's repository. "
                "Automatically creates a .bak backup before overwriting any existing file."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description="Relative path inside Mave's repository.",
                    ),
                    "content": types.Schema(
                        type=types.Type.STRING,
                        description="Complete updated file text.",
                    ),
                    "overwrite": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="Whether to overwrite an existing file (defaults to true; creates .bak first).",
                    ),
                },
                required=["path", "content"],
            ),
        ),
        types.FunctionDeclaration(
            name="heal_run_tests",
            description=(
                "Run py_compile on all Mave Python files and unittest discover on tests/ "
                "to verify fixes before finishing."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="save_debug_note",
            description=(
                "Save a reusable debugging note or architectural pitfall to Mave's isolated "
                "debug_memory.json so future self-heal runs benefit from it."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "note": types.Schema(
                        type=types.Type.STRING,
                        description="Short standalone debugging note to remember.",
                    )
                },
                required=["note"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_debug_notes",
            description="List saved debugging notes from Mave's isolated debug_memory.json.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="forget_debug_note",
            description="Remove an outdated debugging note by 1-based index or matching text.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "note_or_index": types.Schema(
                        type=types.Type.STRING,
                        description="1-based index from list_debug_notes or matching text to remove.",
                    )
                },
                required=["note_or_index"],
            ),
        ),
    ]
)


def _normalize_effort(level: str | None) -> str:
    norm_fn = getattr(coding_agent, "normalize_effort_level", None)
    if callable(norm_fn):
        return norm_fn(level)
    if level is None or isinstance(level, bool):
        return DEFAULT_EFFORT_LEVEL
    cleaned = str(level).strip().lower()
    return cleaned if cleaned in EFFORT_LEVELS else DEFAULT_EFFORT_LEVEL


def _get_tool_round_budget(effort: str) -> int:
    fn = getattr(coding_agent, "get_tool_round_budget", None) or getattr(
        coding_agent, "_get_tool_round_budget", None
    )
    if callable(fn):
        return int(fn(effort))
    return EFFORT_TOOL_ROUNDS.get(_normalize_effort(effort), 10)


def _build_thinking_config(model_name: str, effort: str):
    fn = getattr(coding_agent, "build_thinking_config", None) or getattr(
        coding_agent, "_build_thinking_config", None
    )
    if callable(fn):
        return fn(model_name, effort)
    lower = (model_name or "").strip().lower()
    norm_effort = _normalize_effort(effort)
    if "gemini-3" in lower:
        level_map = {
            "low": types.ThinkingLevel.LOW,
            "medium": types.ThinkingLevel.MEDIUM,
            "high": types.ThinkingLevel.HIGH,
        }
        return types.ThinkingConfig(thinking_level=level_map[norm_effort])
    if "gemini-2.5" in lower:
        return types.ThinkingConfig(thinking_budget=EFFORT_THINKING_BUDGETS[norm_effort])
    return None


def _generate_with_thinking_fallback(
    client,
    model_name: str,
    contents,
    system_instruction: str,
    tools=None,
    thinking_config=None,
):
    fallback_fn = getattr(coding_agent, "_generate_content_with_thinking_fallback", None)
    if callable(fallback_fn):
        return fallback_fn(
            client=client,
            model_name=model_name,
            contents=contents,
            system_instruction=system_instruction,
            tools=tools,
            thinking_config=thinking_config,
        )

    kwargs: dict = {"system_instruction": system_instruction}
    if tools is not None:
        kwargs["tools"] = tools
    if thinking_config is not None:
        kwargs["thinking_config"] = thinking_config
    try:
        resp = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(**kwargs),
        )
        return resp, thinking_config
    except Exception:
        if thinking_config is None:
            raise
        kwargs.pop("thinking_config", None)
        resp = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(**kwargs),
        )
        return resp, None


def _create_client(api_key: str):
    return genai.Client(api_key=api_key)


def _extract_model_content(response, function_calls=None) -> types.Content | None:
    candidates = getattr(response, "candidates", None) or []
    if candidates and getattr(candidates[0], "content", None) is not None:
        return candidates[0].content
    if function_calls:
        return types.Content(
            role="model",
            parts=[types.Part(function_call=fc) for fc in function_calls],
        )
    text = (getattr(response, "text", None) or "").strip()
    if text:
        return types.Content(role="model", parts=[types.Part.from_text(text=text)])
    return None


def _format_api_error(model_name: str, exc: Exception) -> str:
    formatter = getattr(coding_agent, "_format_api_error", None)
    if callable(formatter):
        return formatter(model_name, exc)
    msg = str(exc).strip() or exc.__class__.__name__
    return f"Self-heal model '{model_name}' request failed: {msg}"


def _build_self_heal_prompt(repo_root: str, effort: str, debug_memory_block: str) -> str:
    prompt = (
        "You are Mave's Self-Healing Engineer. Your job is to diagnose and fix bugs in "
        "Mave's own codebase safely and verify every change.\n\n"
        f"Mave repository root: {repo_root}\n"
        f"Reasoning effort: {effort}\n\n"
        "Strict Rules:\n"
        "- Use ONLY the provided self-heal tools (heal_list_files, heal_read_file, "
        "heal_write_file, heal_run_tests, save_debug_note, list_debug_notes, forget_debug_note).\n"
        "- Never attempt to read or modify .env, .spotify_cache, memory.json, "
        "conversations.jsonl, conversations.fts.db, schedule.json, dev_memory.json, "
        "dev_conversations.json, debug_memory.json, venv/, __pycache__/, or .git/.\n"
        "- Always inspect the relevant files and tests before editing.\n"
        "- Make minimal, accurate fixes (and update/add tests if appropriate). "
        "heal_write_file automatically creates a .bak backup before overwriting.\n"
        "- Always run heal_run_tests after making edits and make sure both py_compile and "
        "unittest pass completely before concluding.\n"
        "- If you learn a lasting debugging insight about Mave's architecture, save it "
        "concisely via save_debug_note.\n"
    )
    mem = (debug_memory_block or "").strip()
    if mem:
        prompt += f"\n{mem}\n"
    return prompt


def _execute_heal_tool(
    name: str,
    args: dict,
    backups: dict[str, str | None],
    modified_files: list[str],
    state: dict,
) -> str:
    repo_root = _get_repo_root()
    try:
        if name == "heal_list_files":
            return heal_list_files(args.get("directory") or "")

        if name == "heal_read_file":
            return heal_read_file(
                args.get("path") or "",
                start_line=args.get("start_line"),
                end_line=args.get("end_line"),
            )

        if name == "heal_write_file":
            rel_or_abs = args.get("path") or ""
            content = args.get("content")
            if content is None:
                content = ""
            overwrite = bool(args.get("overwrite", True))
            res = heal_write_file(
                rel_or_abs,
                content,
                overwrite=overwrite,
                _backup_tracker=backups,
            )
            if isinstance(res, str) and res.startswith("Saved to "):
                try:
                    target, _ = _resolve_repo_path(rel_or_abs)
                    rel = os.path.relpath(target, repo_root).replace("\\", "/")
                except ValueError:
                    rel = rel_or_abs
                if rel not in modified_files:
                    modified_files.append(rel)
                # Invalidate any earlier test result once code has been edited.
                state["last_tests_passed"] = None
                state["last_test_output"] = ""
            return res

        if name == "heal_run_tests":
            passed, output = heal_run_tests()
            state["last_tests_passed"] = passed
            state["last_test_output"] = output
            prefix = "TESTS PASSED" if passed else "TESTS FAILED"
            return f"{prefix}\n{output}"

        if name == "save_debug_note":
            return save_debug_note(args.get("note", ""))

        if name == "list_debug_notes":
            return list_debug_notes()

        if name == "forget_debug_note":
            return forget_debug_note(args.get("note_or_index", ""))

        return f"Unknown self-heal tool '{name}'."
    except Exception as exc:
        return f"Self-heal tool '{name}' failed: {exc}"


def _run_tool_loop(
    client,
    model_name: str,
    system_prompt: str,
    contents: list[types.Content],
    max_rounds: int,
    thinking_config,
    backups: dict[str, str | None],
    modified_files: list[str],
    state: dict,
) -> tuple[str, str | None, object]:
    active_thinking = thinking_config
    final_text = ""
    error_msg: str | None = None

    for _round in range(max_rounds):
        try:
            response, active_thinking = _generate_with_thinking_fallback(
                client=client,
                model_name=model_name,
                contents=contents,
                system_instruction=system_prompt,
                tools=[SELF_HEAL_TOOLS],
                thinking_config=active_thinking,
            )
        except Exception as exc:
            error_msg = _format_api_error(model_name, exc)
            break

        function_calls = getattr(response, "function_calls", None) or []
        model_content = _extract_model_content(response, function_calls=function_calls)
        if model_content is not None:
            contents.append(model_content)

        if not function_calls:
            final_text = (getattr(response, "text", None) or "").strip()
            break

        response_parts = []
        for fc in function_calls:
            fc_name = getattr(fc, "name", "") or ""
            raw_args = getattr(fc, "args", None)
            fc_args = dict(raw_args) if raw_args else {}
            _emit_status(f"Self-healing: {fc_name}...")
            result_str = _execute_heal_tool(
                fc_name,
                fc_args,
                backups=backups,
                modified_files=modified_files,
                state=state,
            )
            response_parts.append(
                types.Part.from_function_response(
                    name=fc_name,
                    response={"result": result_str},
                )
            )
        contents.append(types.Content(role="user", parts=response_parts))
    else:
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text=(
                            "You have reached the self-heal tool limit. Summarize what you "
                            "changed, any remaining issues, and next steps."
                        )
                    )
                ],
            )
        )
        try:
            wrap_resp, active_thinking = _generate_with_thinking_fallback(
                client=client,
                model_name=model_name,
                contents=contents,
                system_instruction=system_prompt,
                tools=None,
                thinking_config=active_thinking,
            )
            wrap_content = _extract_model_content(wrap_resp)
            if wrap_content is not None:
                contents.append(wrap_content)
            final_text = (getattr(wrap_resp, "text", None) or "").strip()
        except Exception as exc:
            if not modified_files:
                error_msg = _format_api_error(model_name, exc)
            else:
                final_text = "Reached the maximum self-heal steps before summarizing."

    return final_text, error_msg, active_thinking


def restart_process(main_script_path: str | None = None) -> int:
    """Spawn a detached relaunch of `[sys.executable, main_path]` on Windows and Linux."""
    repo_root = _get_repo_root()
    if main_script_path and str(main_script_path).strip():
        main_path = os.path.abspath(os.path.expanduser(str(main_script_path).strip()))
    else:
        main_path = os.path.join(repo_root, "main.py")

    if not os.path.isfile(main_path):
        raise FileNotFoundError(f"Main script not found for restart: {main_path}")

    cwd = os.path.dirname(main_path) or repo_root
    cmd = [sys.executable, main_path]
    popen_kwargs: dict = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32" or os.name == "nt":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached | new_group
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    return proc.pid


def run_self_heal(
    issue: str,
    auto_restart: bool = True,
    model_name: str | None = None,
    effort_level: str | None = None,
) -> str:
    """Diagnose and fix an issue in Mave's codebase with verification & rollback."""
    issue_text = ("" if issue is None else str(issue)).strip()
    if not issue_text:
        return "Please describe the bug or issue for self-healing."

    mode = access_control.get_access_mode()
    if mode == "restricted":
        msg = (
            "Self-healing is blocked because Access Control is set to Restricted. "
            "Switch Access Control to 'With Permission' or 'Full Control' in Options to allow self-healing."
        )
        record_heal_attempt(
            issue=issue_text,
            status="blocked",
            summary=msg,
            tests_passed=None,
            restarted=False,
        )
        return msg

    allowed, reason = access_control.authorize(
        "self_heal",
        f"Self-heal Mave: {issue_text[:80]}",
        f"Issue: {issue_text}\nAuto-restart after verified fix: {bool(auto_restart)}",
    )
    if not allowed:
        record_heal_attempt(
            issue=issue_text,
            status="blocked",
            summary=reason,
            tests_passed=None,
            restarted=False,
        )
        return reason

    resolved_model = (
        (model_name or "").strip()
        or (getattr(config, "GEMINI_CODING_MODEL", DEFAULT_CODING_MODEL) or DEFAULT_CODING_MODEL).strip()
    )
    raw_effort = effort_level if effort_level is not None else getattr(config, "CODING_EFFORT_LEVEL", DEFAULT_EFFORT_LEVEL)
    resolved_effort = _normalize_effort(raw_effort)

    api_key = (getattr(config, "GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        err = (
            "Gemini API key is not configured yet. "
            "Please open Options -> API Keys and set GEMINI_API_KEY first."
        )
        record_heal_attempt(
            issue=issue_text,
            status="failed",
            summary=err,
            tests_passed=None,
            restarted=False,
            model=resolved_model,
            effort=resolved_effort,
        )
        return err

    with _heal_lock:
        _emit_status(f"Self-healing: inspecting issue ({resolved_effort.title()})...")
        repo_root = _get_repo_root()
        debug_block = build_debug_memory_block()
        system_prompt = _build_self_heal_prompt(repo_root, resolved_effort, debug_block)

        try:
            client = _create_client(api_key)
        except Exception as exc:
            err = _format_api_error(resolved_model, exc)
            record_heal_attempt(
                issue=issue_text,
                status="failed",
                summary=err,
                tests_passed=None,
                restarted=False,
                model=resolved_model,
                effort=resolved_effort,
            )
            _emit_status("")
            return err

        max_rounds = _get_tool_round_budget(resolved_effort)
        thinking_cfg = _build_thinking_config(resolved_model, resolved_effort)
        backups: dict[str, str | None] = {}
        modified_files: list[str] = []
        state: dict = {"last_tests_passed": None, "last_test_output": ""}
        contents: list[types.Content] = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"Please diagnose and fix this issue in Mave:\n{issue_text}")],
            )
        ]

        final_text, error_msg, thinking_cfg = _run_tool_loop(
            client=client,
            model_name=resolved_model,
            system_prompt=system_prompt,
            contents=contents,
            max_rounds=max_rounds,
            thinking_config=thinking_cfg,
            backups=backups,
            modified_files=modified_files,
            state=state,
        )

        # If an API error occurred mid-loop after modifying files, roll back immediately.
        if error_msg:
            if modified_files:
                rolled_back = rollback_backups(backups)
                summary = (
                    f"{error_msg}\nRolled back modified files from .bak backups: "
                    f"{', '.join(rolled_back or modified_files)}. Mave was not restarted."
                )
                record_heal_attempt(
                    issue=issue_text,
                    status="rolled_back",
                    summary=summary,
                    modified_files=modified_files,
                    rolled_back_files=rolled_back or modified_files,
                    tests_passed=False,
                    restarted=False,
                    model=resolved_model,
                    effort=resolved_effort,
                )
                _emit_status("")
                return summary

            record_heal_attempt(
                issue=issue_text,
                status="failed",
                summary=error_msg,
                tests_passed=None,
                restarted=False,
                model=resolved_model,
                effort=resolved_effort,
            )
            _emit_status("")
            return error_msg

        # No files modified -> pure diagnosis, no restart needed.
        if not modified_files:
            summary = final_text or "Self-heal completed diagnosis with no file modifications."
            record_heal_attempt(
                issue=issue_text,
                status="no_changes",
                summary=summary,
                modified_files=[],
                rolled_back_files=[],
                tests_passed=state["last_tests_passed"],
                restarted=False,
                model=resolved_model,
                effort=resolved_effort,
            )
            _emit_status("")
            return summary

        # Verification & Rollback gate after edits.
        if state["last_tests_passed"] is not True:
            _emit_status("Self-healing: running verification tests...")
            passed, test_out = heal_run_tests()
            state["last_tests_passed"] = passed
            state["last_test_output"] = test_out

        # If verification failed, give the model one repair pass before rolling back.
        if state["last_tests_passed"] is not True:
            _emit_status("Self-healing: tests failed, attempting repair...")
            repair_prompt = (
                "Verification failed after your edits. Please fix the issues below and "
                "re-run heal_run_tests:\n\n"
                f"{state['last_test_output']}"
            )
            contents.append(
                types.Content(role="user", parts=[types.Part.from_text(text=repair_prompt)])
            )
            repair_text, repair_err, _ = _run_tool_loop(
                client=client,
                model_name=resolved_model,
                system_prompt=system_prompt,
                contents=contents,
                max_rounds=max(2, min(4, max_rounds)),
                thinking_config=thinking_cfg,
                backups=backups,
                modified_files=modified_files,
                state=state,
            )
            if repair_text:
                final_text = repair_text
            if repair_err:
                state["last_tests_passed"] = False
            elif state["last_tests_passed"] is not True:
                _emit_status("Self-healing: re-running verification tests...")
                passed, test_out = heal_run_tests()
                state["last_tests_passed"] = passed
                state["last_test_output"] = test_out

        # Gate decision: never leave broken edits or restart on failure.
        if state["last_tests_passed"] is not True:
            _emit_status("Self-healing: verification failed, rolling back...")
            rolled_back = rollback_backups(backups)
            fail_msg = (
                "Self-heal verification failed (py_compile/unittest did not pass). "
                f"Rolled back modified files: {', '.join(rolled_back or modified_files)}. "
                "Mave was NOT restarted.\n\n"
                f"Test output:\n{state['last_test_output']}"
            )
            record_heal_attempt(
                issue=issue_text,
                status="rolled_back",
                summary=fail_msg,
                modified_files=modified_files,
                rolled_back_files=rolled_back or modified_files,
                tests_passed=False,
                restarted=False,
                model=resolved_model,
                effort=resolved_effort,
            )
            _emit_status("")
            return fail_msg

        # Edits succeeded AND tests passed!
        restarted = False
        restart_note = ""
        if auto_restart:
            restart_cb = get_restart_callback()
            if restart_cb is not None:
                _emit_status("Self-healing: verified! Scheduling restart...")
                try:
                    restart_cb()
                    restarted = True
                    restart_note = " Restarting Mave to apply changes."
                except Exception as exc:
                    restart_note = f" (Verified fix saved, but restart callback failed: {exc})"
            else:
                restart_note = " (Auto-restart skipped: no restart callback registered.)"

        summary_head = final_text or "Self-heal fix applied and verified."
        full_summary = (
            f"{summary_head}\n"
            f"Modified files: {', '.join(modified_files)}\n"
            f"Verification: py_compile and unittest passed.{restart_note}"
        )
        record_heal_attempt(
            issue=issue_text,
            status="succeeded",
            summary=full_summary,
            modified_files=modified_files,
            rolled_back_files=[],
            tests_passed=True,
            restarted=restarted,
            model=resolved_model,
            effort=resolved_effort,
        )
        if not restarted:
            _emit_status("")
        return full_summary
