import os
import posixpath
import shutil
from datetime import datetime

import access_control
import config

_INITIAL_READ_ROOT = getattr(config, "FILES_READ_ROOT", os.path.expanduser("~"))
_INITIAL_WRITE_ROOT = getattr(config, "FILES_WRITE_ROOT", _INITIAL_READ_ROOT)

FILES_READ_ROOT = _INITIAL_READ_ROOT
FILES_WRITE_ROOT = _INITIAL_WRITE_ROOT

MAX_READ_CHARS = 8000
MAX_LISTED_ENTRIES = 100

# Mave's own directory and configured data/cache files must never be read,
# modified, or overwritten via the file tools (except the dedicated mave_files sandbox).
_MAVE_DIR = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
SAFE_SANDBOX_DIR = os.path.realpath(os.path.join(_MAVE_DIR, "mave_files"))
_MAVE_PROTECTED_FILES = {
    os.path.realpath(path)
    for attr in (
        "MEMORY_FILE",
        "CONVERSATION_LOG_FILE",
        "SCHEDULE_FILE",
        "SPOTIFY_CACHE_PATH",
        "DEV_MEMORY_FILE",
        "DEV_CONVERSATIONS_FILE",
        "DEBUG_MEMORY_FILE",
    )
    for path in (getattr(config, attr, None),)
    if isinstance(path, str) and path
}

_TREE_SKIP_DIRS = frozenset({
    ".git",
    "venv",
    ".venv",
    "__pycache__",
    "node_modules",
})

_SENSITIVE_DIRS = {
    ".ssh",
    ".gnupg",
    ".gpg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".git",
    ".hg",
    ".svn",
    ".password-store",
    ".pki",
}

_SENSITIVE_EXACT_NAMES = {
    ".env",
    ".spotify_cache",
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
    "credentials.json",
    "secrets.json",
    "token.json",
    "service-account.json",
}

_SENSITIVE_PREFIXES = (
    ".env.",
    ".spotify_cache",
    "id_rsa.",
    "id_ed25519.",
    "id_ecdsa.",
    "id_dsa.",
)

_SENSITIVE_EXTENSIONS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".kdbx",
    ".keystore",
)


_POSIX_PSEUDO_OR_SECRET_PREFIXES = (
    "/proc",
    "/sys",
    "/dev",
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/sudoers",
    "/etc/sudoers.d",
)

_POSIX_PROTECTED_WRITE_PREFIXES = (
    "/proc",
    "/sys",
    "/dev",
    "/boot",
    "/sbin",
    "/bin",
    "/usr",
    "/lib",
    "/lib64",
    "/lib32",
    "/etc",
    "/run",
)


def _normalize_relative_path(path):
    raw = path.strip() if isinstance(path, str) else (path or "")
    if "\x00" in raw:
        raise ValueError("Invalid path: null bytes are not allowed.")
    # Allow LLM-generated Windows separators to resolve cleanly on Linux/POSIX.
    if os.sep == "/":
        raw = raw.replace("\\", "/")
    # Block Windows UNC / device namespace paths (\\server\share, //server/share, \\.\, \\?\).
    if os.name == "nt" and (raw.startswith("\\\\") or raw.startswith("//")):
        raise ValueError(f"'{path}' is a network/UNC or device path, which is not allowed.")
    # Reject NTFS Alternate Data Streams or extra ':' outside a Windows drive prefix,
    # as well as drive-relative paths such as 'C:foo.txt'.
    drive, tail = os.path.splitdrive(raw)
    if ":" in tail:
        raise ValueError(f"'{path}' contains an unsupported ':' character.")
    if drive:
        if not tail:
            # Bare drive letter like 'C:' -> normalize to 'C:\'
            raw = f"{drive}{os.sep}"
        elif not tail.startswith(("/", "\\")):
            raise ValueError(
                f"'{path}' is a drive-relative path; please use a full path like '{drive}{os.sep}{tail}'."
            )
    return raw


def _expand_user_prefix(path):
    if path == "~" or path.startswith(("~/", "~\\")):
        return os.path.expanduser(path)
    return path


