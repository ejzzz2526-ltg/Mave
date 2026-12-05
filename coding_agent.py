"""Bridge from Mave's voice & Developer Mode UI to the Gemini coding model."""

import importlib
import os
import re
import sys
import threading

from google import genai
from google.genai import types

import config
import tools_files

try:
    import access_control
except ImportError:
    access_control = None

try:
    import dev_memory as _dev_memory_mod
except ImportError:
    _dev_memory_mod = None

DEFAULT_CODING_MODEL = "gemini-2.5-pro"
MAX_TOOL_ROUNDS = 10
MAX_HISTORY_TURNS = 8
MAX_SPOKEN_CHARS = 900

EFFORT_LEVELS = ("low", "medium", "high")
DEFAULT_EFFORT_LEVEL = "medium"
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

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_GENERIC_TITLES = frozenset({"", "new chat", "new conversation", "untitled", "developer chat"})

_lock = threading.RLock()
_workspace_lock = threading.RLock()
_history: list[list[types.Content]] = []
_session_generation = 0
_transcript_callback = None
_dev_chat_callback = None
_dev_mode_active = False
_coding_effort: str | None = None

CODING_FILE_TOOLS = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="list_files",
            description=(
                "List files and folders inside a directory. Relative paths resolve from "
                "the configured workspace/home root; full absolute paths anywhere on the "
                "user's drive(s) (C:\\..., D:\\..., /..., ~/...) are supported in "
                "with_permission and full_control modes (restricted mode is sandboxed to mave_files/)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "directory": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root, or a full absolute "
                            "path anywhere on the user's drive(s) (C:\\..., D:\\..., /..., ~/...). "
                            "Leave empty for the workspace/root folder itself."
                        ),
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="read_file",
            description=(
                "Read the text content of a file. Relative paths resolve from the configured "
                "workspace/home root; full absolute paths anywhere on the user's drive(s) are "
                "supported in with_permission and full_control modes (restricted mode is sandboxed to mave_files/)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root, or a full absolute "
                            "path anywhere on the user's drive(s) (C:\\..., D:\\..., /..., ~/...)."
                        ),
                    )
                },
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="write_file",
            description=(
                "Write a text file. Relative paths resolve from the configured workspace/home "
                "root; full absolute paths anywhere on the user's drive(s) are supported in "
                "with_permission and full_control modes. Existing files require overwrite=true "
                "(which creates a .bak backup first)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root, or a full absolute "
                            "path anywhere on the user's drive(s) (C:\\..., D:\\..., /..., ~/...)."
                        ),
                    ),
                    "content": types.Schema(
                        type=types.Type.STRING,
                        description="Complete text content to write to the file.",
                    ),
                    "overwrite": types.Schema(
                        type=types.Type.BOOLEAN,
                        description=(
                            "Set to true when intentionally replacing an existing file "
                            "(a .bak backup is saved first). Defaults to false."
                        ),
                    ),
                },
                required=["path", "content"],
            ),
        ),
        types.FunctionDeclaration(
            name="create_folder",
            description=(
                "Create a folder (and missing parent folders). Relative paths resolve from "
                "the configured workspace/home root; full absolute paths anywhere on the "
                "user's drive(s) are supported in with_permission and full_control modes."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root, or a full absolute "
                            "path anywhere on the user's drive(s) (C:\\..., D:\\..., /..., ~/...)."
                        ),
                    )
                },
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="save_dev_note",
            description=(
                "Save a persistent developer note (such as an architecture decision, build/test "
                "command, or coding convention) to Developer Mode memory for the active project "
                "or globally. Unlike file tools that operate on relative or full absolute paths, "
                "notes are stored separately in Developer memory."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "note": types.Schema(
                        type=types.Type.STRING,
                        description="Short standalone developer note to remember.",
                    ),
                    "scope": types.Schema(
                        type=types.Type.STRING,
                        description="Optional scope: 'project' (default) or 'global'.",
                    ),
                },
                required=["note"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_dev_notes",
            description=(
                "List saved Developer Mode notes for the active project and/or global developer "
                "memory. Unlike file tools that inspect relative or full absolute paths on disk, "
                "this reads only Developer memory."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "scope": types.Schema(
                        type=types.Type.STRING,
                        description="Optional scope filter: 'all' (default), 'project', or 'global'.",
                    ),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="forget_dev_note",
            description=(
                "Remove an outdated Developer Mode note by 1-based index from list_dev_notes "
                "or by matching text. Unlike file tools that modify relative or full absolute paths, "
                "this updates only Developer memory."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "note_or_index": types.Schema(
                        type=types.Type.STRING,
                        description="1-based index number or matching note text to remove.",
                    ),
                    "scope": types.Schema(
                        type=types.Type.STRING,
                        description="Optional scope: 'project' (default) or 'global'.",
                    ),
                },
                required=["note_or_index"],
            ),
        ),
    ]
)

