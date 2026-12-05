import importlib

from google.genai import types

import coding_agent
import memory
import tools_files
import tools_schedule
import tools_spotify
import tools_system
import tools_web

try:
    import self_heal
except ImportError:
    self_heal = None

MEMORY_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="remember_fact",
            description=(
                "Save a fact about the user or ongoing context to long-term "
                "memory, so it can be recalled in future conversations even "
                "after the app restarts."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "fact": types.Schema(
                        type=types.Type.STRING,
                        description="The fact to remember, as a short standalone sentence.",
                    )
                },
                required=["fact"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_facts",
            description=(
                "List all saved long-term memory facts about the user with "
                "their 1-based index numbers, so they can be reviewed or forgotten."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="forget_fact",
            description=(
                "Remove an outdated or incorrect fact from long-term memory "
                "by its 1-based index from list_facts or by matching text."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "fact_or_index": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "The 1-based index number from list_facts (e.g. '2') "
                            "or the fact text/phrase to remove."
                        ),
                    )
                },
                required=["fact_or_index"],
            ),
        ),
        types.FunctionDeclaration(
            name="recall_past_conversation",
            description=(
                "Search your long-term memory of past conversations for "
                "relevant context. Use this when the user references "
                "something from an earlier session that isn't already in "
                "your current context."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description="Keywords or topic to search for, e.g. 'trip to Japan' or 'project deadline'.",
                    ),
                    "date_from": types.Schema(
                        type=types.Type.STRING,
                        description="Optional earliest ISO date/datetime filter, e.g. '2026-12-01'.",
                    ),
                    "date_to": types.Schema(
                        type=types.Type.STRING,
                        description="Optional latest ISO date/datetime filter, e.g. '2026-12-05'.",
                    ),
                },
                required=["query"],
            ),
        ),
    ]
)

FILE_TOOLS = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="list_files",
            description=(
                "List files and folders inside a directory. Relative paths resolve from "
                "the configured workspace/home root; full absolute paths across the user's "
                "drive(s) (C:\\..., D:\\..., /..., ~/...) are supported in with_permission "
                "and full_control modes (restricted mode is sandboxed to mave_files/)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "directory": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root (e.g. 'Documents' or 'Downloads'), "
                            "or a full absolute path anywhere on the user's drive(s) (e.g. 'C:\\Projects', 'D:\\', '/home/user'). "
                            "Leave empty for the workspace/home folder itself."
                        ),
                    )
                },
            ),
        ),
        types.FunctionDeclaration(
            name="read_file",
            description=(
                "Read the text content of a file. Relative paths resolve from the configured "
                "workspace/home root; full absolute paths across the user's drive(s) are supported "
                "in with_permission and full_control modes (restricted mode is sandboxed to mave_files/)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root (e.g. 'Documents/notes.txt'), "
                            "or a full absolute path anywhere on the user's drive(s) (e.g. 'C:\\Projects\\app.py', '/etc/hosts', '~/notes.txt')."
                        ),
                    )
                },
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="write_file",
            description=(
                "Write a text file. Relative paths resolve from the configured workspace/home root; "
                "full absolute paths across the user's drive(s) (C:\\..., D:\\..., /..., ~/...) are "
                "supported in with_permission and full_control modes. Existing files are protected "
                "unless overwrite=true (which backs up the old file first)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root (e.g. 'Documents/todo.txt' or 'todo.txt'), "
                            "or a full absolute path anywhere on the user's drive(s) (e.g. 'D:\\Notes\\todo.txt', '~/todo.txt')."
                        ),
                    ),
                    "content": types.Schema(type=types.Type.STRING, description="The text content to save."),
                    "overwrite": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="Set to true only if the user explicitly wants to overwrite an existing file (a .bak backup is created first). Defaults to false.",
                    ),
                },
                required=["path", "content"],
            ),
        ),
        types.FunctionDeclaration(
            name="create_folder",
            description=(
                "Create a new folder (and any missing parent folders). Relative paths resolve from "
                "the configured workspace/home root; full absolute paths across the user's drive(s) "
                "(C:\\..., D:\\..., /..., ~/...) are supported in with_permission and full_control modes."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Relative path under the workspace/home root (e.g. 'Documents/Projects/MyApp'), "
                            "or a full absolute path anywhere on the user's drive(s) (e.g. 'D:\\Projects\\MyApp', '~/MyApp')."
                        ),
                    )
                },
                required=["path"],
            ),
        ),
    ]
)

