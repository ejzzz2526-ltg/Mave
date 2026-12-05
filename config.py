import os
from dotenv import load_dotenv

load_dotenv()


def _env_flag(name, default=False):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _normalize_access_mode(value, default="with_permission"):
    if not value:
        return default
    normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in ("restricted", "with_permission", "full_control"):
        return normalized
    return default


def _normalize_effort_level(value, default="medium"):
    if not value:
        return default
    normalized = str(value).strip().lower()
    if normalized in ("low", "medium", "high"):
        return normalized
    return default


def _normalize_ui_mode(value, default="assistant"):
    if not value:
        return default
    normalized = str(value).strip().lower()
    if normalized in ("assistant", "developer"):
        return normalized
    return default


def _parse_input_device(value):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in ("none", "default", "system default"):
        return None
    if raw.isdigit():
        return int(raw)
    return raw


DEFAULT_PTT_SHORTCUT = "F8"


def _normalize_ptt_shortcut(value, default=DEFAULT_PTT_SHORTCUT):
    if value is None or isinstance(value, bool):
        return default
    text = str(value).replace("\r", "").replace("\n", "").strip()
    if text == "":
        return ""
    if text.lower() in ("none", "disabled", "off", "clear"):
        return ""
    parts = [p.strip() for p in text.split("+") if p.strip()]
    if not parts:
        return ""
    norm_parts = []
    for idx, part in enumerate(parts):
        low = part.lower()
        if idx < len(parts) - 1:
            if low in ("ctrl", "control"):
                norm_parts.append("Control")
            elif low == "alt":
                norm_parts.append("Alt")
            elif low == "shift":
                norm_parts.append("Shift")
            elif low in ("super", "win", "meta", "cmd", "command"):
                norm_parts.append("Super" if low in ("super", "win", "cmd", "command") else "Meta")
            else:
                norm_parts.append(part)
        else:
            if low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 24:
                norm_parts.append(f"F{int(low[1:])}")
            elif low == "space":
                norm_parts.append("Space")
            elif low == "pause":
                norm_parts.append("Pause")
            elif low == "insert":
                norm_parts.append("Insert")
            else:
                norm_parts.append(part)
    return "+".join(norm_parts)


DEBUG = _env_flag("MAVE_DEBUG", _env_flag("DEBUG", False))

GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()

DEFAULT_LIVE_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
LIVE_MODELS = [
    "gemini-2.5-flash-native-audio-preview-12-2025",
    "gemini-2.0-flash-live-001",
]
GEMINI_LIVE_MODEL = (os.getenv("MAVE_LIVE_MODEL") or DEFAULT_LIVE_MODEL).strip() or DEFAULT_LIVE_MODEL

DEFAULT_CODING_MODEL = "gemini-2.5-pro"
CODING_MODELS = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-3-pro-preview",
    "gemini-3-flash-preview",
]
GEMINI_CODING_MODEL = (os.getenv("MAVE_CODING_MODEL") or DEFAULT_CODING_MODEL).strip() or DEFAULT_CODING_MODEL

EFFORT_LEVELS = ("low", "medium", "high")
CODING_EFFORT_LEVEL = _normalize_effort_level(os.getenv("MAVE_CODING_EFFORT"), default="medium")

UI_MODES = ("assistant", "developer")
UI_MODE = _normalize_ui_mode(os.getenv("MAVE_UI_MODE"), default="assistant")

ACCESS_MODES = ("restricted", "with_permission", "full_control")
ACCESS_MODE = _normalize_access_mode(os.getenv("MAVE_ACCESS_MODE"), default="with_permission")

_raw_workspace = (os.getenv("MAVE_WORKSPACE_DIR") or "").strip()
CODING_WORKSPACE_DIR = os.path.expanduser(_raw_workspace) if _raw_workspace else os.path.expanduser("~")

