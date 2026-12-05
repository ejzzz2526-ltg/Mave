from contextlib import contextmanager
import os
import platform
import re
import shutil
import subprocess

import access_control

try:
    import psutil
except ImportError:
    psutil = None

# Strict allowlist for generic app names passed to open_app (no shell metacharacters,
# path separators, or arbitrary URI schemes).
_SAFE_APP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9 ._+-]{0,63}$")
_SAFE_DESKTOP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# Common app name -> launch executable/alias on Windows.
APP_ALIASES = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "explorer": "explorer",
    "file explorer": "explorer",
    "files": "explorer",
    "word": "winword",
    "microsoft word": "winword",
    "excel": "excel",
    "microsoft excel": "excel",
    "powerpoint": "powerpnt",
    "discord": "discord",
    "vs code": "code",
    "visual studio code": "code",
    "code": "code",
    "task manager": "taskmgr",
    "control panel": "control",
    "paint": "mspaint",
    "cmd": "cmd",
    "command prompt": "cmd",
    "powershell": "powershell",
    "terminal": "wt",
    "windows terminal": "wt",
}

# Candidate executable / desktop names on Linux.
LINUX_APP_ALIASES = {
    "chrome": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
    "google chrome": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
    "edge": ["microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta"],
    "microsoft edge": ["microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta"],
    "firefox": ["firefox", "firefox-esr"],
    "notepad": ["gedit", "gnome-text-editor", "kate", "mousepad", "xed", "pluma"],
    "text editor": ["gedit", "gnome-text-editor", "kate", "mousepad", "xed", "pluma"],
    "calculator": ["gnome-calculator", "kcalc", "galculator", "qalculate-gtk", "xcalc"],
    "calc": ["gnome-calculator", "kcalc", "galculator", "qalculate-gtk", "xcalc"],
    "explorer": ["nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "caja"],
    "file explorer": ["nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "caja"],
    "files": ["nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "caja"],
    "discord": ["discord"],
    "vs code": ["code"],
    "visual studio code": ["code"],
    "code": ["code"],
    "spotify": ["spotify"],
    "terminal": ["gnome-terminal", "konsole", "xfce4-terminal", "kitty", "alacritty", "x-terminal-emulator"],
    "settings": ["gnome-control-center", "systemsettings", "xfce4-settings-manager"],
}

# Explicit allowlist of URI protocols that may be opened safely.
URI_PROTOCOLS = {
    "spotify": "spotify:",
}

WINDOWS_URI_PROTOCOLS = {
    "spotify": "spotify:",
    "settings": "ms-settings:",
}

# Hardcoded fallback install paths for Windows apps that commonly aren't on PATH.
KNOWN_APP_PATHS = {
    "spotify": [r"%APPDATA%\Spotify\Spotify.exe"],
    "vs code": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"],
    "visual studio code": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"],
    "code": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"],
    "discord": [r"%LOCALAPPDATA%\Discord\Update.exe"],
}

# Friendly app names -> exact process executable stems for close_app (no substring matching).
_CLOSE_APP_ALIASES = {
    "google chrome": {"chrome", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"},
    "chrome": {"chrome", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"},
    "microsoft edge": {"msedge", "microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta"},
    "edge": {"msedge", "microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta"},
    "firefox": {"firefox", "firefox-esr"},
    "notepad": {"notepad", "gedit", "gnome-text-editor", "kate", "mousepad", "xed", "pluma"},
    "text editor": {"notepad", "gedit", "gnome-text-editor", "kate", "mousepad", "xed", "pluma"},
    "vs code": {"code"},
    "visual studio code": {"code"},
    "microsoft word": {"winword"},
    "word": {"winword"},
    "microsoft excel": {"excel"},
    "excel": {"excel"},
    "powerpoint": {"powerpnt"},
    "calculator": {"calc", "calculatorapp", "gnome-calculator", "kcalc", "galculator", "qalculate-gtk", "xcalc"},
    "calc": {"calc", "calculatorapp", "gnome-calculator", "kcalc", "galculator", "qalculate-gtk", "xcalc"},
    "file explorer": {"explorer", "nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "caja"},
    "files": {"explorer", "nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "caja"},
    "task manager": {"taskmgr"},
    "paint": {"mspaint"},
}

# Critical OS / session processes that close_app must never terminate.
_PROTECTED_PROCESS_NAMES = {
    "system",
    "system idle process",
    "idle",
    "registry",
    "memory compression",
    "smss",
    "csrss",
    "wininit",
    "services",
    "lsass",
    "svchost",
    "winlogon",
    "dwm",
    "fontdrvhost",
    "sihost",
    "ctfmon",
    "taskhostw",
    "runtimebroker",
    "audiodg",
    "spoolsv",
    "searchindexer",
    "securityhealthservice",
    "msmpeng",
    "explorer",
    "init",
    "systemd",
    "kthreadd",
    "dbus-daemon",
    "xorg",
    "xwayland",
    "wayland",
    "gdm",
    "gdm3",
    "sddm",
    "lightdm",
    "pipewire",
    "wireplumber",
    "pulseaudio",
    "sshd",
    "login",
}

_LINUX_DESKTOP_DIRS = (
    os.path.expanduser("~/.local/share/applications"),
    "/usr/local/share/applications",
    "/usr/share/applications",
)


def _is_valid_app_name(name_key):
    if not name_key or ".." in name_key:
        return False
    if (
        name_key in APP_ALIASES
        or name_key in LINUX_APP_ALIASES
        or name_key in URI_PROTOCOLS
        or name_key in WINDOWS_URI_PROTOCOLS
        or name_key in KNOWN_APP_PATHS
    ):
        return True
    return bool(_SAFE_APP_NAME_RE.fullmatch(name_key))


def _find_windows_app_path(exe_name):
    """Look up an application executable in Windows' 'App Paths' registry keys."""
    if platform.system() != "Windows":
        return None
    try:
        import winreg
    except ImportError:
        return None

    exe_key = exe_name if exe_name.lower().endswith(".exe") else f"{exe_name}.exe"
    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_key}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "")
                if isinstance(value, str):
                    candidate = os.path.expandvars(value.strip().strip('"'))
                    if candidate and os.path.isfile(candidate):
                        return candidate
        except OSError:
            continue
    return None


def _spawn_detached(args):
    """Start a process using argument-list Popen (never shell=True)."""
    if platform.system() == "Windows":
        return subprocess.Popen(args, shell=False)
    return subprocess.Popen(
        args,
        shell=False,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _open_app_windows(raw_name, name_key):
    if name_key in WINDOWS_URI_PROTOCOLS and hasattr(os, "startfile"):
        uri = WINDOWS_URI_PROTOCOLS[name_key]
        try:
            os.startfile(uri)
            return f"Opening {raw_name}."
        except OSError as e:
            print(f"[system] URI protocol launch failed for '{raw_name}': {e}", flush=True)

    for path_template in KNOWN_APP_PATHS.get(name_key, []):
        path = os.path.expandvars(path_template)
        if os.path.isfile(path):
            try:
                _spawn_detached([path])
                return f"Opening {raw_name}."
            except OSError as e:
                print(f"[system] direct path launch failed for '{raw_name}': {e}", flush=True)

    candidate = APP_ALIASES.get(name_key, name_key)
    if not _SAFE_APP_NAME_RE.fullmatch(candidate):
        return f"Invalid application name '{raw_name}'."

    resolved = shutil.which(candidate) or _find_windows_app_path(candidate)
    if resolved:
        try:
            _spawn_detached([resolved])
            return f"Opening {raw_name}."
        except OSError as e:
            return f"Couldn't open {raw_name}: {e}"

    return f"Couldn't find an installed application named '{raw_name}'."


def _find_linux_desktop_id(candidates):
    for candidate in candidates:
        clean = candidate.lower().strip()
        if not _SAFE_DESKTOP_ID_RE.fullmatch(clean):
            continue
        desktop_filename = clean if clean.endswith(".desktop") else f"{clean}.desktop"
        for app_dir in _LINUX_DESKTOP_DIRS:
            if os.path.isfile(os.path.join(app_dir, desktop_filename)):
                return desktop_filename
    return None


def _open_app_linux(raw_name, name_key):
    candidates = list(LINUX_APP_ALIASES.get(name_key, []))
    if not candidates:
        hyphenated = name_key.replace(" ", "-")
        candidates = [name_key] if hyphenated == name_key else [name_key, hyphenated]

    for candidate in candidates:
        if not _SAFE_APP_NAME_RE.fullmatch(candidate):
            continue
        resolved = shutil.which(candidate)
        if resolved:
            try:
                _spawn_detached([resolved])
                return f"Opening {raw_name}."
            except OSError as e:
                print(f"[system] executable launch failed for '{candidate}': {e}", flush=True)

    gtk_launch = shutil.which("gtk-launch")
    if gtk_launch:
        desktop_id = _find_linux_desktop_id(candidates)
        if desktop_id:
            try:
                _spawn_detached([gtk_launch, desktop_id])
                return f"Opening {raw_name}."
            except OSError as e:
                print(f"[system] gtk-launch failed for '{desktop_id}': {e}", flush=True)

    if name_key in URI_PROTOCOLS:
        xdg_open = shutil.which("xdg-open")
        if xdg_open:
            try:
                _spawn_detached([xdg_open, URI_PROTOCOLS[name_key]])
                return f"Opening {raw_name}."
            except OSError as e:
                print(f"[system] xdg-open failed for '{raw_name}': {e}", flush=True)

    return f"Couldn't find an installed application named '{raw_name}'."


def open_app(name):
    if name is None or isinstance(name, bool):
        raw_name = ""
    elif not isinstance(name, str):
        raw_name = str(name).strip()
    else:
        raw_name = name.strip()
    if not raw_name:
        return "No app name given."

    name_key = raw_name.lower()
    if not _is_valid_app_name(name_key):
        return f"Invalid application name '{raw_name}'."

    allowed, reason = access_control.authorize(
        "open_app",
        f"Open application '{raw_name}'",
        f"Launch application: {raw_name}",
    )
    if not allowed:
        return reason

    system = platform.system()
    if system == "Windows":
        return _open_app_windows(raw_name, name_key)
    if system == "Linux":
        return _open_app_linux(raw_name, name_key)

    candidate = APP_ALIASES.get(name_key, name_key)
    resolved = shutil.which(candidate) if _SAFE_APP_NAME_RE.fullmatch(candidate) else None
    if resolved:
        try:
            _spawn_detached([resolved])
            return f"Opening {raw_name}."
        except OSError as e:
            return f"Couldn't open {raw_name}: {e}"
    return f"Couldn't find an installed application named '{raw_name}'."


def _get_protected_pids():
    self_pid = os.getpid()
    protected = {self_pid}
    if psutil is not None:
        try:
            for parent in psutil.Process(self_pid).parents():
                protected.add(parent.pid)
        except (psutil.Error, OSError):
            pass
    return protected


def _process_name_forms(proc_info):
    forms = set()
    exe_raw = proc_info.get("exe") or ""
    exe_base = re.split(r"[\\/]", exe_raw)[-1] if exe_raw else ""
    for raw in (proc_info.get("name"), exe_base):
        val = (raw or "").strip().lower()
        if not val:
            continue
        forms.add(val)
        if val.endswith(".exe"):
            forms.add(val[:-4])
    return forms


def close_app(name):
    """Close running processes matching `name` by exact executable/process name.

    Never terminates Mave's own PID, ancestor PIDs, or critical OS processes.
    Attempts graceful terminate() before falling back to force kill().
    """
    if psutil is None:
        return "Closing apps isn't set up yet - the 'psutil' package needs to be installed (pip install psutil)."

    if name is None or isinstance(name, bool):
        raw_name = ""
    elif not isinstance(name, str):
        raw_name = str(name).strip()
    else:
        raw_name = name.strip()
    if not raw_name:
        return "No app name given."

    target_key = raw_name.lower()
    if target_key in _CLOSE_APP_ALIASES:
        target_names = set(_CLOSE_APP_ALIASES[target_key])
    else:
        stem = target_key[:-4] if target_key.endswith(".exe") else target_key
        target_names = {target_key, stem}

    protected_pids = _get_protected_pids()
    matched_procs = []
    skipped_self = False
    skipped_protected = set()

    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            forms = _process_name_forms(proc.info)
            if not (forms & target_names):
                continue
            if forms & _PROTECTED_PROCESS_NAMES:
                skipped_protected.add(proc.info.get("name") or raw_name)
                continue
            if proc.info.get("pid") in protected_pids:
                skipped_self = True
                continue
            matched_procs.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not matched_procs:
        if skipped_protected:
            return f"Refused to close protected system process: {', '.join(sorted(skipped_protected))}."
        if target_names & _PROTECTED_PROCESS_NAMES:
            return f"Refused to close protected system process: {raw_name}."
        if skipped_self:
            return "Refused to close Mave's own process or parent session."
        if access_control.get_access_mode() == "restricted":
            allowed, reason = access_control.authorize(
                "close_app",
                f"Close application '{raw_name}'",
                f"Terminate processes matching '{raw_name}'.",
            )
            if not allowed:
                return reason
        return f"Couldn't find a running app matching '{raw_name}'."

    proc_details = ", ".join(
        f"{proc.info.get('name') or raw_name} (PID {proc.info.get('pid')})"
        for proc in matched_procs
    )
    allowed, reason = access_control.authorize(
        "close_app",
        f"Close application '{raw_name}'",
        f"Processes to terminate: {proc_details}",
    )
    if not allowed:
        return reason

    terminated = []
    closed_names = set()
    for proc in matched_procs:
        try:
            pname = proc.info.get("name") or raw_name
            proc.terminate()
            terminated.append(proc)
            closed_names.add(pname)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not terminated:
        return f"Couldn't close '{raw_name}' (permission denied or process already exited)."

    _, alive = psutil.wait_procs(terminated, timeout=2.0)
    force_killed = False
    if alive:
        for proc in alive:
            try:
                proc.kill()
                force_killed = True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        psutil.wait_procs(alive, timeout=1.0)

    note = " (force-killed unresponsive process)" if force_killed else ""
    return f"Closed: {', '.join(sorted(closed_names))}.{note}"


def _co_initialize_thread():
    """Initialize COM on the current thread; return True if CoUninitialize is needed."""
    import comtypes

    try:
        comtypes.CoInitialize()
        return True
    except OSError as e:
        # RPC_E_CHANGED_MODE (-2147417850): COM already initialized with another mode.
        if getattr(e, "winerror", None) == -2147417850:
            return False
        raise


@contextmanager
def _windows_com_context():
    """Ensure COM is initialized on worker threads (e.g. asyncio.to_thread) and
    cleaned up after COM operations finish."""
    import comtypes

    initialized = _co_initialize_thread()
    try:
        yield
    finally:
        if initialized:
            comtypes.CoUninitialize()


def _get_volume_interface():
    import comtypes
    from ctypes import cast, POINTER
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    try:
        devices = AudioUtilities.GetSpeakers()
    except OSError as e:
        # CO_E_NOTINITIALIZED (-2147221008) when called directly outside _windows_com_context.
        if getattr(e, "winerror", None) == -2147221008:
            comtypes.CoInitialize()
            devices = AudioUtilities.GetSpeakers()
        else:
            raise
    if devices is None:
        raise RuntimeError("No active audio output device found.")
    if hasattr(devices, "EndpointVolume"):
        if devices.EndpointVolume is None:
            raise RuntimeError("No active audio output device found.")
        return devices.EndpointVolume
    interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(interface, POINTER(IAudioEndpointVolume))


def _run_linux_audio_command(commands):
    """Try Linux audio CLI backends in order without shell=True."""
    errors = []
    found_any = False
    for tool_name, args in commands:
        exe = shutil.which(tool_name)
        if not exe:
            continue
        found_any = True
        try:
            subprocess.run(
                [exe, *args],
                shell=False,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            return True, tool_name
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or e.stdout or "").strip()
            errors.append(f"{tool_name}: {detail}" if detail else f"{tool_name}: {e}")
        except (subprocess.SubprocessError, OSError) as e:
            errors.append(f"{tool_name}: {e}")
    if not found_any:
        return False, "No supported Linux audio tool found (tried wpctl, pactl, amixer)."
    return False, "; ".join(errors)


def _parse_mute_flag(muted):
    """Normalize boolean/string/int mute input; return None if invalid."""
    if isinstance(muted, bool):
        return muted
    if isinstance(muted, int):
        if muted in (0, 1):
            return bool(muted)
        return None
    if isinstance(muted, str):
        cleaned = muted.strip().lower()
        if cleaned in ("true", "1", "yes", "on", "mute", "muted"):
            return True
        if cleaned in ("false", "0", "no", "off", "unmute", "unmuted"):
            return False
        return None
    return None


def set_system_volume(percent):
    if isinstance(percent, bool):
        return f"Invalid volume percentage: {percent!r}."
    try:
        percent = max(0, min(100, int(percent)))
    except (TypeError, ValueError, OverflowError):
        return f"Invalid volume percentage: {percent!r}."

    allowed, reason = access_control.authorize(
        "set_system_volume",
        f"Set system volume to {percent}%",
        f"Change computer overall volume to {percent}%.",
    )
    if not allowed:
        return reason

    system = platform.system()
    if system == "Windows":
        try:
            with _windows_com_context():
                volume = _get_volume_interface()
                volume.SetMasterVolumeLevelScalar(percent / 100.0, None)
            return f"System volume set to {percent}%."
        except ImportError:
            return "System volume control isn't set up yet - the 'pycaw' and 'comtypes' packages need to be installed (pip install pycaw comtypes)."
        except Exception as e:
            return f"Couldn't set volume: {e}"

    if system == "Linux":
        scalar = f"{percent / 100.0:.2f}"
        ok, detail = _run_linux_audio_command([
            ("wpctl", ["set-volume", "@DEFAULT_AUDIO_SINK@", scalar]),
            ("pactl", ["set-sink-volume", "@DEFAULT_SINK@", f"{percent}%"]),
            ("amixer", ["-q", "sset", "Master", f"{percent}%"]),
            ("amixer", ["-q", "sset", "PCM", f"{percent}%"]),
        ])
        if ok:
            return f"System volume set to {percent}%."
        return f"Couldn't set volume: {detail}"

    return f"System volume control isn't supported on {system}."


def set_system_mute(muted):
    muted_bool = _parse_mute_flag(muted)
    if muted_bool is None:
        return f"Invalid mute state: {muted!r}. Expected true or false."
    allowed, reason = access_control.authorize(
        "set_system_mute",
        "Mute system audio" if muted_bool else "Unmute system audio",
        f"Set computer overall audio mute state to {muted_bool}.",
    )
    if not allowed:
        return reason

    system = platform.system()
    if system == "Windows":
        try:
            with _windows_com_context():
                volume = _get_volume_interface()
                volume.SetMute(1 if muted_bool else 0, None)
            return "System audio muted." if muted_bool else "System audio unmuted."
        except ImportError:
            return "System volume control isn't set up yet - the 'pycaw' and 'comtypes' packages need to be installed (pip install pycaw comtypes)."
        except Exception as e:
            return f"Couldn't change mute state: {e}"

    if system == "Linux":
        flag = "1" if muted_bool else "0"
        alsa_arg = "mute" if muted_bool else "unmute"
        ok, detail = _run_linux_audio_command([
            ("wpctl", ["set-mute", "@DEFAULT_AUDIO_SINK@", flag]),
            ("pactl", ["set-sink-mute", "@DEFAULT_SINK@", flag]),
            ("amixer", ["-q", "sset", "Master", alsa_arg]),
            ("amixer", ["-q", "sset", "PCM", alsa_arg]),
        ])
        if ok:
            return "System audio muted." if muted_bool else "System audio unmuted."
        return f"Couldn't change mute state: {detail}"

    return f"System mute control isn't supported on {system}."


def _get_disk_root():
    if platform.system() == "Windows":
        home = os.path.abspath(os.path.expanduser("~"))
        drive, _ = os.path.splitdrive(home)
        return f"{drive}{os.sep}" if drive else home
    return "/"


def system_status():
    allowed, reason = access_control.authorize(
        "system_status",
        "Read system status",
        "Check battery, disk space, CPU, and memory usage.",
    )
    if not allowed:
        return reason
    if psutil is None:
        return "System status isn't set up yet - the 'psutil' package needs to be installed (pip install psutil)."
    lines = []
    try:
        battery = psutil.sensors_battery()
        if battery is not None and battery.percent is not None:
            if battery.power_plugged is None:
                lines.append(f"Battery: {battery.percent:.0f}%")
            else:
                plugged = "plugged in" if battery.power_plugged else "on battery"
                lines.append(f"Battery: {battery.percent:.0f}% ({plugged})")
    except Exception:
        pass
    try:
        disk = psutil.disk_usage(_get_disk_root())
        lines.append(f"Disk: {disk.free / (1024**3):.1f} GB free of {disk.total / (1024**3):.1f} GB")
    except Exception:
        pass
    try:
        lines.append(f"CPU usage: {psutil.cpu_percent(interval=0.3):.0f}%")
    except Exception:
        pass
    try:
        mem = psutil.virtual_memory()
        lines.append(f"Memory usage: {mem.percent:.0f}%")
    except Exception:
        pass
    return "\n".join(lines) if lines else "Couldn't get system status."