def _is_within_dir(parent_dir, candidate):
    try:
        common = os.path.commonpath([parent_dir, candidate])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(parent_dir)


def _is_within_posix_prefix(candidate, prefixes):
    """Check whether `candidate` falls under any POSIX absolute prefix."""
    if os.name == "nt":
        return False
    norm_posix = str(candidate).replace("\\", "/")
    _, tail = os.path.splitdrive(norm_posix)
    if not tail.startswith("/"):
        return False
    clean = posixpath.normpath(tail)
    for prefix in prefixes:
        if clean == prefix or clean.startswith(prefix + "/"):
            return True
    return False


def _windows_protected_write_dirs():
    """Return critical Windows system directories protected from writes."""
    sys_drive = os.environ.get("SystemDrive") or "C:"
    if not sys_drive.endswith(("/", "\\")):
        sys_drive = f"{sys_drive}\\"
    candidates = {
        os.environ.get("SystemRoot"),
        os.environ.get("WINDIR"),
        os.path.join(sys_drive, "Windows"),
        r"C:\Windows",
        os.environ.get("ProgramFiles"),
        r"C:\Program Files",
        os.environ.get("ProgramFiles(x86)"),
        r"C:\Program Files (x86)",
    }
    return [os.path.abspath(p) for p in candidates if p]


def _is_protected_write_path(target, raw_joined=None):
    """Return True if `target` or `raw_joined` is inside a critical OS directory
    that must be protected from accidental writes or folder creation."""
    for candidate in (target, raw_joined):
        if not candidate:
            continue
        real_candidate = os.path.realpath(candidate)
        for check_path in (real_candidate, os.path.abspath(candidate)):
            if os.name == "nt":
                for sys_dir in _windows_protected_write_dirs():
                    if _is_within_dir(sys_dir, check_path):
                        return True
                # Protect per-drive Windows metadata folders ($Recycle.Bin, System Volume Information)
                drive, _ = os.path.splitdrive(check_path)
                if drive:
                    for meta_dir in ("$Recycle.Bin", "System Volume Information"):
                        if _is_within_dir(os.path.join(f"{drive}\\", meta_dir), check_path):
                            return True
            else:
                if _is_within_posix_prefix(check_path, _POSIX_PROTECTED_WRITE_PREFIXES):
                    return True
    return False


def _path_components(path):
    norm = os.path.normpath(path)
    _, tail = os.path.splitdrive(norm)
    return [part for part in tail.replace("\\", "/").split("/") if part and part != "."]


def _is_sensitive_name(name, is_dir=False):
    clean = name.lower().rstrip(". ")
    if not clean:
        return False
    if clean in _SENSITIVE_DIRS:
        return True
    if is_dir:
        return False
    if clean in _SENSITIVE_EXACT_NAMES:
        return True
    if clean.startswith(_SENSITIVE_PREFIXES):
        return True
    if clean.endswith(_SENSITIVE_EXTENSIONS):
        return True
    return False


def _is_within_sandbox(real_candidate):
    sandbox = os.path.realpath(SAFE_SANDBOX_DIR)
    return _is_within_dir(sandbox, real_candidate)


def _norm_abs_path(path):
    return os.path.normcase(os.path.abspath(os.path.expanduser(path)))


def _get_effective_root(for_write=False):
    """Resolve `(root_path, sandboxed)` from access mode, patched test roots, and config.

    When `sandboxed` is True (in 'restricted' mode, or when FILES_READ_ROOT /
    FILES_WRITE_ROOT has been explicitly overridden away from its initial value),
    paths are confined strictly inside `root_path`. Otherwise, relative paths
    resolve against `root_path` (CODING_WORKSPACE_DIR or home) while absolute
    paths may access across all mounted drives/filesystems.
    """
    if access_control.get_access_mode() == "restricted":
        sandbox = os.path.realpath(SAFE_SANDBOX_DIR)
        if not for_write:
            os.makedirs(sandbox, exist_ok=True)
        return sandbox, True

    module_root = FILES_WRITE_ROOT if for_write else FILES_READ_ROOT
    initial_root = _INITIAL_WRITE_ROOT if for_write else _INITIAL_READ_ROOT
    if module_root and _norm_abs_path(module_root) != _norm_abs_path(initial_root):
        return os.path.expanduser(module_root), True

    cfg_attr = "FILES_WRITE_ROOT" if for_write else "FILES_READ_ROOT"
    cfg_root = (getattr(config, cfg_attr, "") or "").strip()
    if cfg_root and _norm_abs_path(cfg_root) != _norm_abs_path(initial_root):
        return os.path.expanduser(cfg_root), True

    cfg_workspace = (getattr(config, "CODING_WORKSPACE_DIR", "") or "").strip()
    if cfg_workspace:
        return os.path.expanduser(cfg_workspace), False

    return os.path.expanduser(cfg_root or module_root or os.path.expanduser("~")), False