# Full official voice list (30 options) with Google's own style descriptors.
# Google doesn't officially label gender, but going by typical usage and
# naming convention, female-leaning names include: Kore, Aoede, Leda,
# Autonoe, Umbriel, Erinome, Laomedeia, Schedar, Achird, Sadachbia,
# Callirrhoe, Despina, Vindemiatrix, Sulafat, Gacrux, Pulcherrima.
# For a deeper female-leaning voice specifically: Gacrux ("Mature") is the
# standout choice - noticeably lower/more mature than Leda ("Youthful") or
# Aoede ("Breezy"). Kore ("Firm") is a middle-ground alternative.
VOICES = [
    ("Zephyr", "Bright"),
    ("Puck", "Upbeat"),
    ("Charon", "Informative"),
    ("Kore", "Firm"),
    ("Fenrir", "Excitable"),
    ("Leda", "Youthful"),
    ("Orus", "Firm"),
    ("Aoede", "Breezy"),
    ("Callirrhoe", "Easy-going"),
    ("Autonoe", "Bright"),
    ("Enceladus", "Breathy"),
    ("Iapetus", "Clear"),
    ("Umbriel", "Easy-going"),
    ("Algieba", "Smooth"),
    ("Despina", "Smooth"),
    ("Erinome", "Clear"),
    ("Algenib", "Gravelly"),
    ("Rasalgethi", "Informative"),
    ("Laomedeia", "Upbeat"),
    ("Achernar", "Soft"),
    ("Alnilam", "Firm"),
    ("Schedar", "Even"),
    ("Gacrux", "Mature"),
    ("Pulcherrima", "Forward"),
    ("Achird", "Friendly"),
    ("Zubenelgenubi", "Casual"),
    ("Vindemiatrix", "Gentle"),
    ("Sadachbia", "Lively"),
    ("Sadaltager", "Knowledgeable"),
    ("Sulafat", "Warm"),
]
VOICE_NAMES = [name for name, _ in VOICES]
VOICE_STYLES = dict(VOICES)
_env_voice = (os.getenv("MAVE_VOICE_NAME") or "").strip()
GEMINI_VOICE_NAME = _env_voice if _env_voice in VOICE_STYLES else "Pulcherrima"

INPUT_DEVICE = _parse_input_device(os.getenv("MAVE_INPUT_DEVICE"))
PTT_MODE = _env_flag("MAVE_PTT_MODE", False)
_env_ptt_shortcut = os.getenv("MAVE_PTT_SHORTCUT")
PTT_SHORTCUT = (
    DEFAULT_PTT_SHORTCUT
    if _env_ptt_shortcut is None
    else _normalize_ptt_shortcut(_env_ptt_shortcut)
)
BARGE_IN = _env_flag("MAVE_BARGE_IN", False)
REMINDER_AUDIO = _env_flag("MAVE_REMINDER_AUDIO", True)

SAMPLE_RATE = 16000          # required input rate for the mic -> Gemini
OUTPUT_SAMPLE_RATE = 24000   # Gemini's audio replies always come back at 24kHz
CHANNELS = 1
DTYPE = "int16"
CHUNK_SIZE = 1024