WEB_SEARCH_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="search_web",
            description="Search the web for current information - news, facts, or anything you're not certain about. Returns results for you to read/summarize aloud.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"query": types.Schema(type=types.Type.STRING, description="What to search for.")},
                required=["query"],
            ),
        ),
        types.FunctionDeclaration(
            name="open_web_search",
            description=(
                "Actually opens a search engine (or site like YouTube/Amazon) in the user's default "
                "browser with the given query, so THEY can see and browse results themselves - use "
                "this when the user says things like 'search for X', 'look up X for me', 'open Google "
                "and search X', or 'search YouTube for X'. This is different from search_web: that one "
                "reads results back to the user by voice, this one puts it on their screen."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(type=types.Type.STRING, description="What to search for."),
                    "engine": types.Schema(
                        type=types.Type.STRING,
                        description="Which search engine/site: google | bing | duckduckgo | youtube | amazon. Defaults to google if not specified or unrecognized.",
                    ),
                },
                required=["query"],
            ),
        ),
    ]
)

SCHEDULE_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="add_reminder",
            description="Add a reminder or scheduled task for the user.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "description": types.Schema(type=types.Type.STRING, description="What to remind the user about."),
                    "when_iso": types.Schema(
                        type=types.Type.STRING,
                        description="When, as an exact ISO 8601 datetime, e.g. 2026-08-29T14:30:00. You'll be given the current date/time - use it to resolve relative phrases like 'tomorrow' or 'next Friday' yourself.",
                    ),
                },
                required=["description", "when_iso"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_reminders",
            description="List all of the user's upcoming reminders.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="remove_reminder",
            description="Cancel a reminder, given its id from list_reminders.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"reminder_id": types.Schema(type=types.Type.STRING, description="The id shown by list_reminders.")},
                required=["reminder_id"],
            ),
        ),
    ]
)

SPOTIFY_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="spotify_play",
            description="Play a song/artist/album on Spotify by search, or resume playback if no query is given.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"query": types.Schema(type=types.Type.STRING, description="What to search for and play, e.g. 'Blinding Lights The Weeknd'. Leave empty to just resume.")},
            ),
        ),
        types.FunctionDeclaration(
            name="spotify_pause",
            description="Pause Spotify playback.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="spotify_next",
            description="Skip to the next track on Spotify.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="spotify_previous",
            description="Go back to the previous track on Spotify.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="spotify_set_volume",
            description="Set Spotify playback volume.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"percent": types.Schema(type=types.Type.INTEGER, description="Volume from 0 to 100.")},
                required=["percent"],
            ),
        ),
        types.FunctionDeclaration(
            name="spotify_current_track",
            description="Get what's currently playing on Spotify.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="spotify_add_to_queue",
            description="Add a song to the Spotify playback queue by search, without interrupting what's currently playing.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"query": types.Schema(type=types.Type.STRING, description="What song to queue up, e.g. 'Blinding Lights The Weeknd'.")},
                required=["query"],
            ),
        ),
    ]
)

