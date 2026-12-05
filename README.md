# Mave – Real-Time Voice Assistant with Gemini Live

A cross-platform (Windows & Linux) desktop assistant that streams your voice (or typed text) to Google's Gemini Live API and plays back spoken responses in real time, with zero-IDE configuration, tiered machine access control, expert coding-model delegation, persistent memory, reminders, web search, file tools, Spotify playback control, and system controls.

## Features

- **Zero-IDE Desktop Setup**: Launch `python main.py` directly—if `GEMINI_API_KEY` is not yet configured, Mave opens cleanly and prompts you right into **Options → API Keys**. All credentials and runtime preferences are persisted to `.env` (with `0600` permissions on Linux/POSIX).
- **Dual Modes (`Assistant Mode` | `Developer Mode`)**: Switch anytime from the top mode bar between Mave's streamlined voice assistant view and an Antigravity-style **Developer Mode** coding workspace—complete with project folders, a live file tree, project-scoped conversation history, inline model/effort/permission selectors, an animated voice visualizer, and built-in voice controls.
- **Modern Dark UI & Real-Time Speaking Animation**: Sleek dark-themed Tkinter interface featuring a real-time 30 FPS `SpeakingVisualizer` (`tk.Canvas`) in Assistant Mode and an animated phase-modulated multi-bar equalizer + pulsing orb voice meter in the Developer Mode toolbar, both driven by live mic/playback RMS audio levels (`speaking`, `user_speaking`, `thinking`, `listening`, `muted`, `setup`) alongside color-coded state pills.
- **Real-Time Voice, Text & Configurable Push-to-Talk Shortcut**: Speak naturally with automatic voice activity detection (VAD), toggle **Push-to-Talk (PTT)** mode with a customizable global-in-window shortcut key (`MAVE_PTT_SHORTCUT`, default `F8`, with X11 auto-repeat debouncing and smart text-widget guards), enable hands-free **Barge-in**, or type/paste messages and URLs directly.
- **Voice + Coding Model Delegation**: Mave's fast Live Voice model handles natural conversation and delegates complex coding, debugging, refactoring, and file-editing tasks (`ask_coding_model` / `reset_coding_session`) to a stronger coding model (e.g., `gemini-2.5-pro`). Detailed technical output is posted in the transcript (`Coder (<model>)`) while Mave speaks a concise summary.
- **3-Tier Machine Access Control & Entire-Drive File Access**: Choose between **Restricted** (`mave_files/` sandbox), **With Permission** (default, entire-drive reads with modal Yes/No confirmation prompts for writes/system actions), and **Full Control** in **Options → Access Control** or directly from the Developer Mode composer.
- **Self-Healing Harness & Auto-Restart**: Ask Mave to fix a bug in Mave itself (`self_heal_application`) in either Assistant or Developer Mode. Self-heal inspects and edits repo source files with `.bak` backups, enforces `access_control` permissions, verifies `py_compile` + `unittest` before committing (rolling back automatically if tests fail), and cleanly restarts Mave when verified.
- **Strictly Isolated 3-Way Memories**: Assistant Mode saves personal facts (`memory.json`) and searchable conversation history (`conversations.jsonl`), Developer Mode stores tracked projects, developer notes, and project-scoped coding chats (`dev_memory.json` & `dev_conversations.json`), and Self-Healing keeps its own separate debugging notes and heal log (`debug_memory.json`).
- **Reminders & Scheduling**: Create, list, and cancel reminders (`schedule.json`) with desktop bell, optional audio chime, and visual alerts when due.
- **Web, Files, Spotify & System Tools**: DuckDuckGo search / browser search, entire-drive and workspace file management (Windows `C:\...`, `D:\...` & Linux `/...`, `~/...`) with safety guards, Spotify playback control, app launching/closing, and system volume/status.

## Requirements

- Python 3.9 or newer
- A Google Gemini API key with access to the Gemini Live API
- Windows 10/11 or Linux (X11/Wayland with PortAudio & Tkinter)

## Installation

### 1. Clone the repository