DEV_SELF_HEAL_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="self_heal_application",
            description=(
                "Diagnose, fix, test, and verify a bug or requested improvement in Mave's "
                "own application codebase using an isolated debugging memory (debug_memory.json) "
                "and running py_compile + unittest before keeping changes. Optionally restarts "
                "Mave cleanly once tests pass."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "issue": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Clear description of the bug, error, traceback, or improvement "
                            "to fix in Mave itself."
                        ),
                    ),
                    "auto_restart": types.Schema(
                        type=types.Type.BOOLEAN,
                        description=(
                            "Whether to automatically restart Mave after edits succeed and "
                            "verification tests pass. Defaults to true."
                        ),
                    ),
                },
                required=["issue"],
            ),
        ),
    ]
)


def _get_dev_memory():
    global _dev_memory_mod
    if _dev_memory_mod is not None:
        return _dev_memory_mod
    try:
        _dev_memory_mod = importlib.import_module("dev_memory")
    except ImportError:
        _dev_memory_mod = None
    return _dev_memory_mod


def _get_self_heal():
    mod = sys.modules.get("self_heal")
    if mod is not None:
        return mod
    try:
        return importlib.import_module("self_heal")
    except ImportError:
        return None


def normalize_effort_level(level: str | None, default: str = DEFAULT_EFFORT_LEVEL) -> str:
    """Normalize an effort level string to 'low', 'medium', or 'high'."""
    if level is None or isinstance(level, bool):
        return default
    cleaned = str(level).strip().lower()
    if cleaned in EFFORT_LEVELS:
        return cleaned
    return default


def set_coding_effort(level: str) -> str:
    """Validate and set the active Developer Mode coding effort level."""
    global _coding_effort
    if not isinstance(level, str):
        raise ValueError(f"Invalid effort level: {level!r}. Expected one of {EFFORT_LEVELS}.")
    cleaned = level.strip().lower()
    if cleaned not in EFFORT_LEVELS:
        raise ValueError(f"Invalid effort level: {level!r}. Expected one of {EFFORT_LEVELS}.")
    with _lock:
        _coding_effort = cleaned
        setattr(config, "CODING_EFFORT_LEVEL", cleaned)
    return cleaned


def get_coding_effort() -> str:
    """Return the active coding effort level ('low', 'medium', or 'high')."""
    with _lock:
        cfg_val = getattr(config, "CODING_EFFORT_LEVEL", None)
        if cfg_val is not None and not isinstance(cfg_val, bool):
            cleaned = str(cfg_val).strip().lower()
            if cleaned in EFFORT_LEVELS:
                return cleaned
        if _coding_effort in EFFORT_LEVELS:
            return _coding_effort
        return DEFAULT_EFFORT_LEVEL


def set_dev_mode_active(active: bool) -> bool:
    """Set whether Mave is currently operating in Developer Mode."""
    global _dev_mode_active
    flag = bool(active)
    with _lock:
        _dev_mode_active = flag
    return flag


def is_dev_mode_active() -> bool:
    """Return True if Developer Mode is active."""
    with _lock:
        return _dev_mode_active


def set_dev_chat_callback(cb) -> None:
    """Register a thread-safe callback(event_dict) for Developer Mode chat updates."""
    global _dev_chat_callback
    if cb is not None and not callable(cb):
        raise TypeError("dev_chat_callback must be callable or None.")
    with _lock:
        _dev_chat_callback = cb


def get_dev_chat_callback():
    """Return the currently registered Developer chat callback, if any."""
    with _lock:
        return _dev_chat_callback


def _emit_dev_chat_event(event: dict) -> None:
    if not isinstance(event, dict):
        return
    with _lock:
        cb = _dev_chat_callback
    if cb is not None:
        try:
            cb(event)
        except Exception as exc:
            print(f"[coding_agent] dev_chat_callback error: {exc}", flush=True)


def set_transcript_callback(cb):
    """Register a thread-safe callback(speaker, text) for GUI transcript display."""
    global _transcript_callback
    with _lock:
        _transcript_callback = cb


def get_transcript_callback():
    """Return the currently registered transcript callback, if any."""
    with _lock:
        return _transcript_callback


def reset_coding_session() -> str:
    """Clear the rolling coding conversation history so the next task starts fresh."""
    global _session_generation
    with _lock:
        _history.clear()
        _session_generation += 1
    return "Started a fresh coding session."


def get_history_length() -> int:
    """Return the number of completed turns stored in the rolling coding history."""
    with _lock:
        return len(_history)


def _emit_transcript(speaker: str, text: str) -> None:
    if not text:
        return
    with _lock:
        cb = _transcript_callback
    if cb is not None:
        try:
            cb(speaker, text)
        except Exception as exc:
            print(f"[coding_agent] transcript callback error: {exc}", flush=True)