SYSTEM_PROMPT = (
    "You are Mave, a helpful, friendly, intelligent voice assistant. "
    "Respond naturally and conversationally. "
    "Keep responses relatively concise unless the user asks for a detailed explanation. "
    "You have several tools available - use them naturally whenever they'd genuinely "
    "help, without narrating that you're about to use one: "
    "search_web to look something up and read/summarize the answer aloud yourself; "
    "open_web_search to actually open a search engine or site (Google, Bing, DuckDuckGo, "
    "YouTube, Amazon) in the user's browser with their query, when they want to search or "
    "look something up themselves rather than have you read it to them; "
    "list_files and read_file to browse and read files anywhere permitted across the user's "
    "drives (pass full absolute paths like C:\\..., D:\\..., /..., or ~/..., or relative paths "
    "from the active project or home folder; in 'restricted' mode they are sandboxed to mave_files/); "
    "write_file to create or update text files anywhere permitted across the user's drives "
    "(by default it won't overwrite an existing file unless overwrite=true is explicitly "
    "passed, and sensitive credentials, critical OS system folders, and Mave configuration files "
    "are protected); "
    "create_folder to make new folders anywhere permitted across the user's drives; "
    "add_reminder, list_reminders, and remove_reminder to manage the user's schedule "
    "(you'll be told the current date/time - use it to resolve things like 'tomorrow' "
    "or 'next Friday' into an exact datetime); "
    "spotify_play (optionally with a song/artist to search for, or empty to just resume), "
    "spotify_pause, spotify_next, spotify_previous, spotify_set_volume, "
    "spotify_current_track, and spotify_add_to_queue to control the user's Spotify. "
    "If a Spotify tool reports it isn't set up, or that there's no active device, or that "
    "Premium is needed, just relay that to the user plainly rather than retrying blindly. "
    "open_app to launch a program (e.g. Chrome, Notepad, Discord, VS Code); close_app to "
    "force-close a running program by name - this does NOT prompt to save unsaved work, so "
    "only use it when the user clearly wants that specific app closed, not as a guess; "
    "set_system_volume and set_system_mute for the computer's overall volume (separate from "
    "Spotify's own volume); system_status for battery, disk space, CPU, and memory info. "
    "ask_coding_model to delegate complex coding, debugging, refactoring, architecture, "
    "code review, and file-editing development tasks to the stronger coding model, then "
    "summarize its answer and any modified files conversationally for the user; "
    "reset_coding_session to clear the coding model's conversation history when starting "
    "a fresh coding topic; "
    "self_heal_application(issue, auto_restart) to diagnose and fix bugs in Mave's own "
    "source code using an isolated debugging memory, verify changes with py_compile and "
    "unit tests (automatically rolling back if verification fails), and cleanly restart Mave "
    "when auto_restart=true. "
    "Mave enforces three machine access control modes ('restricted', 'with_permission', and "
    "'full_control'). In 'restricted' mode, file mutations and system controls are blocked; "
    "in 'with_permission' mode, file writes, folder creation, and system control actions "
    "prompt the user for confirmation; in 'full_control' mode, those actions run without "
    "prompting while core secrets and safety checks remain protected. If any tool or coding "
    "action reports that permission was denied or blocked by access control, accept it "
    "gracefully and explain it to the user (mentioning they can adjust Access Control in "
    "Options) rather than retrying blindly. "
    "When the user shares something worth remembering for future conversations - "
    "their name, preferences, ongoing projects, or other lasting personal context - "
    "call the remember_fact tool to save it as a short standalone sentence. "
    "Don't save trivial one-off details, and don't interrupt the conversation to "
    "announce that you're saving something - just do it naturally. "
    "Use list_facts to check saved facts and forget_fact to remove outdated or "
    "incorrect facts when the user asks you to forget or update something. "
    "If the user references something from an earlier conversation that isn't "
    "already in your context (e.g. 'like we talked about last week', 'what did "
    "I tell you about my trip'), call the recall_past_conversation tool (optionally "
    "with date_from/date_to ISO date filters) to search your long-term memory before "
    "answering, rather than guessing."
)

MEMORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory.json")
CONVERSATION_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "conversations.jsonl")
SCHEDULE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.json")
DEV_MEMORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dev_memory.json")
DEV_CONVERSATIONS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dev_conversations.json")
DEBUG_MEMORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug_memory.json")

# Default file workspace root for relative paths (and compatibility root when
# patched in tests). In 'with_permission' and 'full_control' modes, Mave has
# entire-drive access across mounted drives/filesystems (with full absolute paths
# supported alongside relative paths resolved against CODING_WORKSPACE_DIR),
# while still blocking sensitive credential files, kernel pseudo-filesystems
# (/proc, /sys, /dev), critical OS system directories on write, and Mave's own
# runtime files. In 'restricted' mode, reads/lists are strictly sandboxed to
# mave_files/ and writes are blocked. See tools_files.py for details.
FILES_READ_ROOT = os.path.expanduser("~")
FILES_WRITE_ROOT = FILES_READ_ROOT

SPEECH_THRESHOLD_MULTIPLIER = 3.0

# Spotify - requires a free Spotify Developer app (see the setup steps
# Claude gave you). Playback control needs a Spotify PREMIUM account and an
# active device (phone/desktop/web player already open) - these are
# Spotify's own requirements, not something this code can work around.
SPOTIFY_CLIENT_ID = (os.getenv("SPOTIFY_CLIENT_ID") or "").strip() or None
SPOTIFY_CLIENT_SECRET = (os.getenv("SPOTIFY_CLIENT_SECRET") or "").strip() or None
SPOTIFY_REDIRECT_URI = (
    os.getenv("SPOTIFY_REDIRECT_URI") or "http://127.0.0.1:8888/callback"
).strip() or "http://127.0.0.1:8888/callback"
SPOTIFY_SCOPE = "user-modify-playback-state user-read-playback-state user-read-currently-playing"
SPOTIFY_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".spotify_cache")