```bash
git clone <your-repo-url>
cd Mave
```

### 2. Install system prerequisites (Linux only)

On Linux, PortAudio (required by `sounddevice`) and Tkinter must be installed via your distribution's package manager:

- **Debian / Ubuntu**:
  ```bash
  sudo apt update
  sudo apt install python3-venv python3-tk libportaudio2 portaudio19-dev
  ```
- **Fedora**:
  ```bash
  sudo dnf install python3-tkinter portaudio portaudio-devel
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -S tk portaudio
  ```

> **Note for Linux audio control**: `set_system_volume` and `set_system_mute` use `wpctl` (PipeWire), `pactl` (PulseAudio), or `amixer` (ALSA) when available.

### 3. Create and activate a virtual environment

- **Windows (PowerShell / CMD)**:
  ```powershell
  python -m venv venv
  venv\Scripts\activate
  ```
- **Linux**:
  ```bash
  python3 -m venv venv
  source venv/bin/activate
  ```

### 4. Install Python dependencies

```bash
pip install -r requirements.txt
```

## Usage & Zero-IDE Configuration

Start Mave from your activated virtual environment:

```bash
python main.py
```

On first launch without a `GEMINI_API_KEY`, Mave automatically displays a setup banner and opens **Options → API Keys** so you can paste your key and click **Save & Apply** without touching an IDE or manually editing `.env`.

### Main Window Controls

- **Top Mode Switcher**: Toggle between **Assistant Mode** (`680x640`) and **Developer Mode** (`1040x720`). Your active mode (`MAVE_UI_MODE`) is saved to `.env`.
- **Animated Voice Visualizer & Status Pills**: Displays a live color-coded status pill, state badge, and real-time `SpeakingVisualizer` reacting to AI playback (`speaking`), mic input (`user_speaking`), model processing (`thinking`), idle listening (`listening`), `muted`, or `setup`.
- **Summary Bar**: Shows active Live model, Coding model, Access Control mode, and Voice.
- **Mute / Unmute**: Pause or resume microphone capture.
- **PTT: OFF / ON + Hold to Talk**: Enable Push-to-Talk mode and hold **Hold to Talk** (or your configured shortcut key, e.g. `F8`, shown on the button as `Hold to Talk [F8]`) while speaking.
- **⚙ Options** (or `Ctrl+,`): Opens the scrollable System Options dialog.
- **Text input + Send (or Enter)**: Send typed commands, questions, or URLs silently without speaking.
- **Close window**: Gracefully cancels UI timers, closes any open dialogs, stops audio streams, and closes the active Gemini Live session.

### Antigravity-Style Developer Mode

Click **Developer Mode** in the top switcher bar to open the coding workspace:

- **Left Sidebar – Projects & Project Files**:
  - Click **Open Folder...** (or choose a recent project from the dropdown) to switch the active project (`dev_memory.json` + `MAVE_WORKSPACE_DIR`).
  - Switching projects automatically filters **Conversations** to that project, selects the project's newest conversation (or opens a fresh **New Chat** view bound to that project), and scopes any new typed or spoken messages to that project.
  - Browse the live **Project Files** tree (automatically skips `.git`, `venv`, `.venv`, `__pycache__`, `node_modules`, and sensitive credential files; in **Restricted** mode, shows `mave_files/`). Double-click any file to insert its path right into the composer.
- **Left Sidebar – Project Conversations**:
  - Click **+ New Chat** to start a new thread bound to the active project, click any saved conversation to restore its messages and project context, or click **x** to delete it.
- **Separate Developer Memory**:
  - Developer Mode stores tracked projects, project/global developer notes (`save_dev_note`, `list_dev_notes`, `forget_dev_note`), and project-scoped coding chats exclusively in `dev_memory.json` and `dev_conversations.json`.
  - Assistant Mode's personal memory (`memory.json`, `conversations.jsonl`) and Self-Healing's debug memory (`debug_memory.json`) remain strictly isolated—personal memory tools are excluded while in Developer Mode, and coding voice turns do not pollute your personal Assistant logs.