def _is_sensitive_path(target, raw_joined=None):
    """Return True if `target` (or `raw_joined` before symlink resolution)
    points to Mave's own files, Linux kernel/device pseudo-filesystems, or
    a sensitive credential/config location."""
    protected_files = {os.path.normcase(p) for p in _MAVE_PROTECTED_FILES}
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
            protected_files.add(os.path.normcase(os.path.realpath(cfg_path)))
    for candidate in (target, raw_joined):
        if not candidate:
            continue
        real_candidate = os.path.realpath(candidate)
        if _is_within_dir(_MAVE_DIR, real_candidate) and not _is_within_sandbox(real_candidate):
            return True
        if os.path.normcase(real_candidate) in protected_files:
            return True
        if _is_within_posix_prefix(real_candidate, _POSIX_PSEUDO_OR_SECRET_PREFIXES):
            return True
        if _is_within_posix_prefix(os.path.abspath(candidate), _POSIX_PSEUDO_OR_SECRET_PREFIXES):
            return True

        parts = _path_components(candidate)
        for idx, part in enumerate(parts):
            is_last = idx == len(parts) - 1
            if _is_sensitive_name(part, is_dir=not is_last):
                return True
            if is_last and _is_sensitive_name(part, is_dir=True):
                return True
    return False


def _safe_join(root, path):
    """Resolve `path` against `root` (following symlinks via realpath) and
    refuse anything that would escape outside of `root`."""
    real_root = os.path.realpath(root)
    norm_path = _expand_user_prefix(_normalize_relative_path(path))
    joined = os.path.abspath(os.path.join(real_root, norm_path))
    real_candidate = os.path.realpath(joined)
    if not _is_within_dir(real_root, real_candidate):
        raise ValueError(f"'{path}' is outside the folder I'm allowed to access.")
    return real_candidate


def _safe_resolve_and_check(root, path, sandboxed=True):
    """Resolve `path` against `root` and return `(real_target, raw_joined)`.

    When `sandboxed` is True, enforces containment inside `root` via `_safe_join`.
    When `sandboxed` is False (entire-drive mode), relative paths resolve against
    `root` while absolute or `~` paths resolve anywhere on local drives.
    """
    norm_path = _expand_user_prefix(_normalize_relative_path(path))
    if sandboxed:
        real_root = os.path.realpath(root)
        raw_joined = os.path.abspath(os.path.join(real_root, norm_path))
        target = _safe_join(root, path)
        return target, raw_joined

    base_root = os.path.abspath(os.path.expanduser(root))
    raw_joined = os.path.abspath(os.path.join(base_root, norm_path)) if norm_path else base_root
    target = os.path.realpath(raw_joined)
    return target, raw_joined


def _create_backup(target):
    """Create a non-destructive backup of `target` before overwriting."""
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


