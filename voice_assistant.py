"""VoiceAssistant engine managing Gemini Live sessions, VAD/PTT, tools, and audio."""

import asyncio
import collections
import os
import threading
import time
import traceback
from datetime import datetime

import numpy as np
from google import genai
from google.genai import types

import access_control
import coding_agent
import config
import dev_memory
from audio import (
    AudioRecorder,
    AudioPlayer,
    generate_chime,
    list_input_devices as audio_list_input_devices,
)
import memory
import tools_schedule
from tools_registry import (
    ALL_TOOLS,
    ASSISTANT_MEMORY_TOOL_NAMES,
    get_tools_for_mode,
    handle_tool_call,
    normalize_operation_mode,
)

_DEFAULT_LIVE_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
_DEFAULT_VOICE_NAME = "Pulcherrima"
_MISSING = object()


def _normalize_input_device(value):
    """Normalize persisted/runtime audio device identifiers to int, str, or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or cleaned.lower() in ("none", "default", "system default"):
            return None
        try:
            return int(cleaned)
        except ValueError:
            return cleaned
    return value


def _coerce_bool(value, default: bool = False) -> bool:
    """Parse boolean config/env values consistently."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _normalize_ptt_shortcut(value, default: str = "F8") -> str:
    """Normalize a Push-to-Talk shortcut string (preserving '' when cleared)."""
    norm_fn = getattr(config, "_normalize_ptt_shortcut", None)
    if callable(norm_fn):
        return str(norm_fn(value, default=default))
    if value is None or isinstance(value, bool):
        return default
    text = str(value).replace("\r", "").replace("\n", "").strip()
    if not text or text.lower() in ("none", "disabled", "off", "clear"):
        return ""
    return text


def _is_auth_error(exc: Exception) -> bool:
    """Return True if an exception indicates a missing or invalid Gemini API key."""
    if exc is None:
        return False
    code = getattr(exc, "code", None)
    status_code = getattr(exc, "status_code", None)
    resp = getattr(exc, "response", None)
    resp_status = getattr(resp, "status_code", None) if resp is not None else None
    status = str(getattr(exc, "status", "") or "").upper()
    msg = " ".join(
        str(part)
        for part in (
            exc,
            getattr(exc, "message", ""),
            getattr(exc, "reason", ""),
            getattr(exc, "details", ""),
        )
        if part
    ).lower()

    if code in (401, 403) or status_code in (401, 403) or resp_status in (401, 403):
        return True
    if status in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
        return True

    auth_markers = (
        "api_key_invalid",
        "api key not valid",
        "api key is invalid",
        "invalid api key",
        "missing api key",
        "api key must be set",
        "unauthenticated",
        "unauthorized",
        "permission_denied",
        "permission denied",
        "401 unauthorized",
        "403 forbidden",
        "http 401",
        "http 403",
        "status code 401",
        "status code 403",
    )
    if any(marker in msg for marker in auth_markers):
        return True
    if code == 1008 and any(
        tok in msg for tok in ("api key", "auth", "unauthenticated", "invalid")
    ):
        return True
    return False