def _emit_status(on_status, text: str) -> None:
    if callable(on_status):
        try:
            on_status(text)
        except Exception as exc:
            print(f"[coding_agent] status callback error: {exc}", flush=True)


def _create_client(api_key: str):
    return genai.Client(api_key=api_key)


def _get_runtime_settings() -> tuple[str, str, str]:
    api_key = (getattr(config, "GEMINI_API_KEY", "") or "").strip()
    model_name = (
        getattr(config, "GEMINI_CODING_MODEL", DEFAULT_CODING_MODEL) or DEFAULT_CODING_MODEL
    ).strip()
    raw_workspace = (
        getattr(config, "CODING_WORKSPACE_DIR", "")
        or getattr(config, "FILES_READ_ROOT", "")
        or os.path.expanduser("~")
    )
    workspace_dir = str(raw_workspace).strip() or os.path.expanduser("~")
    return api_key, model_name, os.path.abspath(os.path.expanduser(workspace_dir))


def _get_access_mode_label() -> str:
    mod = access_control
    if mod is None:
        try:
            import access_control as mod
        except ImportError:
            mod = None
    if mod is not None:
        getter = getattr(mod, "get_access_mode", None)
        if callable(getter):
            try:
                return str(getter())
            except Exception:
                pass
    return str(getattr(config, "ACCESS_MODE", "with_permission"))


def get_tool_round_budget(effort_level: str) -> int:
    """Return the maximum number of tool rounds allowed for the given effort level."""
    return EFFORT_TOOL_ROUNDS.get(normalize_effort_level(effort_level), MAX_TOOL_ROUNDS)


def _get_tool_round_budget(effort: str) -> int:
    return get_tool_round_budget(effort)


def build_thinking_config(model_name: str, effort_level: str) -> types.ThinkingConfig | None:
    """Build a Gemini ThinkingConfig tailored to model family and effort level."""
    lower = (model_name or "").strip().lower()
    norm_effort = normalize_effort_level(effort_level)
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


def _build_thinking_config(model_name: str, effort: str) -> types.ThinkingConfig | None:
    return build_thinking_config(model_name, effort)


def _is_thinking_config_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    if (
        "api_key" in msg
        or "api key" in msg
        or "401" in msg
        or "unauthenticated" in msg
        or "429" in msg
        or "resource_exhausted" in msg
        or "quota" in msg
    ):
        return False
    return any(
        token in msg
        for token in (
            "thinking",
            "thinking_config",
            "thinkingconfig",
            "thinking_level",
            "thinkinglevel",
            "thinking_budget",
            "thinkingbudget",
            "invalid_argument",
            "invalid argument",
            "unknown field",
            "unsupported",
            "not supported",
            "400",
        )
    )


def _generate_content_with_thinking_fallback(
    client,
    model_name: str,
    contents,
    system_instruction: str,
    tools=None,
    thinking_config: types.ThinkingConfig | None = None,
):
    """Call generate_content with optional thinking_config, retrying once without it if rejected."""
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
    except Exception as exc:
        if thinking_config is not None and _is_thinking_config_error(exc):
            print(
                f"[coding_agent] thinking_config rejected by '{model_name}', retrying without it: {exc}",
                flush=True,
            )
            kwargs.pop("thinking_config", None)
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(**kwargs),
            )
            return resp, None
        raise


def _build_system_prompt(workspace_dir: str, access_mode: str) -> str:
    return (
        "You are Mave's expert software engineering and coding model. "
        "You receive delegated coding, debugging, refactoring, architecture, and code-review "
        "tasks from Mave's real-time voice interface.\n\n"
        f"Configured workspace directory: {workspace_dir}\n"
        f"Current machine access control mode: {access_mode}\n\n"
        "File tools guidelines:\n"
        "- You have list_files, read_file, write_file, and create_folder tools obeying access_control.\n"
        "- Relative paths resolve from the configured workspace directory above; in 'with_permission' "
        "and 'full_control' modes, full absolute paths anywhere on the user's drive(s) "
        "(such as C:\\..., D:\\..., /..., ~/...) are also supported.\n"
        "- In 'restricted' mode, reads are sandboxed to Mave's mave_files/ folder and all writes/folder creations are blocked.\n"
        "- Inspect relevant folders and files before proposing or making edits.\n"
        "- When modifying an existing file with write_file, pass overwrite=true (tools_files "
        "creates a .bak backup automatically).\n"
        "- Sensitive files (.env, .ssh, .git, keys, and Mave's own runtime files) and critical OS system write paths are protected.\n"
        "- If a file tool returns a permission denial, access denied, or restricted-mode message, "
        "do NOT retry the blocked write; respect the denial, report what was blocked, and provide "
        "code snippets or guidance in your response instead.\n\n"
        "Response format:\n"
        "- Start with a clear, concise plain-language summary of what you did, found, or "
        "recommend (suitable for being spoken aloud by the voice assistant).\n"
        "- Include any detailed code blocks, diffs, or technical explanations afterwards so they "
        "appear cleanly in the GUI transcript."
    )