SYSTEM_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="open_app",
            description="Open/launch an application on the user's computer, e.g. Chrome, Notepad, Calculator, Discord, VS Code, File Explorer.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"name": types.Schema(type=types.Type.STRING, description="Name of the app to open, e.g. 'chrome', 'notepad', 'discord'.")},
                required=["name"],
            ),
        ),
        types.FunctionDeclaration(
            name="close_app",
            description="Force-close a running application by name. This does NOT prompt to save unsaved work - only use it when the user clearly wants the app closed.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"name": types.Schema(type=types.Type.STRING, description="Name of the running app/process to close, e.g. 'chrome', 'discord'.")},
                required=["name"],
            ),
        ),
        types.FunctionDeclaration(
            name="set_system_volume",
            description="Set the computer's overall system volume (not just Spotify's).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"percent": types.Schema(type=types.Type.INTEGER, description="Volume from 0 to 100.")},
                required=["percent"],
            ),
        ),
        types.FunctionDeclaration(
            name="set_system_mute",
            description="Mute or unmute the computer's overall system audio.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"muted": types.Schema(type=types.Type.BOOLEAN, description="True to mute, false to unmute.")},
                required=["muted"],
            ),
        ),
        types.FunctionDeclaration(
            name="system_status",
            description="Get the computer's current status: battery level, free disk space, CPU and memory usage.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
    ]
)

CODING_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="ask_coding_model",
            description=(
                "Delegate complex coding, debugging, refactoring, software architecture, "
                "code review, and multi-file editing tasks to the configured expert "
                "coding model. Returns a concise spoken summary and modified files list, "
                "while full code is shown in the transcript."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "task": types.Schema(
                        type=types.Type.STRING,
                        description="Clear description of the coding, debugging, or technical task.",
                    ),
                    "context": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Optional extra context such as file paths, error logs, "
                            "language/framework preferences, or constraints."
                        ),
                    ),
                },
                required=["task"],
            ),
        ),
        types.FunctionDeclaration(
            name="reset_coding_session",
            description=(
                "Clear the coding model's rolling conversation context to start fresh "
                "on a new coding topic."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
    ]
)