def list_files(directory=""):
    root, sandboxed = _get_effective_root(for_write=False)
    try:
        target, raw_joined = _safe_resolve_and_check(root, directory, sandboxed=sandboxed)
    except ValueError as e:
        return str(e)
    if _is_sensitive_path(target, raw_joined):
        return "Access denied: that folder is protected."
    if not os.path.isdir(target):
        return f"'{directory}' isn't a folder I can find."

    allowed, reason = access_control.authorize(
        "list_files",
        f"List files in '{directory or '.'}'",
        f"Target folder: {target}",
    )
    if not allowed:
        return reason

    try:
        entries = sorted(os.listdir(target))
    except OSError as e:
        return f"Couldn't list that folder: {e}"

    real_root = os.path.realpath(root)
    visible_entries = []
    for name in entries:
        full = os.path.join(target, name)
        real_entry = os.path.realpath(full)
        if sandboxed and not _is_within_dir(real_root, real_entry):
            continue
        if _is_sensitive_path(real_entry, full):
            continue
        visible_entries.append((name, full))

    if not visible_entries:
        return "That folder is empty."

    lines = []
    for name, full in visible_entries[:MAX_LISTED_ENTRIES]:
        lines.append(f"{name}/" if os.path.isdir(full) else name)
    if len(visible_entries) > MAX_LISTED_ENTRIES:
        lines.append(f"...and {len(visible_entries) - MAX_LISTED_ENTRIES} more")
    return "\n".join(lines)


def read_file(path):
    if not (path or "").strip():
        return "No file path given."
    root, sandboxed = _get_effective_root(for_write=False)
    try:
        target, raw_joined = _safe_resolve_and_check(root, path, sandboxed=sandboxed)
    except ValueError as e:
        return str(e)
    if _is_sensitive_path(target, raw_joined):
        return "Access denied: that file is protected."
    if not os.path.isfile(target):
        return f"'{path}' isn't a file I can find."

    allowed, reason = access_control.authorize(
        "read_file",
        f"Read file '{path}'",
        f"Target file: {target}",
    )
    if not allowed:
        return reason

    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(MAX_READ_CHARS + 1)
    except OSError as e:
        return f"Couldn't read that file: {e}"
    if len(content) > MAX_READ_CHARS:
        content = content[:MAX_READ_CHARS] + "\n...[truncated]"
    return content or "(that file is empty)"


def write_file(path, content, overwrite=False):
    """Write a text file anywhere permitted on the drive or workspace.

    In 'restricted' mode, writes are blocked and file access is sandboxed to
    `SAFE_SANDBOX_DIR`. In 'with_permission' and 'full_control' modes, relative
    paths resolve against `CODING_WORKSPACE_DIR` and full absolute paths are
    supported across drives while refusing sensitive/Mave-internal paths and
    critical OS system directories. Existing files are never silently
    overwritten unless `overwrite=True`, in which case a backup copy is
    created first.
    """
    path = (path or "").strip() or "untitled.txt"
    root, sandboxed = _get_effective_root(for_write=True)
    try:
        target, raw_joined = _safe_resolve_and_check(root, path, sandboxed=sandboxed)
    except ValueError as e:
        return str(e)
    if _is_sensitive_path(target, raw_joined):
        return "Access denied: that file path is protected."
    if _is_protected_write_path(target, raw_joined):
        return "Access denied: writing to protected system directories is not allowed."
    if os.path.isdir(target):
        return f"'{path}' is a folder, not a file."

    text_content = "" if content is None else str(content)
    exists = os.path.exists(target)
    if access_control.get_access_mode() != "restricted" and exists and not overwrite:
        return (
            f"'{path}' already exists. Refusing to overwrite an existing file "
            "without overwrite=True (or choose a different filename)."
        )

    allowed, reason = access_control.authorize(
        "write_file",
        f"Write file '{path}'" + (" (overwrite)" if exists else ""),
        f"Target path: {target} ({len(text_content)} chars)",
    )
    if not allowed:
        return reason

    backup_note = ""
    if exists:
        if not overwrite:
            return (
                f"'{path}' already exists. Refusing to overwrite an existing file "
                "without overwrite=True (or choose a different filename)."
            )
        try:
            backup_path = _create_backup(target)
            backup_note = f" (previous version backed up to {os.path.basename(backup_path)})"
        except OSError as e:
            return f"Couldn't back up existing file before overwriting: {e}"

    try:
        parent_dir = os.path.dirname(target)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(text_content)
    except OSError as e:
        return f"Couldn't save that file: {e}"
    return f"Saved to {target}{backup_note}"