def _build_dev_system_prompt(
    project_dir: str,
    access_mode: str,
    effort: str,
    dev_memory_block: str = "",
) -> str:
    prompt = (
        "You are Mave in Developer Mode, an expert software engineering assistant modeled on "
        "agentic IDE workflows. Help the user inspect repositories, debug issues, design "
        "architecture, write clean code, and manage project-specific developer notes.\n\n"
        f"Active project directory: {project_dir}\n"
        f"Current machine access control mode: {access_mode}\n"
        f"Reasoning effort level: {effort}\n\n"
        "Tools available:\n"
        "- File tools (list_files, read_file, write_file, create_folder) obey access_control:\n"
        "  * Relative paths resolve against the active project directory above; in 'with_permission' "
        "and 'full_control' modes, full absolute paths anywhere on the user's drive(s) are also supported.\n"
        "  * In 'restricted' mode, reads are sandboxed to mave_files/ and writes/folder creations are blocked.\n"
        "  * Inspect relevant files before editing, and pass overwrite=true when modifying an existing file.\n"
        "  * Respect any access-control denial immediately without retrying blocked writes.\n"
        "- Developer memory tools (save_dev_note, list_dev_notes, forget_dev_note):\n"
        "  * Store project conventions, architecture decisions, and build/test commands in isolated "
        "Developer Mode memory (completely separate from Assistant personal memory and Self-Heal debug_memory.json).\n"
        "- Self-healing tool (self_heal_application):\n"
        "  * When the user asks to diagnose, fix, or self-heal a bug in Mave itself, call "
        "self_heal_application(issue, auto_restart=True) so Mave's isolated self-heal harness "
        "inspects Mave's codebase, runs verification tests, and restarts Mave cleanly if tests pass.\n\n"
        "Response format:\n"
        "- Be clear, accurate, and practical. Reference exact file paths and symbol names you observed.\n"
        "- Use fenced markdown code blocks when presenting code or diffs."
    )
    mem = (dev_memory_block or "").strip()
    if mem:
        prompt += f"\n\n{mem}"
    return prompt


def _is_denial_result(result_text: str) -> bool:
    lower = (result_text or "").lower()
    return (
        "access denied" in lower
        or "permission denied" in lower
        or "restricted mode" in lower
        or "switch access control" in lower
    )


def _execute_dev_memory_tool(name: str, args: dict, project_dir: str | None) -> str:
    dm = _get_dev_memory()
    if dm is None:
        return "Developer memory module (dev_memory.py) is not available."

    raw_scope = args.get("scope")
    scope = (str(raw_scope).strip().lower() if raw_scope is not None else "") or ""

    if name == "save_dev_note":
        note = args.get("note", "")
        target_proj = None if scope == "global" else project_dir
        saved = dm.add_dev_note(note, project_dir=target_proj)
        if saved:
            label = "global developer memory" if target_proj is None else f"project ({target_proj})"
            return f"Saved developer note to {label}."
        return "Developer note skipped (empty or already saved)."

    if name == "list_dev_notes":
        mode = scope or "all"
        sections = []
        if project_dir and mode in ("all", "project"):
            proj_notes = dm.load_dev_notes(project_dir=project_dir)
            if proj_notes:
                lines = [f"{i}. {n}" for i, n in enumerate(proj_notes, 1)]
                sections.append(f"Project notes ({project_dir}):\n" + "\n".join(lines))
            elif mode == "project":
                sections.append(f"No project developer notes saved for {project_dir}.")
        if mode in ("all", "global"):
            global_notes = dm.load_dev_notes(project_dir=None)
            if global_notes:
                lines = [f"{i}. {n}" for i, n in enumerate(global_notes, 1)]
                sections.append("Global developer notes:\n" + "\n".join(lines))
            elif mode == "global":
                sections.append("No global developer notes saved.")
        return "\n\n".join(sections) if sections else "No developer notes saved yet."

    if name == "forget_dev_note":
        target = args.get("note_or_index", "")
        if scope == "global":
            return str(dm.forget_dev_note(target, project_dir=None))
        if scope == "project" or not project_dir:
            return str(dm.forget_dev_note(target, project_dir=project_dir))
        res = str(dm.forget_dev_note(target, project_dir=project_dir))
        if "no saved" in res.lower() or "no matching" in res.lower() or "not found" in res.lower():
            global_res = str(dm.forget_dev_note(target, project_dir=None))
            if "forgot" in global_res.lower() or "removed" in global_res.lower():
                return global_res
        return res

    return f"Unknown developer memory tool '{name}'."