- **Rich Chat Feed & Composer**:
  - Styled dark transcript with distinct headers for `YOU` and `DEVELOPER AI`, highlighted fenced code blocks, modified-file badges, and live status updates (e.g. `Thinking (High)...`).
  - Multi-line composer (`Enter` sends, `Shift+Enter` inserts a newline) with an inline selector row for:
    1. **Project** folder picker
    2. **Model** dropdown (`config.CODING_MODELS` or custom model IDs; also updated when refreshing models in Options)
    3. **Effort** (`Low`, `Medium`, `High`) — scales model thinking depth (`ThinkingConfig` with automatic fallback) and tool-step budget (`5` / `10` / `16` rounds)
    4. **Permission** (`Restricted`, `With Permission`, `Full Control`) — synced live with `access_control` and **Options → Access Control**
- **Using Voice in Developer Mode**:
  - The Developer Mode toolbar includes a live voice state badge, an animated 30 FPS multi-bar equalizer + pulsing orb voice meter, **Mute/Unmute**, **PTT**, **Hold to Talk**, and **⚙ Options**.
  - When you speak in Developer Mode, voice coding requests delegate into the active project's Developer chat (`ask_coding_model` → `run_dev_chat_turn`), updating the chat feed and project file tree while Mave speaks a concise summary aloud.

### System Options Menu

1. **Audio & Voice**:
   - Choose any of the 30 Gemini voices (`VOICES`).
   - Select or **Refresh** microphone input devices (PortAudio / ALSA / PulseAudio / Windows WASAPI).
   - Toggle **Push-to-Talk Mode**, **Hands-free Barge-in**, and **Reminder Audio Chime**.
   - Configure **Push-to-Talk Shortcut Key** (`MAVE_PTT_SHORTCUT`, default `F8`) using **Record Key...** (supports single keys like `F8`, `Pause`, `Insert` or modifier combos like `Control+Space`, `Alt+t`) or **Clear**. Global-in-window key handlers include Linux X11 auto-repeat debouncing and avoid hijacking typing inside text boxes for bare keys.