class VoiceAssistant:
    """Coordinates audio I/O, turn detection, tool execution, and Gemini Live sessions."""

    def __init__(self, gui):
        self.gui = gui
        self.api_key = self._read_api_key()
        self.live_model = self._read_live_model()
        self.voice_name = self._read_voice_name()
        self.operation_mode = self._read_operation_mode()
        self.coding_model = self._read_coding_model()
        self.coding_effort = self._read_coding_effort()
        self.input_device = _normalize_input_device(
            self._read_config_attr("INPUT_DEVICE", "MAVE_INPUT_DEVICE", default=None)
        )
        self.recorder = AudioRecorder(device=self.input_device)
        self.player = AudioPlayer(samplerate=self._output_sample_rate())
        self.loop = None
        self._thread = None
        self.client = None
        self._client_api_key = ""

        # Shutdown, credentials, and reconnect coordination
        self._shutting_down = False
        self._stop_event = None
        self._credentials_event = None
        self._backoff_wake_event = None
        self._reconnect_event = None
        self._session_ready_event = None
        self._go_away_pending = False
        self._auth_error_active = False
        self._auth_error_key = None

        # Voice activity detection (VAD) parameters
        self.noise_floor = 100.0
        self.speech_threshold = max(
            200.0, self.noise_floor * self._speech_threshold_multiplier()
        )
        self.is_speaking = False
        self.speech_frame_count = 0
        self.silence_frame_count = 0
        self.SPEECH_FRAMES_TO_START = 3
        self.SILENCE_FRAMES_TO_STOP = 10  # ~0.64s of silence at 1024/16kHz
        self.PREROLL_FRAMES = 4
        self._preroll = collections.deque(maxlen=self.PREROLL_FRAMES)
        self.turn_start_time = 0.0
        self.MIN_TURN_DURATION = 0.5

        # Echo suppression and optional hands-free barge-in
        self.ai_is_speaking = False
        self._server_turn_complete = False
        self.last_ai_audio_time = 0.0
        self.ECHO_SUPPRESS_GRACE_PERIOD = 0.35
        self.barge_in_enabled = _coerce_bool(
            self._read_config_attr("BARGE_IN", "MAVE_BARGE_IN", default=False),
            False,
        )
        self.BARGE_IN_MULTIPLIER = 1.6
        self.MIN_BARGE_IN_RMS = 700.0

        # Push-to-talk (PTT) state
        self.ptt_mode = _coerce_bool(
            self._read_config_attr("PTT_MODE", "MAVE_PTT_MODE", default=False),
            False,
        )
        self.ptt_shortcut = self._read_ptt_shortcut()
        self.ptt_active = False

        # Turn management
        self.is_turn_active = False
        self.MAX_TURN_DURATION = 25.0
        self.MAX_PTT_TURN_DURATION = 60.0
        self.current_session = None
        self.turn_ended_time = None
        self.MAX_RESPONSE_WAIT = 20.0

        # Manual mic mute
        self.mic_muted = False

        # Session resumption & rolling verbatim log (used on reconnects)
        self.session_handle = None
        self.current_user_transcript = ""
        self.current_ai_transcript = ""
        self._user_transcript_displayed = False
        self.recent_exchanges = []
        self.MAX_RECENT_EXCHANGES = 6

        # Async tool call tracking
        self._tool_tasks = set()
        self._cancelled_tool_ids = set()
        self._dev_turn_logged_by_coding_tool = False

        # Reminder audio chime
        self.reminder_audio_enabled = _coerce_bool(
            self._read_config_attr("REMINDER_AUDIO", "MAVE_REMINDER_AUDIO", default=True),
            True,
        )
        self._reminder_chime = generate_chime(self._output_sample_rate())

    def _read_config_attr(self, *names, default=None):
        for name in names:
            if hasattr(config, name):
                val = getattr(config, name)
                if val is not None:
                    return val
        return default

    def _read_api_key(self) -> str:
        return str(getattr(config, "GEMINI_API_KEY", "") or "").strip()

    def _read_live_model(self) -> str:
        val = getattr(config, "GEMINI_LIVE_MODEL", None) or getattr(
            config, "MAVE_LIVE_MODEL", None
        )
        cleaned = str(val or "").strip()
        return cleaned or _DEFAULT_LIVE_MODEL

    def _read_voice_name(self) -> str:
        val = getattr(config, "GEMINI_VOICE_NAME", None) or getattr(
            config, "MAVE_VOICE_NAME", None
        )
        cleaned = str(val or "").strip()
        return cleaned or _DEFAULT_VOICE_NAME

    def _read_operation_mode(self) -> str:
        val = getattr(config, "UI_MODE", None) or getattr(config, "MAVE_UI_MODE", None)
        return normalize_operation_mode(val)

    def _read_coding_model(self) -> str:
        val = getattr(config, "GEMINI_CODING_MODEL", None) or getattr(
            config, "MAVE_CODING_MODEL", None
        )
        cleaned = str(val or "").strip()
        return cleaned or getattr(coding_agent, "DEFAULT_CODING_MODEL", "gemini-2.5-pro")

    def _read_coding_effort(self) -> str:
        return coding_agent.get_coding_effort()

    def _read_ptt_shortcut(self) -> str:
        default_key = str(getattr(config, "DEFAULT_PTT_SHORTCUT", "F8") or "F8")
        val = self._read_config_attr("PTT_SHORTCUT", "MAVE_PTT_SHORTCUT", default=default_key)
        return _normalize_ptt_shortcut(val, default=default_key)

    def _read_workspace_dir(self) -> str:
        try:
            active_proj = dev_memory.get_active_project()
            if active_proj:
                return active_proj
        except Exception:
            pass
        val = getattr(config, "CODING_WORKSPACE_DIR", None) or getattr(
            config, "MAVE_WORKSPACE_DIR", None
        )
        cleaned = str(val or "").strip()
        return cleaned or ""

    def _sample_rate(self) -> int:
        return int(getattr(config, "SAMPLE_RATE", 16000) or 16000)

    def _output_sample_rate(self) -> int:
        return int(getattr(config, "OUTPUT_SAMPLE_RATE", 24000) or 24000)

    def _speech_threshold_multiplier(self) -> float:
        return float(getattr(config, "SPEECH_THRESHOLD_MULTIPLIER", 3.0) or 3.0)

    def _system_prompt(self) -> str:
        return str(getattr(config, "SYSTEM_PROMPT", "") or "")

    def _is_debug(self) -> bool:
        return bool(getattr(config, "DEBUG", False))

    def _idle_status(self) -> str:
        if not (self.api_key or self._read_api_key()):
            return "⚠️ Set GEMINI_API_KEY in Options"
        if self._auth_error_active:
            return "⚠️ Invalid GEMINI_API_KEY - check Options -> API Keys"
        if self.mic_muted:
            return "🔇 Muted"
        if self.ptt_mode:
            return "🎙️ Hold PTT to talk"
        return "🎤 Listening"

    def _schedule_coro(self, coro):
        """Schedule a coroutine onto the assistant event loop safely."""
        if self.loop is not None and not self.loop.is_closed() and not self._shutting_down:
            return asyncio.run_coroutine_threadsafe(coro, self.loop)
        coro.close()
        return None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._shutting_down = False
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        finally:
            try:
                pending = asyncio.all_tasks(self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception:
                pass
            finally:
                if not self.loop.is_closed():
                    self.loop.close()

    def shutdown(self):
        """Cleanly stop audio streams, live session, and background event loop."""
        if self._shutting_down:
            return
        self._shutting_down = True

        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(), loop)
                fut.result(timeout=2.0)
            except Exception:
                pass

        if self._thread is not None and self._thread.is_alive():
            if threading.current_thread() is not self._thread:
                self._thread.join(timeout=2.0)

        self.recorder.stop()
        self.player.stop()

    async def _shutdown_async(self):
        if self._stop_event is not None:
            self._stop_event.set()
        if self._credentials_event is not None:
            self._credentials_event.set()
        if self._backoff_wake_event is not None:
            self._backoff_wake_event.set()
        if self._reconnect_event is not None:
            self._reconnect_event.set()
        if self.current_session is not None:
            try:
                await self.current_session.close()
            except Exception:
                pass

    def toggle_mic(self):
        self._schedule_coro(self._toggle_mic_async())

    async def _toggle_mic_async(self):
        self.mic_muted = not self.mic_muted
        print(f"[mic] muted={self.mic_muted}", flush=True)
        if self.mic_muted:
            self.ptt_active = False
            self.speech_frame_count = 0
            self._preroll.clear()
            if self.is_turn_active and self.current_session is not None:
                self.is_turn_active = False
                self.silence_frame_count = 0
                try:
                    await self.current_session.send_realtime_input(
                        activity_end=types.ActivityEnd()
                    )
                    print("[turn] activity_end sent (mic muted mid-turn)", flush=True)
                    self.turn_ended_time = time.time()
                except Exception as e:
                    print(f"[mic] failed to send activity_end on mute: {e}", flush=True)
                    self._force_reconnect("activity_end failed during mute")
        else:
            self.recorder.clear()
        self.gui.update_status(self._idle_status())
        self.gui.update_mic_button(self.mic_muted)

    def send_text_message(self, text: str):
        """Send a typed message directly into the active Gemini Live session."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._schedule_coro(self._send_text_async(cleaned))

    async def _send_text_async(self, text: str):
        if not (self.api_key or self._read_api_key()):
            self.gui.update_status("⚠️ Set GEMINI_API_KEY in Options")
            return
        if self._auth_error_active:
            self.gui.update_status("⚠️ Invalid GEMINI_API_KEY - check Options -> API Keys")
            return

        if self.current_session is None and self._session_ready_event is not None:
            try:
                await asyncio.wait_for(self._session_ready_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

        session = self.current_session
        if session is None:
            self.gui.update_status("⚠️ Not connected yet")
            return

        if self.ai_is_speaking or self.player.is_playing():
            self.player.clear()
            self.ai_is_speaking = False

        if self.is_turn_active:
            self.is_turn_active = False
            self.silence_frame_count = 0
            try:
                await session.send_realtime_input(activity_end=types.ActivityEnd())
            except Exception:
                pass

        self.gui.add_transcript("You", text)
        self.current_user_transcript = text
        self.current_ai_transcript = ""
        self._user_transcript_displayed = True
        self.gui.update_status("⏳ Mave is thinking...")

        try:
            await session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=text)]),
                turn_complete=True,
            )
            self.turn_ended_time = time.time()
        except Exception as e:
            print(f"[text] failed to send text message: {e}", flush=True)
            self._force_reconnect("send_client_content failed")

    def set_voice(self, voice_name: str):
        """Change the Gemini Live voice at runtime and reconnect with history preserved."""
        cleaned = (voice_name or "").strip()
        if not cleaned or cleaned == self.voice_name:
            return
        if self.loop is None or self.loop.is_closed():
            self.voice_name = cleaned
            self.session_handle = None
            return
        return self._schedule_coro(self._set_voice_async(cleaned))

    async def _set_voice_async(self, voice_name: str):
        if voice_name == self.voice_name:
            return
        self.voice_name = voice_name
        self.session_handle = None
        print(f"[voice] switching to {voice_name}", flush=True)
        self.gui.update_status(f"🔊 Voice: {voice_name}")
        self._force_reconnect(f"voice changed to {voice_name}")

    def set_live_model(self, model_name: str):
        """Change the Gemini Live model at runtime and reconnect with history preserved."""
        cleaned = (model_name or "").strip()
        if not cleaned or cleaned == self.live_model:
            return
        if self.loop is None or self.loop.is_closed():
            self.live_model = cleaned
            self.session_handle = None
            return
        return self._schedule_coro(self._set_live_model_async(cleaned))

    async def _set_live_model_async(self, model_name: str):
        if model_name == self.live_model:
            return
        self.live_model = model_name
        self.session_handle = None
        self._auth_error_active = False
        print(f"[model] switching live model to {model_name}", flush=True)
        self.gui.update_status(f"⏳ Model: {model_name}")
        if self._credentials_event is not None and (self.api_key or self._read_api_key()):
            self._credentials_event.set()
        if self._backoff_wake_event is not None:
            self._backoff_wake_event.set()
        self._force_reconnect(f"live model changed to {model_name}")

    def set_operation_mode(self, mode: str):
        """Switch between 'assistant' and 'developer' operation modes."""
        if not isinstance(mode, str):
            raise ValueError(f"Invalid operation mode: {mode!r}. Expected 'assistant' or 'developer'.")
        cleaned = mode.strip().lower().replace("-", "_").replace(" ", "_")
        if cleaned in ("assistant", "assistant_mode"):
            normalized = "assistant"
        elif cleaned in ("developer", "dev", "developer_mode", "dev_mode"):
            normalized = "developer"
        else:
            raise ValueError(f"Invalid operation mode: {mode!r}. Expected 'assistant' or 'developer'.")

        if normalized == self.operation_mode:
            coding_agent.set_dev_mode_active(normalized == "developer")
            return
        if self.loop is None or self.loop.is_closed():
            self.operation_mode = normalized
            config.UI_MODE = normalized
            coding_agent.set_dev_mode_active(normalized == "developer")
            self.session_handle = None
            self.recent_exchanges.clear()
            self._dev_turn_logged_by_coding_tool = False
            return
        return self._schedule_coro(self._set_operation_mode_async(normalized))

    async def _set_operation_mode_async(self, normalized: str):
        if normalized == self.operation_mode:
            coding_agent.set_dev_mode_active(normalized == "developer")
            return
        self.operation_mode = normalized
        config.UI_MODE = normalized
        coding_agent.set_dev_mode_active(normalized == "developer")
        self.session_handle = None
        self.recent_exchanges.clear()
        self._dev_turn_logged_by_coding_tool = False
        print(f"[mode] switching operation mode to {normalized}", flush=True)
        if self.current_session is not None:
            self._force_reconnect(f"operation mode changed to {normalized}")

    def get_operation_mode(self) -> str:
        """Return the active operation mode ('assistant' or 'developer')."""
        return self.operation_mode

    def set_coding_model(self, model_name: str):
        """Update the configured coding model at runtime."""
        cleaned = (model_name or "").strip()
        if not cleaned:
            return
        self.coding_model = cleaned
        config.GEMINI_CODING_MODEL = cleaned

    def set_coding_effort(self, effort: str):
        """Update the configured coding reasoning effort ('low', 'medium', 'high')."""
        normalized = coding_agent.set_coding_effort(effort)
        self.coding_effort = normalized

    def get_settings_snapshot(self) -> dict:
        """Return a snapshot of the assistant's live runtime settings."""
        return {
            "voice_name": self.voice_name,
            "live_model": self.live_model,
            "coding_model": self._read_coding_model(),
            "coding_effort": self._read_coding_effort(),
            "operation_mode": self.get_operation_mode(),
            "access_mode": access_control.get_access_mode(),
            "workspace_dir": self._read_workspace_dir(),
            "input_device": self.input_device,
            "ptt_mode": self.ptt_mode,
            "ptt_shortcut": self.ptt_shortcut,
            "barge_in_enabled": self.barge_in_enabled,
            "reminder_audio_enabled": self.reminder_audio_enabled,
            "mic_muted": self.mic_muted,
            "api_key_configured": bool(self.api_key or self._read_api_key()),
            "connected": self.current_session is not None,
            "auth_error": self._auth_error_active,
        }

    def get_audio_levels(self) -> tuple[float, float, str]:
        """Return (input_level, output_level, visual_state) for UI speaking animation."""
        input_level = 0.0 if self.mic_muted else float(self.recorder.get_input_level())
        output_level = float(self.player.get_output_level())
        input_level = min(1.0, max(0.0, input_level))
        output_level = min(1.0, max(0.0, output_level))

        if not (self.api_key or self._read_api_key()) or self._auth_error_active:
            visual_state = "setup"
        elif self.ai_is_speaking or self.player.is_playing():
            visual_state = "speaking"
        elif self.is_turn_active or self.ptt_active:
            visual_state = "user_speaking"
        elif self.turn_ended_time is not None or bool(self._tool_tasks):
            visual_state = "thinking"
        elif self.mic_muted:
            visual_state = "muted"
        elif self.current_session is None:
            visual_state = "setup"
        else:
            visual_state = "listening"
        return input_level, output_level, visual_state

    def _resolve_runtime_settings(self, settings: dict | None = None) -> dict:
        data = settings if isinstance(settings, dict) else {}

        def _pick(keys, config_names, default):
            for key in keys:
                if key in data and data[key] is not None:
                    return data[key]
            for name in config_names:
                if hasattr(config, name):
                    val = getattr(config, name)
                    if val is not None:
                        return val
            return default

        api_key = str(_pick(("GEMINI_API_KEY", "api_key"), ("GEMINI_API_KEY",), "") or "").strip()
        live_model = (
            str(
                _pick(
                    ("GEMINI_LIVE_MODEL", "MAVE_LIVE_MODEL", "live_model"),
                    ("GEMINI_LIVE_MODEL", "MAVE_LIVE_MODEL"),
                    self.live_model or _DEFAULT_LIVE_MODEL,
                )
                or ""
            ).strip()
            or _DEFAULT_LIVE_MODEL
        )
        voice_name = (
            str(
                _pick(
                    ("GEMINI_VOICE_NAME", "MAVE_VOICE_NAME", "voice_name"),
                    ("GEMINI_VOICE_NAME", "MAVE_VOICE_NAME"),
                    self.voice_name or _DEFAULT_VOICE_NAME,
                )
                or ""
            ).strip()
            or _DEFAULT_VOICE_NAME
        )

        raw_device = _MISSING
        for key in ("INPUT_DEVICE", "MAVE_INPUT_DEVICE", "input_device"):
            if key in data:
                raw_device = data[key]
                break
        if raw_device is _MISSING:
            for name in ("INPUT_DEVICE", "MAVE_INPUT_DEVICE"):
                if hasattr(config, name):
                    raw_device = getattr(config, name)
                    break
        if raw_device is _MISSING:
            input_device = self.input_device
        else:
            input_device = _normalize_input_device(raw_device)

        ptt_mode = _coerce_bool(
            _pick(
                ("PTT_MODE", "MAVE_PTT_MODE", "ptt_mode"),
                ("PTT_MODE", "MAVE_PTT_MODE"),
                self.ptt_mode,
            ),
            self.ptt_mode,
        )
        barge_in = _coerce_bool(
            _pick(
                ("BARGE_IN", "MAVE_BARGE_IN", "barge_in_enabled", "barge_in"),
                ("BARGE_IN", "MAVE_BARGE_IN"),
                self.barge_in_enabled,
            ),
            self.barge_in_enabled,
        )
        reminder_audio = _coerce_bool(
            _pick(
                (
                    "REMINDER_AUDIO",
                    "MAVE_REMINDER_AUDIO",
                    "reminder_audio_enabled",
                    "reminder_audio",
                ),
                ("REMINDER_AUDIO", "MAVE_REMINDER_AUDIO"),
                self.reminder_audio_enabled,
            ),
            self.reminder_audio_enabled,
        )

        coding_model = (
            str(
                _pick(
                    ("GEMINI_CODING_MODEL", "MAVE_CODING_MODEL", "coding_model"),
                    ("GEMINI_CODING_MODEL", "MAVE_CODING_MODEL"),
                    self._read_coding_model(),
                )
                or ""
            ).strip()
            or self._read_coding_model()
        )
        coding_effort = coding_agent.normalize_effort_level(
            _pick(
                ("CODING_EFFORT_LEVEL", "MAVE_CODING_EFFORT", "coding_effort"),
                ("CODING_EFFORT_LEVEL", "MAVE_CODING_EFFORT"),
                self._read_coding_effort(),
            ),
            default=self._read_coding_effort(),
        )
        operation_mode = normalize_operation_mode(
            _pick(
                ("UI_MODE", "MAVE_UI_MODE", "operation_mode"),
                ("UI_MODE", "MAVE_UI_MODE"),
                self.operation_mode,
            )
        )
        raw_ptt_shortcut = _pick(
            ("PTT_SHORTCUT", "MAVE_PTT_SHORTCUT", "ptt_shortcut"),
            ("PTT_SHORTCUT", "MAVE_PTT_SHORTCUT"),
            self.ptt_shortcut,
        )
        ptt_shortcut = _normalize_ptt_shortcut(raw_ptt_shortcut, default=self.ptt_shortcut)

        return {
            "api_key": api_key,
            "live_model": live_model,
            "voice_name": voice_name,
            "coding_model": coding_model,
            "coding_effort": coding_effort,
            "operation_mode": operation_mode,
            "input_device": input_device,
            "ptt_mode": ptt_mode,
            "ptt_shortcut": ptt_shortcut,
            "barge_in_enabled": barge_in,
            "reminder_audio_enabled": reminder_audio,
        }

    def reload_settings(self, settings: dict | None = None):
        """Reload runtime settings from config (or provided dict) and reconnect if needed."""
        resolved = self._resolve_runtime_settings(settings)
        if self.loop is None or self.loop.is_closed():
            key_changed = resolved["api_key"] != self.api_key
            model_changed = resolved["live_model"] != self.live_model
            voice_changed = resolved["voice_name"] != self.voice_name
            mode_changed = resolved["operation_mode"] != self.operation_mode
            self.api_key = resolved["api_key"]
            self.live_model = resolved["live_model"]
            self.voice_name = resolved["voice_name"]
            self.set_coding_model(resolved["coding_model"])
            self.set_coding_effort(resolved["coding_effort"])
            self.operation_mode = resolved["operation_mode"]
            coding_agent.set_dev_mode_active(self.operation_mode == "developer")
            self.ptt_mode = resolved["ptt_mode"]
            self.ptt_shortcut = resolved["ptt_shortcut"]
            if not self.ptt_mode:
                self.ptt_active = False
            self.barge_in_enabled = resolved["barge_in_enabled"]
            self.reminder_audio_enabled = resolved["reminder_audio_enabled"]
            if resolved["input_device"] != self.input_device:
                self.input_device = resolved["input_device"]
                self.recorder.set_device(self.input_device)
            if key_changed or model_changed or voice_changed or mode_changed:
                self.session_handle = None
            if mode_changed:
                self.recent_exchanges.clear()
                self._dev_turn_logged_by_coding_tool = False
            if self.api_key:
                self._auth_error_active = False
                self._auth_error_key = None
                if key_changed or self.client is None or self._client_api_key != self.api_key:
                    self.client = genai.Client(api_key=self.api_key)
                    self._client_api_key = self.api_key
            else:
                self.client = None
                self._client_api_key = ""
            return None
        return self._schedule_coro(self._reload_settings_async(resolved))

    async def _reload_settings_async(self, settings: dict | None = None):
        resolved = (
            settings
            if isinstance(settings, dict)
            and {
                "api_key",
                "live_model",
                "voice_name",
                "coding_model",
                "coding_effort",
                "operation_mode",
                "input_device",
                "ptt_mode",
                "ptt_shortcut",
                "barge_in_enabled",
                "reminder_audio_enabled",
            }.issubset(settings.keys())
            else self._resolve_runtime_settings(settings)
        )

        new_key = resolved["api_key"]
        new_model = resolved["live_model"]
        new_voice = resolved["voice_name"]
        new_mode = resolved["operation_mode"]
        new_device = resolved["input_device"]
        new_ptt = resolved["ptt_mode"]

        key_changed = new_key != self.api_key
        model_changed = new_model != self.live_model
        voice_changed = new_voice != self.voice_name
        mode_changed = new_mode != self.operation_mode
        client_uninitialized = bool(new_key) and (
            self.client is None or self._client_api_key != new_key
        )

        self.api_key = new_key
        self.live_model = new_model
        self.voice_name = new_voice
        self.set_coding_model(resolved["coding_model"])
        self.set_coding_effort(resolved["coding_effort"])
        self.operation_mode = new_mode
        coding_agent.set_dev_mode_active(self.operation_mode == "developer")
        self.ptt_shortcut = resolved["ptt_shortcut"]
        self.barge_in_enabled = resolved["barge_in_enabled"]
        self.reminder_audio_enabled = resolved["reminder_audio_enabled"]

        if mode_changed:
            self.recent_exchanges.clear()
            self._dev_turn_logged_by_coding_tool = False

        if new_ptt != self.ptt_mode:
            await self._set_ptt_mode_async(new_ptt)
            update_ptt_fn = getattr(self.gui, "update_ptt_mode", None)
            if callable(update_ptt_fn):
                update_ptt_fn(self.ptt_mode)

        if new_device != self.input_device:
            await self._set_input_device_async(new_device)

        if new_key:
            self._auth_error_active = False
            self._auth_error_key = None
            if key_changed or client_uninitialized:
                self.client = genai.Client(api_key=new_key)
                self._client_api_key = new_key
        else:
            self.client = None
            self._client_api_key = ""
            if self._credentials_event is not None:
                self._credentials_event.clear()
            self.gui.update_status("⚠️ Set GEMINI_API_KEY in Options")

        if key_changed or model_changed or voice_changed or mode_changed or client_uninitialized:
            self.session_handle = None
            if self.current_session is not None:
                self._force_reconnect("settings reloaded")
            elif new_key and self._credentials_event is not None:
                self._credentials_event.set()
        elif not new_key and self.current_session is not None:
            self._force_reconnect("GEMINI_API_KEY cleared")

        if new_key and self._backoff_wake_event is not None:
            self._backoff_wake_event.set()
        if new_key and self._credentials_event is not None:
            self._credentials_event.set()

    def list_input_devices(self) -> list[tuple[int | None, str]]:
        """List available PortAudio microphone input devices."""
        return audio_list_input_devices()

    def set_input_device(self, device_id):
        """Switch the active microphone input device at runtime."""
        normalized = _normalize_input_device(device_id)
        if self.loop is None or self.loop.is_closed():
            self.input_device = normalized
            self.recorder.set_device(normalized)
            return
        return self._schedule_coro(self._set_input_device_async(normalized))

    async def _set_input_device_async(self, device_id):
        prev_device = self.input_device
        try:
            await asyncio.to_thread(self.recorder.set_device, device_id)
            self.input_device = device_id
            self.noise_floor = 100.0
            self.speech_threshold = max(
                200.0, self.noise_floor * self._speech_threshold_multiplier()
            )
            self.speech_frame_count = 0
            self.silence_frame_count = 0
            self._preroll.clear()
            print(f"[audio] switched input device to {device_id}", flush=True)
            self.gui.update_status(self._idle_status())
        except Exception as e:
            self.input_device = prev_device
            print(f"[audio] failed to switch input device to {device_id}: {e}", flush=True)
            self.gui.update_status(f"⚠️ Mic switch failed: {e}")

    def set_ptt_mode(self, enabled: bool):
        """Enable or disable push-to-talk mode."""
        flag = bool(enabled)
        if self.loop is None or self.loop.is_closed():
            self.ptt_mode = flag
            self.ptt_active = False
            return
        self._schedule_coro(self._set_ptt_mode_async(flag))

    async def _set_ptt_mode_async(self, enabled: bool):
        self.ptt_mode = enabled
        self.ptt_active = False
        self.speech_frame_count = 0
        self._preroll.clear()
        if self.is_turn_active and self.current_session is not None:
            self.is_turn_active = False
            self.silence_frame_count = 0
            try:
                await self.current_session.send_realtime_input(
                    activity_end=types.ActivityEnd()
                )
                self.turn_ended_time = time.time()
            except Exception as e:
                print(f"[ptt] activity_end failed during mode change: {e}", flush=True)
                self._force_reconnect("activity_end failed in set_ptt_mode")
        print(f"[ptt] mode={self.ptt_mode}", flush=True)
        self.gui.update_status(self._idle_status())

    def set_ptt_active(self, active: bool):
        """Start or end a push-to-talk speech turn (supports clean barge-in)."""
        self._schedule_coro(self._set_ptt_active_async(bool(active)))

    async def _set_ptt_active_async(self, active: bool):
        if active:
            if self.mic_muted:
                return
            self.ptt_active = True
            if self.ai_is_speaking or self.player.is_playing():
                self.player.clear()
                self.ai_is_speaking = False
                self._server_turn_complete = False
            self.recorder.clear()
            if not self.is_turn_active and self.current_session is not None:
                self.is_turn_active = True
                self.turn_start_time = time.time()
                self.turn_ended_time = None
                self.gui.update_status("🎙️ PTT Speaking")
                print("[ptt] activity_start sent", flush=True)
                try:
                    await self.current_session.send_realtime_input(
                        activity_start=types.ActivityStart()
                    )
                except Exception as e:
                    print(f"[ptt] activity_start failed: {e}", flush=True)
                    self._force_reconnect("ptt activity_start failed")
        else:
            was_active = self.ptt_active
            self.ptt_active = False
            if self.is_turn_active and was_active:
                self.is_turn_active = False
                self.silence_frame_count = 0
                if self.current_session is not None:
                    self.gui.update_status("⏳ Mave is thinking...")
                    print("[ptt] activity_end sent", flush=True)
                    try:
                        await self.current_session.send_realtime_input(
                            activity_end=types.ActivityEnd()
                        )
                        self.turn_ended_time = time.time()
                    except Exception as e:
                        print(f"[ptt] activity_end failed: {e}", flush=True)
                        self._force_reconnect("ptt activity_end failed")
                else:
                    self.gui.update_status(self._idle_status())

    def set_barge_in(self, enabled: bool):
        """Enable or disable hands-free barge-in while Mave is speaking."""
        self.barge_in_enabled = bool(enabled)

    def set_reminder_audio(self, enabled: bool):
        """Enable or disable the gentle reminder audio chime."""
        self.reminder_audio_enabled = bool(enabled)

    def _force_reconnect(self, reason):
        print(f"[session] forcing reconnect: {reason}", flush=True)
        if self._reconnect_event is not None:
            self._reconnect_event.set()

    def _start_audio_devices(self):
        """Start audio I/O, falling back to default mic if a saved device fails."""
        try:
            self.recorder.start()
        except Exception as e:
            if self.input_device is not None:
                print(
                    f"[audio] saved input device {self.input_device} unavailable ({e}); falling back to default",
                    flush=True,
                )
                try:
                    self.input_device = None
                    self.recorder.device = None
                    self.recorder.start()
                except Exception as fallback_err:
                    print(f"[audio] recorder start warning: {fallback_err}", flush=True)
            else:
                print(f"[audio] recorder start warning: {e}", flush=True)

        try:
            self.player.start()
        except Exception as e:
            print(f"[audio] player start warning: {e}", flush=True)

    async def _wait_event_or_stop(self, event: asyncio.Event, timeout: float | None = None):
        """Wait until event is set, stop_event is set, or optional timeout expires."""
        if self._shutting_down or (self._stop_event is not None and self._stop_event.is_set()):
            return
        stop_task = asyncio.create_task(self._stop_event.wait())
        event_task = asyncio.create_task(event.wait())
        try:
            await asyncio.wait(
                [stop_task, event_task],
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (stop_task, event_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, event_task, return_exceptions=True)

    async def _main(self):
        self._stop_event = asyncio.Event()
        self._credentials_event = asyncio.Event()
        self._backoff_wake_event = asyncio.Event()
        self._reconnect_event = asyncio.Event()
        self._session_ready_event = asyncio.Event()

        self._start_audio_devices()
        self.gui.update_status(self._idle_status())

        reminder_task = asyncio.create_task(self._reminder_watchdog())

        backoff = 1.0
        try:
            while not self._shutting_down and not self._stop_event.is_set():
                api_key = self.api_key or self._read_api_key()
                if not api_key:
                    self.client = None
                    self._client_api_key = ""
                    self._credentials_event.clear()
                    self.gui.update_status("⚠️ Set GEMINI_API_KEY in Options")
                    await self._wait_event_or_stop(self._credentials_event)
                    backoff = 1.0
                    continue

                if self._auth_error_active and api_key == self._auth_error_key:
                    self._credentials_event.clear()
                    self.gui.update_status(
                        "⚠️ Invalid GEMINI_API_KEY - check Options -> API Keys"
                    )
                    await self._wait_event_or_stop(self._credentials_event)
                    backoff = 1.0
                    continue

                if self.client is None or self._client_api_key != api_key:
                    try:
                        self.client = genai.Client(api_key=api_key)
                        self._client_api_key = api_key
                    except Exception as e:
                        if _is_auth_error(e) or isinstance(e, ValueError):
                            self._auth_error_active = True
                            self._auth_error_key = api_key
                            self.client = None
                            self._client_api_key = ""
                            self._credentials_event.clear()
                            self.gui.update_status(
                                "⚠️ Invalid GEMINI_API_KEY - check Options -> API Keys"
                            )
                            print(f"[auth] Invalid GEMINI_API_KEY: {e}", flush=True)
                            await self._wait_event_or_stop(self._credentials_event)
                            backoff = 1.0
                            continue
                        raise

                self._auth_error_active = False
                self._auth_error_key = None

                session_start = time.monotonic()
                try:
                    await self._run_session(self.client)
                    backoff = 1.0
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    if self._shutting_down or self._stop_event.is_set():
                        break
                    if _is_auth_error(e):
                        self._auth_error_active = True
                        self._auth_error_key = api_key
                        self.client = None
                        self._client_api_key = ""
                        self._credentials_event.clear()
                        self.gui.update_status(
                            "⚠️ Invalid GEMINI_API_KEY - check Options -> API Keys"
                        )
                        print(f"[auth] Live API rejected GEMINI_API_KEY: {e}", flush=True)
                        await self._wait_event_or_stop(self._credentials_event)
                        backoff = 1.0
                        continue
                    self.gui.update_status(f"⚠️ Connection error: {e}")
                    print(f"Session error: {e}", flush=True)
                    traceback.print_exc()
                    if time.monotonic() - session_start > 10.0:
                        backoff = 1.0
                    self._backoff_wake_event.clear()
                    await self._wait_event_or_stop(
                        self._backoff_wake_event, timeout=backoff
                    )
                    backoff = min(backoff * 2.0, 10.0)
        finally:
            reminder_task.cancel()
            await asyncio.gather(reminder_task, return_exceptions=True)
            self.recorder.stop()
            self.player.stop()

    async def _reminder_watchdog(self):
        """Periodically surface due reminders without blocking the event loop."""
        while not self._shutting_down:
            await asyncio.sleep(20)
            if self._shutting_down:
                break
            try:
                due_items = await asyncio.to_thread(tools_schedule.get_due_reminders)
            except Exception as e:
                print(f"[schedule] reminder check error: {e}", flush=True)
                continue

            for item in due_items:
                desc = item.get("description", "")
                msg = f"🔔 Reminder: {desc}"
                print(f"[schedule] {msg}", flush=True)
                self.gui.add_transcript("Mave", f"(Reminder) {desc}")
                notify_fn = getattr(self.gui, "notify_reminder", None)
                if callable(notify_fn):
                    notify_fn(desc)
                else:
                    self.gui.update_status(msg)
                if (
                    self.reminder_audio_enabled
                    and self.player._running
                    and not self.ai_is_speaking
                    and not self.player.is_playing()
                ):
                    self.player.enqueue(self._reminder_chime)

    def _build_recent_transcript_block(self):
        if not self.recent_exchanges:
            return ""
        lines = []
        for ex in self.recent_exchanges:
            if ex.get("user"):
                lines.append(f'User said: "{ex["user"]}"')
            if ex.get("assistant"):
                lines.append(f'You replied: "{ex["assistant"]}"')
        if not lines:
            return ""
        return (
            "\n\nExact transcript of the most recent exchanges in this "
            "conversation - use this verbatim if asked what was just said, "
            "rather than paraphrasing or guessing:\n" + "\n".join(lines)
        )

    def _build_developer_system_prompt(self) -> str:
        active_project = self._read_workspace_dir()
        coding_model = self._read_coding_model()
        coding_effort = self._read_coding_effort()
        access_mode = access_control.get_access_mode()
        now_str = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")

        parts = [
            "You are Mave in Developer Mode, a voice-enabled software engineering partner.",
            "Keep spoken responses concise, technical, and natural.",
            f"Current date and time: {now_str}.",
            f"Active project directory: {active_project or '(not set)'}",
            f"Configured coding model: {coding_model} (effort: {coding_effort})",
            f"Current machine access control mode: {access_mode}",
            (
                "Always delegate coding, debugging, code review, refactoring, architecture, "
                "and project file-editing work to ask_coding_model (and use reset_coding_session "
                "when starting a fresh coding topic), then summarize the result concisely aloud."
            ),
            (
                "When the user asks to diagnose, fix, or self-heal a bug in Mave itself, "
                "call self_heal_application(issue, auto_restart=True) — available in both "
                "Assistant and Developer modes — which uses an isolated debugging memory "
                "(debug_memory.json), runs verification tests, and restarts Mave cleanly when "
                "tests pass."
            ),
            (
                "Developer Mode conversations automatically bind to the active project folder "
                "and use isolated developer notes and conversations completely separate from "
                "Assistant personal memory (memory.py) and Self-Heal debugging memory "
                "(debug_memory.json)."
            ),
        ]
        try:
            dev_mem_block = dev_memory.build_dev_memory_block(active_project or None)
        except Exception:
            dev_mem_block = ""
        if dev_mem_block:
            parts.append(dev_mem_block)
        return "\n\n".join(parts)

    def _build_live_config(self) -> types.LiveConnectConfig:
        mode = self.get_operation_mode()
        if mode == "developer":
            system_instruction = (
                self._build_developer_system_prompt()
                + self._build_recent_transcript_block()
            )
            tools = get_tools_for_mode("developer")
        else:
            base_prompt = (
                self._system_prompt()
                + f"\n\nCurrent date and time: {datetime.now().strftime('%A, %B %d, %Y at %I:%M %p')}."
            )
            system_instruction = (
                memory.build_system_prompt(base_prompt)
                + self._build_recent_transcript_block()
            )
            tools = get_tools_for_mode("assistant")

        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=system_instruction,
            tools=tools,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.voice_name
                    )
                ),
                language_code="en-US",
            ),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=True
                ),
            ),
            session_resumption=types.SessionResumptionConfig(
                handle=self.session_handle
            ),
            context_window_compression=types.ContextWindowCompressionConfig(
                trigger_tokens=100_000,
                sliding_window=types.SlidingWindow(target_tokens=4_000),
            ),
        )

    async def _run_session(self, client):
        live_config = self._build_live_config()
        live_model = self.live_model or self._read_live_model()
        self.current_user_transcript = ""
        self.current_ai_transcript = ""
        self._user_transcript_displayed = False
        self.turn_ended_time = None
        self.is_turn_active = False
        self._go_away_pending = False
        self._server_turn_complete = False
        self._cancelled_tool_ids.clear()
        if self._reconnect_event is None:
            self._reconnect_event = asyncio.Event()
        else:
            self._reconnect_event.clear()
        if self._session_ready_event is None:
            self._session_ready_event = asyncio.Event()
        else:
            self._session_ready_event.clear()

        async with client.aio.live.connect(model=live_model, config=live_config) as session:
            self.current_session = session
            self._session_ready_event.set()
            self.gui.update_status(self._idle_status())

            send_task = asyncio.create_task(self._send_audio(session))
            receive_task = asyncio.create_task(self._receive_audio(session))
            watchdog_task = asyncio.create_task(self._ai_speaking_watchdog())
            turn_watchdog_task = asyncio.create_task(self._turn_watchdog(session))
            reconnect_wait_task = asyncio.create_task(self._reconnect_event.wait())
            tasks = (send_task, receive_task, watchdog_task, turn_watchdog_task)

            try:
                done, _ = await asyncio.wait(
                    [reconnect_wait_task, *tasks],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    if task is not reconnect_wait_task and not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            raise exc
            finally:
                self.current_session = None
                self._session_ready_event.clear()
                self.is_turn_active = False
                self.ptt_active = False
                self.turn_ended_time = None
                self._server_turn_complete = False
                if not self.player.is_playing():
                    self.ai_is_speaking = False
                reconnect_wait_task.cancel()
                for task in tasks:
                    task.cancel()
                for tool_task in list(self._tool_tasks):
                    tool_task.cancel()
                await asyncio.gather(
                    reconnect_wait_task,
                    *tasks,
                    *list(self._tool_tasks),
                    return_exceptions=True,
                )
                self._tool_tasks.clear()

    async def _turn_watchdog(self, session):
        """Force-end hung active turns and trigger reconnect if server stops replying."""
        while not self._shutting_down:
            await asyncio.sleep(1.0)
            max_dur = self.MAX_PTT_TURN_DURATION if self.ptt_mode else self.MAX_TURN_DURATION
            if self.is_turn_active and (time.time() - self.turn_start_time) > max_dur:
                print(
                    f"[turn] forcing activity_end - turn active over {max_dur:.0f}s",
                    flush=True,
                )
                self.is_turn_active = False
                self.ptt_active = False
                self.silence_frame_count = 0
                self.gui.update_status("⏳ Mave is thinking...")
                try:
                    await session.send_realtime_input(activity_end=types.ActivityEnd())
                    self.turn_ended_time = time.time()
                except Exception as e:
                    print(f"[turn] failed to force activity_end: {e}", flush=True)
                    self._force_reconnect("forced activity_end failed")

            if (
                self.turn_ended_time is not None
                and not self.ai_is_speaking
                and not self._tool_tasks
                and (time.time() - self.turn_ended_time) > self.MAX_RESPONSE_WAIT
            ):
                self._force_reconnect(
                    f"no reply received {self.MAX_RESPONSE_WAIT:.0f}s after activity_end"
                )
                self.turn_ended_time = None

    async def _ai_speaking_watchdog(self):
        """Reset ai_is_speaking once audio stops arriving and playback drains."""
        while not self._shutting_down:
            await asyncio.sleep(0.1)
            if (
                self.ai_is_speaking
                and not self.player.is_playing()
                and (
                    self._server_turn_complete
                    or (time.time() - self.last_ai_audio_time) > 0.8
                )
            ):
                self.ai_is_speaking = False
                if not self.is_turn_active:
                    self.gui.update_status(self._idle_status())
                if self._go_away_pending:
                    self._go_away_pending = False
                    self._force_reconnect("server go_away after playback drained")

    async def _start_voice_turn(self, session, pre_chunks=()):
        """Begin a manual VAD voice turn and flush any pre-roll audio chunks."""
        self.is_turn_active = True
        self.speech_frame_count = 0
        self.silence_frame_count = 0
        self.turn_start_time = time.time()
        self.turn_ended_time = None
        self.gui.update_status("🗣️ You are speaking")
        try:
            await session.send_realtime_input(activity_start=types.ActivityStart())
            mime_type = f"audio/pcm;rate={self._sample_rate()}"
            for buffered in pre_chunks:
                await session.send_realtime_input(
                    audio={"data": buffered, "mime_type": mime_type}
                )
            return True
        except Exception as e:
            print(f"[turn] failed to start voice turn: {e}", flush=True)
            self.is_turn_active = False
            self._force_reconnect("send_realtime_input failed in _start_voice_turn")
            return False

    async def _send_audio(self, session):
        """Send microphone audio using manual VAD or push-to-talk."""
        mime_type = f"audio/pcm;rate={self._sample_rate()}"
        while not self._shutting_down:
            chunk = self.recorder.get_chunk(timeout=0)
            if chunk is None:
                await asyncio.sleep(0.015)
                continue

            if self.mic_muted:
                self.speech_frame_count = 0
                self._preroll.clear()
                await asyncio.sleep(0.05)
                continue

            if self.ptt_mode:
                self._preroll.clear()
                if self.ptt_active and self.is_turn_active:
                    try:
                        await session.send_realtime_input(
                            audio={"data": chunk, "mime_type": mime_type}
                        )
                    except Exception as e:
                        print(f"[ptt] failed to send audio chunk: {e}", flush=True)
                        self.is_turn_active = False
                        self.ptt_active = False
                        self._force_reconnect("send_realtime_input failed in ptt")
                        return
                else:
                    await asyncio.sleep(0.01)
                continue

            audio_np = np.frombuffer(chunk, dtype=np.int16)
            if audio_np.size == 0:
                continue
            rms = float(np.sqrt(np.mean(audio_np.astype(np.float64) ** 2)))

            ai_active = (
                self.ai_is_speaking
                or self.player.is_playing()
                or (time.time() - self.last_ai_audio_time) < self.ECHO_SUPPRESS_GRACE_PERIOD
            )

            if ai_active:
                if not self.barge_in_enabled:
                    self.speech_frame_count = 0
                    self._preroll.clear()
                    await asyncio.sleep(0.01)
                    continue

                barge_threshold = max(
                    self.speech_threshold * self.BARGE_IN_MULTIPLIER,
                    self.MIN_BARGE_IN_RMS,
                )
                self._preroll.append(chunk)
                if rms > barge_threshold:
                    self.speech_frame_count += 1
                    if self.speech_frame_count >= self.SPEECH_FRAMES_TO_START:
                        print(
                            f"[barge-in] interrupting AI (rms={rms:.0f}, threshold={barge_threshold:.0f})",
                            flush=True,
                        )
                        self.player.clear()
                        self.ai_is_speaking = False
                        self._server_turn_complete = False
                        self.last_ai_audio_time = 0.0
                        buffered = list(self._preroll)
                        self._preroll.clear()
                        if not await self._start_voice_turn(session, buffered):
                            return
                else:
                    self.speech_frame_count = 0
                    await asyncio.sleep(0.005)
                continue

            if not self.is_turn_active:
                self._preroll.append(chunk)
                if rms > self.speech_threshold:
                    self.speech_frame_count += 1
                    if self.speech_frame_count >= self.SPEECH_FRAMES_TO_START:
                        print(
                            f"[turn] activity_start sent (rms={rms:.0f}, threshold={self.speech_threshold:.0f})",
                            flush=True,
                        )
                        buffered = list(self._preroll)
                        self._preroll.clear()
                        if not await self._start_voice_turn(session, buffered):
                            return
                else:
                    self.speech_frame_count = 0
                    self.noise_floor = max(
                        20.0, min(3000.0, 0.95 * self.noise_floor + 0.05 * rms)
                    )
                    self.speech_threshold = max(
                        200.0, self.noise_floor * self._speech_threshold_multiplier()
                    )
            else:
                try:
                    await session.send_realtime_input(
                        audio={"data": chunk, "mime_type": mime_type}
                    )
                except Exception as e:
                    print(f"[turn] failed to send audio chunk: {e}", flush=True)
                    self.is_turn_active = False
                    self._force_reconnect("send_realtime_input audio failed")
                    return
                if rms > self.speech_threshold:
                    self.silence_frame_count = 0
                else:
                    self.silence_frame_count += 1
                    turn_duration = time.time() - self.turn_start_time
                    if (
                        self.silence_frame_count >= self.SILENCE_FRAMES_TO_STOP
                        and turn_duration >= self.MIN_TURN_DURATION
                    ):
                        self.is_turn_active = False
                        self.silence_frame_count = 0
                        self.gui.update_status("⏳ Mave is thinking...")
                        print(
                            f"[turn] activity_end sent (rms={rms:.0f}, threshold={self.speech_threshold:.0f}, duration={turn_duration:.2f}s)",
                            flush=True,
                        )
                        try:
                            await session.send_realtime_input(
                                activity_end=types.ActivityEnd()
                            )
                            self.turn_ended_time = time.time()
                        except Exception as e:
                            print(f"[turn] failed to send activity_end: {e}", flush=True)
                            self._force_reconnect("send_realtime_input activity_end failed")
                            return

            await asyncio.sleep(0.001)

    async def _execute_tool_calls(self, session, function_calls):
        """Run tool calls in worker threads so the asyncio loop never blocks."""
        function_responses = []
        for fc in function_calls:
            fc_id = getattr(fc, "id", None)
            fc_name = getattr(fc, "name", "") or ""
            if fc_id and fc_id in self._cancelled_tool_ids:
                continue
            if self.operation_mode == "developer" and fc_name in ASSISTANT_MEMORY_TOOL_NAMES:
                result = {
                    "error": (
                        f"Tool '{fc_name}' is disabled in Developer Mode to keep "
                        "Assistant personal memory isolated."
                    )
                }
            else:
                try:
                    result = await asyncio.to_thread(
                        handle_tool_call, fc, mode=self.operation_mode
                    )
                    if self.operation_mode == "developer" and fc_name == "ask_coding_model":
                        self._dev_turn_logged_by_coding_tool = True
                except Exception as e:
                    print(f"[tool] error executing {fc_name}: {e}", flush=True)
                    result = {"error": str(e)}
            if fc_id and fc_id in self._cancelled_tool_ids:
                continue
            function_responses.append(
                types.FunctionResponse(id=fc_id, name=fc.name, response=result)
            )
        if function_responses and session is self.current_session:
            try:
                await session.send_tool_response(function_responses=function_responses)
                self.turn_ended_time = time.time()
            except Exception as e:
                print(f"[tool] failed to send tool response: {e}", flush=True)
                self._force_reconnect("send_tool_response failed")

    async def _log_completed_exchange(
        self,
        user_text: str,
        ai_text: str,
        interrupted: bool = False,
    ) -> None:
        if not user_text and not ai_text:
            return
        stored_ai = f"{ai_text} [interrupted]" if (interrupted and ai_text) else ai_text

        if self.operation_mode == "developer":
            logged_by_coding = self._dev_turn_logged_by_coding_tool
            self._dev_turn_logged_by_coding_tool = False

            def _record_dev_voice():
                conv_id = None
                try:
                    active_proj = dev_memory.get_active_project() or ""
                    conv_id = dev_memory.get_active_conversation_id()
                    if not logged_by_coding:
                        conv = dev_memory.get_conversation(conv_id) if conv_id else None
                        if conv is not None and active_proj:
                            conv_proj = conv.get("project_dir") or ""
                            if (
                                not conv_proj
                                or os.path.normcase(os.path.abspath(conv_proj))
                                != os.path.normcase(os.path.abspath(active_proj))
                            ):
                                conv = dev_memory.get_or_select_project_conversation(active_proj)
                                conv_id = conv["id"] if conv else None
                        if conv is None:
                            title_src = " ".join((user_text or "Voice session").splitlines()).strip()
                            title = title_src[:45].rstrip() + ("..." if len(title_src) > 45 else "")
                            bound_project = active_proj or self._read_workspace_dir() or None
                            conv = dev_memory.create_conversation(
                                project_dir=bound_project,
                                title=title or "Voice Chat",
                            )
                            conv_id = conv["id"]
                        if user_text:
                            dev_memory.append_message(conv_id, "user", user_text)
                        if stored_ai:
                            dev_memory.append_message(
                                conv_id,
                                "assistant",
                                stored_ai,
                                model=self.live_model,
                            )
                except Exception as exc:
                    print(f"[dev_memory] voice log warning: {exc}", flush=True)

                cb = coding_agent.get_dev_chat_callback()
                if callable(cb):
                    try:
                        cb(
                            {
                                "type": "voice_transcript",
                                "conversation_id": conv_id,
                                "user_text": user_text,
                                "assistant_text": stored_ai,
                                "interrupted": interrupted,
                                "logged_by_coding_tool": logged_by_coding,
                                "source": "voice",
                            }
                        )
                    except Exception as exc:
                        print(f"[dev_chat_callback] voice transcript warning: {exc}", flush=True)

            await asyncio.to_thread(_record_dev_voice)
            return

        await asyncio.to_thread(memory.log_exchange, user_text, stored_ai)

    def _finalize_exchange(self, interrupted: bool = False, preserve_user: bool = False):
        user_text = "" if preserve_user else self.current_user_transcript.strip()
        ai_text = self.current_ai_transcript.strip()
        if user_text and not self._user_transcript_displayed:
            self.gui.add_transcript("You", user_text)
        if ai_text:
            display_ai = f"{ai_text} [interrupted]" if interrupted else ai_text
            self.gui.add_transcript("Mave", display_ai)

        if user_text or ai_text:
            stored_ai = f"{ai_text} [interrupted]" if (interrupted and ai_text) else ai_text
            self.recent_exchanges.append({"user": user_text, "assistant": stored_ai})
            self.recent_exchanges = self.recent_exchanges[-self.MAX_RECENT_EXCHANGES :]

        if not preserve_user:
            self.current_user_transcript = ""
            self._user_transcript_displayed = False
        self.current_ai_transcript = ""
        return user_text, ai_text

    async def _receive_audio(self, session):
        """Receive turns continuously over the persistent Live session."""
        while not self._shutting_down and (
            self._reconnect_event is None or not self._reconnect_event.is_set()
        ):
            got_message = False
            saw_turn_complete = False
            async for response in session.receive():
                got_message = True
                if self._is_debug():
                    print(f"[recv] {response}", flush=True)

                sc = getattr(response, "server_content", None)
                if sc and sc.model_turn:
                    self.turn_ended_time = None
                    for part in sc.model_turn.parts or ():
                        if getattr(part, "thought", False):
                            continue
                        if part.inline_data and part.inline_data.data:
                            was_speaking = self.ai_is_speaking
                            self.ai_is_speaking = True
                            self.last_ai_audio_time = time.time()
                            self._server_turn_complete = False
                            if not was_speaking:
                                self.gui.update_status("🔊 Mave is speaking")
                            self.player.enqueue(part.inline_data.data)
                        elif part.text:
                            self.gui.add_transcript("AI", part.text)

                if sc and sc.input_transcription and sc.input_transcription.text:
                    self.current_user_transcript += sc.input_transcription.text
                if sc and sc.output_transcription and sc.output_transcription.text:
                    self.current_ai_transcript += sc.output_transcription.text

                if sc and getattr(sc, "interrupted", False):
                    print("[turn] interrupted by user", flush=True)
                    self.player.clear()
                    self.ai_is_speaking = False
                    self._server_turn_complete = False
                    self.turn_ended_time = None
                    preserve_user = bool(self.is_turn_active)
                    user_text, ai_text = self._finalize_exchange(
                        interrupted=True, preserve_user=preserve_user
                    )
                    if user_text or ai_text:
                        await self._log_completed_exchange(
                            user_text, ai_text, interrupted=True
                        )
                    if not self.is_turn_active:
                        self.gui.update_status(self._idle_status())

                if getattr(response, "tool_call_cancellation", None):
                    ids = getattr(response.tool_call_cancellation, "ids", None) or []
                    self._cancelled_tool_ids.update(ids)

                if getattr(response, "tool_call", None):
                    self.turn_ended_time = None
                    task = asyncio.create_task(
                        self._execute_tool_calls(session, response.tool_call.function_calls)
                    )
                    self._tool_tasks.add(task)
                    task.add_done_callback(self._tool_tasks.discard)

                if getattr(response, "session_resumption_update", None):
                    update = response.session_resumption_update
                    if update.resumable and update.new_handle:
                        self.session_handle = update.new_handle
                        if self._is_debug():
                            print(
                                f"[session] got resumption handle: {self.session_handle}",
                                flush=True,
                            )

                if getattr(response, "go_away", None):
                    print("[session] server go_away received; will reconnect cleanly", flush=True)
                    if (
                        not self.ai_is_speaking
                        and not self.player.is_playing()
                        and not self.is_turn_active
                    ):
                        self._force_reconnect("server go_away")
                    else:
                        self._go_away_pending = True

                if sc and getattr(sc, "turn_complete", False):
                    saw_turn_complete = True
                    self._server_turn_complete = True
                    print("[turn] turn_complete received from server", flush=True)
                    self.turn_ended_time = None
                    user_text, ai_text = self._finalize_exchange(interrupted=False)
                    print(f"[transcript] You: {user_text}", flush=True)
                    print(f"[transcript] Mave: {ai_text}", flush=True)
                    if user_text or ai_text:
                        await self._log_completed_exchange(
                            user_text, ai_text, interrupted=False
                        )
                    if not self.player.is_playing():
                        self.ai_is_speaking = False
                        if not self.is_turn_active:
                            self.gui.update_status(self._idle_status())
                        if self._go_away_pending:
                            self._go_away_pending = False
                            self._force_reconnect("server go_away after turn_complete")

            if not got_message or not saw_turn_complete:
                break