SELF_HEAL_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="self_heal_application",
            description=(
                "Diagnose, fix, test, and verify a bug or requested improvement in Mave's "
                "own application codebase using an isolated debugging memory (debug_memory.json) "
                "and running verification tests before keeping changes, then optionally restart Mave."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "issue": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "Clear description of the bug, error, traceback, or behavior "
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

ALL_TOOLS = [
    MEMORY_TOOL,
    FILE_TOOLS,
    WEB_SEARCH_TOOL,
    SCHEDULE_TOOL,
    SPOTIFY_TOOL,
    SYSTEM_TOOL,
    CODING_TOOL,
    SELF_HEAL_TOOL,
]

ASSISTANT_MEMORY_TOOL_NAMES = frozenset(
    {
        "remember_fact",
        "list_facts",
        "forget_fact",
        "recall_past_conversation",
    }
)

DEVELOPER_TOOLS = [
    FILE_TOOLS,
    WEB_SEARCH_TOOL,
    SCHEDULE_TOOL,
    SPOTIFY_TOOL,
    SYSTEM_TOOL,
    CODING_TOOL,
    SELF_HEAL_TOOL,
]


def normalize_operation_mode(mode: str | None) -> str:
    """Normalize an operation mode string to 'assistant' or 'developer'."""
    if mode is None:
        return "assistant"
    cleaned = str(mode).strip().lower()
    if cleaned in ("developer", "dev", "developer_mode", "dev_mode"):
        return "developer"
    return "assistant"


def get_tools_for_mode(mode: str = "assistant") -> list[types.Tool]:
    """Return tool declarations for the active operation mode.

    In 'developer' mode, Assistant personal memory tools are excluded so
    Developer Mode never reads from or writes to Assistant personal memory.
    """
    if normalize_operation_mode(mode) == "developer":
        return list(DEVELOPER_TOOLS)
    return list(ALL_TOOLS)


def _handle_remember_fact(args):
    fact = args.get("fact", "")
    saved = memory.add_fact(fact)
    print(f"[memory] saved fact ({saved}): {fact}", flush=True)
    return {"status": "saved" if saved else "skipped"}


def _handle_list_facts(_args):
    facts = memory.list_facts()
    print(f"[memory] list_facts() -> {len(facts)} fact(s)", flush=True)
    if not facts:
        return {"result": "No saved facts yet."}
    formatted = "\n".join(f"{i}. {fact}" for i, fact in enumerate(facts, 1))
    return {"result": formatted}


def _handle_forget_fact(args):
    target = args.get("fact_or_index", "")
    print(f"[memory] forget_fact('{target}')", flush=True)
    return {"result": memory.forget_fact(target)}


def _handle_recall_past_conversation(args):
    query = args.get("query", "")
    date_from = args.get("date_from")
    date_to = args.get("date_to")
    results = memory.search_conversations(query, date_from=date_from, date_to=date_to)
    print(f"[memory] recall '{query}' -> {len(results)} match(es)", flush=True)
    if results:
        results_text = "\n".join(
            f"[{r.get('timestamp', '')}] User said: \"{r.get('user', '')}\" | You replied: \"{r.get('assistant', '')}\""
            for r in results
        )
    else:
        results_text = "No matching past conversation found."
    return {"results": results_text}


def _handle_search_web(args):
    query = args.get("query", "")
    print(f"[web] searching '{query}'", flush=True)
    return {"results": tools_web.search_web(query)}


def _handle_open_web_search(args):
    query = args.get("query", "")
    engine = args.get("engine", "google")
    print(f"[web] opening browser search '{query}' on {engine}", flush=True)
    return {"result": tools_web.open_search(query, engine)}


def _handle_list_files(args):
    directory = args.get("directory", "")
    print(f"[files] list_files('{directory}')", flush=True)
    return {"result": tools_files.list_files(directory)}


def _handle_read_file(args):
    path = args.get("path", "")
    print(f"[files] read_file('{path}')", flush=True)
    return {"result": tools_files.read_file(path)}


def _handle_write_file(args):
    path = args.get("path", "")
    content = args.get("content", "")
    overwrite = bool(args.get("overwrite", False))
    print(f"[files] write_file('{path}', overwrite={overwrite})", flush=True)
    return {"result": tools_files.write_file(path, content, overwrite=overwrite)}


def _handle_create_folder(args):
    path = args.get("path", "")
    print(f"[files] create_folder('{path}')", flush=True)
    return {"result": tools_files.create_folder(path)}


def _handle_add_reminder(args):
    description = args.get("description", "")
    when_iso = args.get("when_iso", "")
    print(f"[schedule] add_reminder('{description}', {when_iso})", flush=True)
    return {"result": tools_schedule.add_reminder(description, when_iso)}


def _handle_list_reminders(_args):
    print("[schedule] list_reminders()", flush=True)
    return {"result": tools_schedule.list_reminders()}


def _handle_remove_reminder(args):
    reminder_id = args.get("reminder_id", "")
    print(f"[schedule] remove_reminder('{reminder_id}')", flush=True)
    return {"result": tools_schedule.remove_reminder(reminder_id)}


def _handle_spotify_play(args):
    query = args.get("query", "")
    print(f"[spotify] play('{query}')", flush=True)
    return {"result": tools_spotify.play(query)}


def _handle_spotify_pause(_args):
    print("[spotify] pause()", flush=True)
    return {"result": tools_spotify.pause()}


def _handle_spotify_next(_args):
    print("[spotify] next_track()", flush=True)
    return {"result": tools_spotify.next_track()}


def _handle_spotify_previous(_args):
    print("[spotify] previous_track()", flush=True)
    return {"result": tools_spotify.previous_track()}


def _handle_spotify_set_volume(args):
    percent = args.get("percent", 50)
    print(f"[spotify] set_volume({percent})", flush=True)
    return {"result": tools_spotify.set_volume(percent)}


def _handle_spotify_current_track(_args):
    print("[spotify] current_track()", flush=True)
    return {"result": tools_spotify.current_track()}


def _handle_spotify_add_to_queue(args):
    query = args.get("query", "")
    print(f"[spotify] add_to_queue('{query}')", flush=True)
    return {"result": tools_spotify.add_to_queue(query)}


def _handle_open_app(args):
    app_name = args.get("name", "")
    print(f"[system] open_app('{app_name}')", flush=True)
    return {"result": tools_system.open_app(app_name)}


def _handle_close_app(args):
    app_name = args.get("name", "")
    print(f"[system] close_app('{app_name}')", flush=True)
    return {"result": tools_system.close_app(app_name)}


def _handle_set_system_volume(args):
    percent = args.get("percent", 50)
    print(f"[system] set_system_volume({percent})", flush=True)
    return {"result": tools_system.set_system_volume(percent)}


def _handle_set_system_mute(args):
    muted = args.get("muted", True)
    print(f"[system] set_system_mute({muted})", flush=True)
    return {"result": tools_system.set_system_mute(muted)}


def _handle_system_status(_args):
    print("[system] system_status()", flush=True)
    return {"result": tools_system.system_status()}


def _handle_ask_coding_model(args):
    task = args.get("task", "")
    context = args.get("context", "") or ""
    print(f"[coding] ask_coding_model({task!r})", flush=True)
    return {"result": coding_agent.ask_coding_model(task, context=context)}


def _handle_reset_coding_session(_args):
    print("[coding] reset_coding_session()", flush=True)
    return {"result": coding_agent.reset_coding_session()}


def _get_self_heal_module():
    global self_heal
    if self_heal is None:
        self_heal = importlib.import_module("self_heal")
    return self_heal


def _handle_self_heal_application(args):
    issue = (args.get("issue") or "").strip()
    raw_auto = args.get("auto_restart", True)
    if isinstance(raw_auto, str):
        auto_restart = raw_auto.strip().lower() not in ("0", "false", "no", "off")
    else:
        auto_restart = bool(raw_auto)
    print(f"[self_heal] self_heal_application({issue!r}, auto_restart={auto_restart})", flush=True)
    mod = _get_self_heal_module()
    return {"result": mod.run_self_heal(issue, auto_restart=auto_restart)}


TOOL_HANDLERS = {
    "remember_fact": _handle_remember_fact,
    "list_facts": _handle_list_facts,
    "forget_fact": _handle_forget_fact,
    "recall_past_conversation": _handle_recall_past_conversation,
    "search_web": _handle_search_web,
    "open_web_search": _handle_open_web_search,
    "list_files": _handle_list_files,
    "read_file": _handle_read_file,
    "write_file": _handle_write_file,
    "create_folder": _handle_create_folder,
    "add_reminder": _handle_add_reminder,
    "list_reminders": _handle_list_reminders,
    "remove_reminder": _handle_remove_reminder,
    "spotify_play": _handle_spotify_play,
    "spotify_pause": _handle_spotify_pause,
    "spotify_next": _handle_spotify_next,
    "spotify_previous": _handle_spotify_previous,
    "spotify_set_volume": _handle_spotify_set_volume,
    "spotify_current_track": _handle_spotify_current_track,
    "spotify_add_to_queue": _handle_spotify_add_to_queue,
    "open_app": _handle_open_app,
    "close_app": _handle_close_app,
    "set_system_volume": _handle_set_system_volume,
    "set_system_mute": _handle_set_system_mute,
    "system_status": _handle_system_status,
    "ask_coding_model": _handle_ask_coding_model,
    "reset_coding_session": _handle_reset_coding_session,
    "self_heal_application": _handle_self_heal_application,
}


def handle_tool_call(fc, mode: str | None = None):
    """Run one function call and return the response payload dictionary."""
    name = getattr(fc, "name", "") or ""
    raw_args = getattr(fc, "args", None)
    args = dict(raw_args) if raw_args else {}

    if mode is not None and normalize_operation_mode(mode) == "developer":
        if name in ASSISTANT_MEMORY_TOOL_NAMES:
            print(f"[tool] blocked assistant memory tool '{name}' in developer mode", flush=True)
            return {
                "error": (
                    f"Tool '{name}' is disabled in Developer Mode to keep "
                    "Assistant personal memory isolated."
                )
            }

    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        print(f"[tool] unknown function call: {name}", flush=True)
        return {"error": f"Unknown tool '{name}'"}

    try:
        return handler(args)
    except Exception as e:
        print(f"[tool] error in '{name}': {e}", flush=True)
        return {"error": f"Tool '{name}' failed: {e}"}