def _execute_self_heal_tool(args: dict) -> str:
    sh = _get_self_heal()
    if sh is None or not hasattr(sh, "run_self_heal"):
        return "Self-healing module (self_heal.py) is not available."
    issue = (args.get("issue") or "").strip()
    raw_auto = args.get("auto_restart", True)
    if isinstance(raw_auto, str):
        auto_restart = raw_auto.strip().lower() not in ("0", "false", "no", "off")
    else:
        auto_restart = bool(raw_auto)
    return str(sh.run_self_heal(issue, auto_restart=auto_restart))


def _execute_file_tool(
    name: str,
    args: dict,
    project_dir: str | None = None,
) -> tuple[str, str | None, bool]:
    """Run one coding/file/dev-memory/self-heal tool and return (result_text, modified_path, was_denied)."""
    modified_path = None
    try:
        if name == "list_files":
            directory = args.get("directory") or ""
            print(f"[coding_agent] list_files('{directory}')", flush=True)
            result = tools_files.list_files(directory)
        elif name == "read_file":
            path = args.get("path") or ""
            print(f"[coding_agent] read_file('{path}')", flush=True)
            result = tools_files.read_file(path)
        elif name == "write_file":
            path = args.get("path") or ""
            content = args.get("content")
            if content is None:
                content = ""
            overwrite = bool(args.get("overwrite", False))
            print(f"[coding_agent] write_file('{path}', overwrite={overwrite})", flush=True)
            result = tools_files.write_file(path, content, overwrite=overwrite)
            if isinstance(result, str) and result.startswith("Saved to "):
                modified_path = path or "untitled.txt"
        elif name == "create_folder":
            path = args.get("path") or ""
            print(f"[coding_agent] create_folder('{path}')", flush=True)
            result = tools_files.create_folder(path)
            if isinstance(result, str) and result.startswith("Created folder: "):
                modified_path = path
        elif name in ("save_dev_note", "list_dev_notes", "forget_dev_note"):
            print(f"[coding_agent] {name}({args})", flush=True)
            result = _execute_dev_memory_tool(name, args, project_dir=project_dir)
        elif name == "self_heal_application":
            print(f"[coding_agent] self_heal_application({args.get('issue')!r})", flush=True)
            result = _execute_self_heal_tool(args)
        else:
            result = f"Unknown coding file tool '{name}'."
    except Exception as exc:
        result = f"File tool '{name}' failed: {exc}"

    result_str = str(result)
    return result_str, modified_path, _is_denial_result(result_str)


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
    msg = str(exc).strip() or exc.__class__.__name__
    lower = msg.lower()
    if (
        "api_key" in lower
        or "api key" in lower
        or "401" in lower
        or "unauthenticated" in lower
        or ("permission_denied" in lower and "key" in lower)
    ):
        return (
            "Gemini API key appears invalid or unauthorized. "
            "Please check GEMINI_API_KEY in Options -> API Keys."
        )
    if (
        "429" in lower
        or "resource_exhausted" in lower
        or "quota" in lower
        or "rate limit" in lower
    ):
        return (
            f"Coding model '{model_name}' hit a quota or rate limit. "
            "Please wait a moment or switch the Coding Model in Options -> AI Models."
        )
    if (
        "404" in lower
        or ("not found" in lower and "model" in lower)
        or "not supported for generatecontent" in lower
    ):
        return (
            f"Coding model '{model_name}' is unavailable or unsupported. "
            "Please choose another Coding Model in Options -> AI Models."
        )
    return f"Coding model '{model_name}' request failed: {msg}"