2. **AI Models**:
   - Select or type a custom **Voice Model (Live API)** (default `gemini-2.5-flash-native-audio-preview-12-2025`).
   - Click **Refresh Models from Gemini Key** to query `models.list()` from your Gemini API key (automatically updating both Voice Model choices and Developer Mode's Coding Model dropdown).
   - Coding Model, Reasoning Effort, and Project Folders are managed right in the **Developer Mode** workspace.
3. **Access Control**:
   - **Restricted**: Read-only system status and file reads strictly scoped to Mave's safe `mave_files/` sandbox; blocks all file writes, folder creation, and system controls.
   - **With Permission** *(default)*: Allows non-destructive file reads across your drives directly (relative paths resolve against your configured workspace; full absolute paths like `C:\...`, `D:\...`, `/...`, `~/...` work across drives while protecting secrets, kernel pseudo-filesystems, and Mave internals) and opens a modal **Allow / Deny** confirmation prompt before any file write, folder creation, or system control action.
   - **Full Control**: Allows entire-drive file operations and system controls without prompting while keeping core safety invariants (protecting `.env`, `.spotify_cache`, `.ssh`/secrets, Mave internals, POSIX `/proc`/`/sys`/`/dev`, critical OS write paths such as `C:\Windows`, `Program Files`, `/boot`, `/sbin`, `/bin`, `/usr`, `/lib*`, `/etc`, `/run`, traversal/symlink checks, no `shell=True`, and exact-process + self/parent/OS-PID protections).
4. **API Keys**:
   - Configure `GEMINI_API_KEY` (masked with Show/Hide), optional `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` (masked), `SPOTIFY_REDIRECT_URI`, and `MAVE_DEBUG`.
   - Click **Run Spotify Auth** to run the browser OAuth flow asynchronously without freezing the GUI (or run `python spotify_setup.py` from the terminal if preferred).

### Voice + Coding Model Workflow

When you ask Mave to write, refactor, debug, or inspect code in your configured workspace:
1. The **Live Voice Model** calls `ask_coding_model(task, context)`.
2. The **Coding Model** (`gemini-2.5-pro` or your configured model) runs a multi-step file-tool loop (`list_files`, `read_file`, `write_file`, `create_folder`), obeying your active **Access Control** mode.
3. Full code and technical notes are posted in the GUI transcript as `Coder (<model>)`, while Mave summarizes the result and modified files aloud.
4. Say *"start a new coding session"* (or ask Mave to reset coding context) to invoke `reset_coding_session`.

### Self-Healing Harness & Auto-Restart

Mave includes an isolated self-healing / self-fixing harness (`self_heal.py`) accessible in both **Assistant Mode** and **Developer Mode** via `self_heal_application(issue, auto_restart=True)`:

- **Access Control & Scope**: Blocked in **Restricted** mode, prompts for confirmation in **With Permission** mode, and runs directly in **Full Control** mode. File tools are strictly scoped to Mave's repository code and never read or modify `.env`, `.spotify_cache`, memory/conversation stores, `debug_memory.json`, `venv/`, or `.git/`.
- **Separate Debugging Memory (`debug_memory.json`)**: Self-heal notes (`save_debug_note`, `list_debug_notes`, `forget_debug_note`) and past repair history are stored in `debug_memory.json`, completely isolated from `memory.py` and `dev_memory.py`.
- **Verification Gate, `.bak` Rollback & Auto-Restart**: Every edit creates a `.bak` backup first. Before finishing, the harness runs `py_compile` and the full `unittest` suite (`heal_run_tests`). If verification fails, it attempts repair or automatically rolls back modified files without restarting; when edits succeed and all tests pass (`auto_restart=True`), `gui.schedule_restart(...)` displays a restart notice, shuts down the assistant/UI cleanly, and relaunches Mave via `self_heal.restart_process(...)`.

## Project Structure

- `main.py` – Thin entrypoint wiring settings, access control, coding bridge, dev memory, self-heal callbacks, GUI, and assistant
- `gui.py` – Cross-platform Tkinter interface (Assistant Mode + Antigravity-style Developer Mode, `SpeakingVisualizer`, animated Dev voice meter, global PTT shortcut bindings, `OptionsDialog`, thread-safe permission prompt, and `schedule_restart`)
- `voice_assistant.py` – Gemini Live session, VAD/PTT, barge-in, Assistant/Developer mode switching, runtime reload, and async tool loop (`VoiceAssistant`)
- `self_heal.py` – Isolated self-healing harness (`debug_memory.json`, `.bak` backups + rollback, `py_compile` + `unittest` verification gate, and cross-platform `restart_process`)
- `settings_store.py` – Atomic `.env` persistence (`0600` on POSIX), live `config` sync, and Gemini model discovery
- `access_control.py` – Thread-safe 3-tier access control (`restricted`, `with_permission`, `full_control`)
- `coding_agent.py` – Multi-turn coding model delegation bridge (`ask_coding_model`, `run_dev_chat_turn`, effort-based `ThinkingConfig`, `reset_coding_session`)
- `dev_memory.py` – Isolated Developer Mode store (`dev_memory.json`, `dev_conversations.json`) for projects, developer notes, and project-scoped coding conversations
- `audio.py` – Low-latency `sounddevice` input/output streams with live RMS metering
- `config.py` – API keys, model/voice/effort/PTT shortcut catalogs, access/workspace/UI defaults, and `SYSTEM_PROMPT`
- `tools_registry.py` – Gemini tool schemas (`ALL_TOOLS`, `get_tools_for_mode`) and mode-aware dispatch (`handle_tool_call`)
- `memory.py` – Assistant Mode long-term facts (`memory.json`) and searchable conversation history (`conversations.jsonl`)
- `tools_files.py`, `tools_schedule.py`, `tools_web.py`, `tools_spotify.py`, `tools_system.py` – Tool implementations (including `tools_files.list_project_tree`)