def create_folder(path):
    """Create a folder (and missing parent folders) under the workspace or any drive."""
    path = (path or "").strip()
    if not path:
        return "No folder path given."
    root, sandboxed = _get_effective_root(for_write=True)
    try:
        target, raw_joined = _safe_resolve_and_check(root, path, sandboxed=sandboxed)
    except ValueError as e:
        return str(e)
    if _is_sensitive_path(target, raw_joined):
        return "Access denied: that folder path is protected."
    if _is_protected_write_path(target, raw_joined):
        return "Access denied: creating folders in protected system directories is not allowed."
    if os.path.isfile(target):
        return f"'{path}' already exists as a file."

    allowed, reason = access_control.authorize(
        "create_folder",
        f"Create folder '{path}'",
        f"Target folder: {target}",
    )
    if not allowed:
        return reason

    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        return f"Couldn't create that folder: {e}"
    return f"Created folder: {target}"


def list_project_tree(directory="", max_depth=3, max_entries=300):
    """Return a read-only file tree for the given project folder.

    Returns a list of dicts: ``{name, rel_path, abs_path, is_dir, depth}``
    (with ``depth=0`` for immediate children of the target directory), skipping
    ``.git``, ``venv``, ``__pycache__``, ``node_modules``, and sensitive paths.
    Respects ``access_control`` mode: in ``"restricted"`` mode, lists
    ``SAFE_SANDBOX_DIR`` instead of arbitrary paths outside the sandbox.
    """
    if max_depth is None or max_depth <= 0 or max_entries is None or max_entries <= 0:
        return []

    mode = access_control.get_access_mode()
    if mode == "restricted":
        sandbox = os.path.realpath(SAFE_SANDBOX_DIR)
        os.makedirs(sandbox, exist_ok=True)
        root = sandbox
        sandboxed = True
        target = sandbox
        raw_joined = sandbox
        if directory and str(directory).strip():
            try:
                cand_target, cand_raw = _safe_resolve_and_check(sandbox, directory, sandboxed=True)
                if os.path.isdir(cand_target) and not _is_sensitive_path(cand_target, cand_raw):
                    target = cand_target
                    raw_joined = cand_raw
            except ValueError:
                target = sandbox
                raw_joined = sandbox
    else:
        root, sandboxed = _get_effective_root(for_write=False)
        try:
            target, raw_joined = _safe_resolve_and_check(root, directory, sandboxed=sandboxed)
        except ValueError:
            return []
        if _is_sensitive_path(target, raw_joined):
            return []
        if not os.path.isdir(target):
            return []

    allowed, _ = access_control.authorize(
        "list_files",
        f"List project tree in '{directory or '.'}'",
        f"Target folder: {target}",
    )
    if not allowed:
        return []

    real_root = os.path.realpath(root)
    results = []
    visited_dirs = {os.path.normcase(os.path.realpath(target))}

    def _walk(current_dir, depth):
        if len(results) >= max_entries or depth >= max_depth:
            return
        try:
            with os.scandir(current_dir) as it:
                raw_entries = list(it)
        except OSError:
            return

        sortable = []
        for entry in raw_entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                continue
            sortable.append((not is_dir, entry.name.lower(), entry.name, is_dir))
        sortable.sort()

        for _, lower_name, name, is_dir in sortable:
            if len(results) >= max_entries:
                break
            if is_dir and lower_name in _TREE_SKIP_DIRS:
                continue

            full_path = os.path.join(current_dir, name)
            real_entry = os.path.realpath(full_path)
            if sandboxed and not _is_within_dir(real_root, real_entry):
                continue
            if _is_sensitive_path(real_entry, full_path):
                continue

            rel_path = os.path.relpath(full_path, target).replace("\\", "/")
            results.append({
                "name": name,
                "rel_path": rel_path,
                "abs_path": os.path.abspath(full_path),
                "is_dir": is_dir,
                "depth": depth,
            })

            if is_dir and depth + 1 < max_depth and len(results) < max_entries:
                real_key = os.path.normcase(real_entry)
                if real_key not in visited_dirs:
                    visited_dirs.add(real_key)
                    _walk(full_path, depth + 1)

    _walk(target, 0)
    return results