def _build_spoken_summary(
    full_text: str,
    modified_files: list[str],
    denied_actions: list[str],
) -> str:
    raw = (full_text or "").strip()
    has_code_block = bool(_FENCED_CODE_RE.search(raw))

    cleaned = _FENCED_CODE_RE.sub("[code block shown in transcript]", raw)
    cleaned = re.sub(r"(\[code block shown in transcript\]\s*){2,}", "[code blocks shown in transcript]\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if len(cleaned) > MAX_SPOKEN_CHARS:
        cutoff = cleaned.rfind(". ", 0, MAX_SPOKEN_CHARS)
        if cutoff < MAX_SPOKEN_CHARS // 2:
            cutoff = cleaned.rfind("\n", 0, MAX_SPOKEN_CHARS)
        if cutoff < MAX_SPOKEN_CHARS // 2:
            cutoff = MAX_SPOKEN_CHARS - 3
            cleaned = cleaned[:cutoff].rstrip() + "..."
        else:
            cleaned = cleaned[: cutoff + 1].rstrip()
        cleaned += " (Full details are shown in the transcript.)"
    elif has_code_block and "transcript" not in cleaned.lower():
        cleaned = f"{cleaned}\n(Full code is shown in the transcript.)"

    if not cleaned:
        if modified_files:
            cleaned = "Completed the coding task."
        elif denied_actions:
            cleaned = "Some requested file actions were blocked by access control."
        else:
            cleaned = "The coding model completed without returning text."

    parts = [cleaned]
    if modified_files:
        parts.append(f"Modified files: {', '.join(modified_files)}")
    if denied_actions and "denied" not in cleaned.lower() and "restricted" not in cleaned.lower():
        parts.append(f"Blocked actions: {'; '.join(denied_actions)}")
    return "\n".join(parts)


def _derive_conversation_title(prompt_text: str) -> str:
    first_line = " ".join((prompt_text or "").strip().splitlines()).strip()
    if not first_line:
        return "New Chat"
    if len(first_line) <= 48:
        return first_line
    return first_line[:45].rstrip() + "..."


def _run_coding_tool_loop(
    client,
    model_name: str,
    system_prompt: str,
    prior_contents: list[types.Content],
    user_prompt: str,
    effort: str,
    project_dir: str,
    on_status=None,
    extra_tools: list[types.Tool] | None = None,
):
    """Execute the multi-round coding tool loop against `project_dir`."""
    norm_effort = normalize_effort_level(effort)
    max_rounds = get_tool_round_budget(norm_effort)
    active_thinking = build_thinking_config(model_name, norm_effort)
    loop_tools = [CODING_FILE_TOOLS]
    if extra_tools:
        loop_tools.extend(extra_tools)

    turn_contents: list[types.Content] = [
        types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)])
    ]
    modified_files: list[str] = []
    denied_actions: list[str] = []
    final_text = ""
    error_msg: str | None = None

    _emit_status(on_status, f"Thinking ({norm_effort.title()})...")

    with _workspace_lock:
        had_workspace_attr = hasattr(config, "CODING_WORKSPACE_DIR")
        prev_workspace = getattr(config, "CODING_WORKSPACE_DIR", None)
        if project_dir:
            setattr(config, "CODING_WORKSPACE_DIR", project_dir)
        try:
            for _round in range(max_rounds):
                try:
                    response, active_thinking = _generate_content_with_thinking_fallback(
                        client=client,
                        model_name=model_name,
                        contents=prior_contents + turn_contents,
                        system_instruction=system_prompt,
                        tools=loop_tools,
                        thinking_config=active_thinking,
                    )
                except Exception as exc:
                    error_msg = _format_api_error(model_name, exc)
                    break

                function_calls = getattr(response, "function_calls", None) or []
                model_content = _extract_model_content(response, function_calls=function_calls)
                if model_content is not None:
                    turn_contents.append(model_content)

                if not function_calls:
                    final_text = (getattr(response, "text", None) or "").strip()
                    break

                response_parts = []
                for fc in function_calls:
                    fc_name = getattr(fc, "name", "") or ""
                    raw_args = getattr(fc, "args", None)
                    fc_args = dict(raw_args) if raw_args else {}
                    _emit_status(on_status, f"Running {fc_name} ({norm_effort.title()})...")
                    result_str, mod_path, was_denied = _execute_file_tool(
                        fc_name,
                        fc_args,
                        project_dir=project_dir,
                    )
                    if mod_path and mod_path not in modified_files:
                        modified_files.append(mod_path)
                    if was_denied:
                        denied_note = (
                            f"{fc_name}({fc_args.get('path') or fc_args.get('directory') or ''}): "
                            f"{result_str}"
                        )
                        if denied_note not in denied_actions:
                            denied_actions.append(denied_note)
                    response_parts.append(
                        types.Part.from_function_response(
                            name=fc_name,
                            response={"result": result_str},
                        )
                    )
                turn_contents.append(types.Content(role="user", parts=response_parts))
                _emit_status(on_status, f"Thinking ({norm_effort.title()})...")
            else:
                turn_contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    "You have reached the tool call limit for this request. "
                                    "Please summarize what you completed, any files modified, and next steps."
                                )
                            )
                        ],
                    )
                )
                _emit_status(on_status, f"Summarizing ({norm_effort.title()})...")
                try:
                    wrap_response, _ = _generate_content_with_thinking_fallback(
                        client=client,
                        model_name=model_name,
                        contents=prior_contents + turn_contents,
                        system_instruction=system_prompt,
                        tools=None,
                        thinking_config=active_thinking,
                    )
                    wrap_content = _extract_model_content(wrap_response)
                    if wrap_content is not None:
                        turn_contents.append(wrap_content)
                    final_text = (getattr(wrap_response, "text", None) or "").strip()
                except Exception as exc:
                    if not modified_files and not denied_actions:
                        error_msg = _format_api_error(model_name, exc)
                    else:
                        final_text = (
                            "Reached the maximum number of tool steps before finishing the summary."
                        )
        finally:
            if project_dir:
                if had_workspace_attr:
                    setattr(config, "CODING_WORKSPACE_DIR", prev_workspace)
                elif hasattr(config, "CODING_WORKSPACE_DIR"):
                    delattr(config, "CODING_WORKSPACE_DIR")

    return turn_contents, final_text, modified_files, denied_actions, error_msg


def run_dev_chat_turn(
    task: str,
    conversation_id: str | None = None,
    project_dir: str | None = None,
    model_name: str | None = None,
    effort_level: str | None = None,
    on_status=None,
) -> dict:
    """Execute one Developer Mode conversation turn backed by dev_memory.py."""
    task_text = (task or "").strip()
    api_key, default_model, default_workspace = _get_runtime_settings()
    resolved_model = (model_name or "").strip() or default_model
    resolved_effort = (
        normalize_effort_level(effort_level)
        if effort_level is not None
        else get_coding_effort()
    )

    dm = _get_dev_memory()
    resolved_project = ""
    if project_dir and str(project_dir).strip():
        resolved_project = os.path.abspath(os.path.expanduser(str(project_dir).strip()))
    elif dm is not None:
        try:
            active_proj = dm.get_active_project()
            if active_proj:
                resolved_project = os.path.abspath(os.path.expanduser(active_proj))
        except Exception:
            resolved_project = ""
    if not resolved_project:
        resolved_project = default_workspace

    if not task_text:
        return {
            "conversation_id": conversation_id,
            "title": "",
            "user_text": "",
            "assistant_text": "",
            "model": resolved_model,
            "effort": resolved_effort,
            "modified_files": [],
            "denied_actions": [],
            "error": "Please provide a coding task or prompt.",
        }

    if dm is None:
        return {
            "conversation_id": conversation_id,
            "title": _derive_conversation_title(task_text),
            "user_text": task_text,
            "assistant_text": "",
            "model": resolved_model,
            "effort": resolved_effort,
            "modified_files": [],
            "denied_actions": [],
            "error": "Developer memory module (dev_memory.py) is unavailable.",
        }

    conv = dm.get_conversation(conversation_id) if conversation_id else None
    if conv is None:
        auto_title = _derive_conversation_title(task_text)
        conv = dm.create_conversation(project_dir=resolved_project, title=auto_title)
    conv_id = conv["id"]
    dm.set_active_conversation_id(conv_id)

    prior_messages = list(conv.get("messages") or [])
    current_title = (conv.get("title") or "").strip()
    if not prior_messages and current_title.lower() in _GENERIC_TITLES:
        new_title = _derive_conversation_title(task_text)
        dm.rename_conversation(conv_id, new_title)
        current_title = new_title
    elif not current_title:
        current_title = _derive_conversation_title(task_text)

    dm.append_message(conv_id, "user", task_text)

    if not api_key:
        err = (
            "Gemini API key is not configured yet. "
            "Please open Options -> API Keys and set GEMINI_API_KEY first."
        )
        dm.append_message(
            conv_id,
            "assistant",
            err,
            model=resolved_model,
            effort=resolved_effort,
        )
        return {
            "conversation_id": conv_id,
            "title": current_title,
            "user_text": task_text,
            "assistant_text": err,
            "model": resolved_model,
            "effort": resolved_effort,
            "modified_files": [],
            "denied_actions": [],
            "error": err,
        }

    prior_contents: list[types.Content] = []
    for msg in prior_messages[-(MAX_HISTORY_TURNS * 2) :]:
        content_text = (msg.get("content") or "").strip()
        if not content_text:
            continue
        role = "model" if msg.get("role") == "assistant" else "user"
        prior_contents.append(
            types.Content(role=role, parts=[types.Part.from_text(text=content_text)])
        )

    access_mode = _get_access_mode_label()
    dev_memory_block = dm.build_dev_memory_block(resolved_project)
    system_prompt = _build_dev_system_prompt(
        resolved_project,
        access_mode,
        resolved_effort,
        dev_memory_block=dev_memory_block,
    )

    try:
        client = _create_client(api_key)
    except Exception as exc:
        err = _format_api_error(resolved_model, exc)
        dm.append_message(
            conv_id,
            "assistant",
            err,
            model=resolved_model,
            effort=resolved_effort,
        )
        return {
            "conversation_id": conv_id,
            "title": current_title,
            "user_text": task_text,
            "assistant_text": err,
            "model": resolved_model,
            "effort": resolved_effort,
            "modified_files": [],
            "denied_actions": [],
            "error": err,
        }

    _, final_text, modified_files, denied_actions, error_msg = _run_coding_tool_loop(
        client=client,
        model_name=resolved_model,
        system_prompt=system_prompt,
        prior_contents=prior_contents,
        user_prompt=task_text,
        effort=resolved_effort,
        project_dir=resolved_project,
        on_status=on_status,
        extra_tools=[DEV_SELF_HEAL_TOOL],
    )

    assistant_text = final_text
    if error_msg:
        err_full = error_msg
        if modified_files and "modified files:" not in err_full.lower():
            err_full += f"\nModified files: {', '.join(modified_files)}"
        if denied_actions and "blocked actions:" not in err_full.lower():
            err_full += f"\nBlocked actions: {'; '.join(denied_actions)}"
        error_msg = err_full
        if not assistant_text:
            assistant_text = err_full
    elif not assistant_text:
        if modified_files:
            assistant_text = f"Completed updates to: {', '.join(modified_files)}."
        elif denied_actions:
            assistant_text = "Requested file actions were blocked by access control."
        else:
            assistant_text = "Completed without returning text."

    dm.append_message(
        conv_id,
        "assistant",
        assistant_text,
        model=resolved_model,
        effort=resolved_effort,
        modified_files=modified_files,
    )
    updated_conv = dm.get_conversation(conv_id)
    final_title = (updated_conv or {}).get("title") or current_title
    _emit_status(on_status, "")

    return {
        "conversation_id": conv_id,
        "title": final_title,
        "user_text": task_text,
        "assistant_text": assistant_text,
        "model": resolved_model,
        "effort": resolved_effort,
        "modified_files": modified_files,
        "denied_actions": denied_actions,
        "error": error_msg,
    }


def ask_coding_model(task: str, context: str = "") -> str:
    """Delegate a coding or technical reasoning task to the configured Gemini coding model."""
    task_text = (task or "").strip()
    if not task_text:
        return "Please provide a coding task or technical question."

    context_text = (context or "").strip()
    user_prompt = task_text
    if context_text:
        user_prompt = f"Task:\n{task_text}\n\nAdditional context:\n{context_text}"

    if is_dev_mode_active():
        dm = _get_dev_memory()
        if dm is not None:
            project_dir = dm.get_active_project() or None
            conv_id = dm.get_active_conversation_id()
            conv = dm.get_conversation(conv_id) if conv_id else None
            if conv is None:
                conv_id = None
            elif project_dir:
                conv_proj = conv.get("project_dir") or ""
                if not conv_proj or os.path.normcase(os.path.abspath(conv_proj)) != os.path.normcase(os.path.abspath(project_dir)):
                    matched = dm.get_or_select_project_conversation(project_dir)
                    conv_id = matched["id"] if matched else None

            def _voice_status(status_text: str) -> None:
                _emit_dev_chat_event(
                    {
                        "type": "status",
                        "status": status_text,
                        "conversation_id": conv_id,
                        "source": "voice",
                    }
                )

            result = run_dev_chat_turn(
                task=user_prompt,
                conversation_id=conv_id,
                project_dir=project_dir,
                effort_level=get_coding_effort(),
                on_status=_voice_status,
            )
            event = dict(result)
            event["type"] = "turn_complete"
            event["source"] = "voice"
            _emit_dev_chat_event(event)

            if result.get("error"):
                return str(result["error"])
            return _build_spoken_summary(
                result.get("assistant_text", ""),
                result.get("modified_files") or [],
                result.get("denied_actions") or [],
            )

    api_key, model_name, workspace_dir = _get_runtime_settings()
    if not api_key:
        return (
            "Gemini API key is not configured yet. "
            "Please open Options -> API Keys and set GEMINI_API_KEY first."
        )

    access_mode = _get_access_mode_label()
    system_prompt = _build_system_prompt(workspace_dir, access_mode)
    effort = get_coding_effort()

    with _lock:
        session_gen = _session_generation
        prior_contents = [item for turn in _history for item in turn]

    try:
        client = _create_client(api_key)
    except Exception as exc:
        return _format_api_error(model_name, exc)

    turn_contents, final_text, modified_files, denied_actions, error_msg = _run_coding_tool_loop(
        client=client,
        model_name=model_name,
        system_prompt=system_prompt,
        prior_contents=prior_contents,
        user_prompt=user_prompt,
        effort=effort,
        project_dir=workspace_dir,
    )

    if error_msg:
        err_out = error_msg
        if modified_files:
            err_out += f"\nModified files: {', '.join(modified_files)}"
        if denied_actions:
            err_out += f"\nBlocked actions: {'; '.join(denied_actions)}"
        return err_out

    with _lock:
        if _session_generation == session_gen:
            _history.append(turn_contents)
            if len(_history) > MAX_HISTORY_TURNS:
                del _history[:-MAX_HISTORY_TURNS]

    if final_text:
        _emit_transcript(f"Coder ({model_name})", final_text)

    return _build_spoken_summary(final_text, modified_files, denied_actions)
