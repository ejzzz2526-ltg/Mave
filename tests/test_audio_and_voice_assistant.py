"""Tests for audio.py and voice_assistant.py interfaces, async tool execution, and barge-in."""

import asyncio
import types
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

import audio
import coding_agent
import config
import voice_assistant
from voice_assistant import VoiceAssistant


class _DummyGUI:
    def __init__(self):
        self.statuses = []
        self.mic_states = []
        self.transcripts = []
        self.reminders = []

    def update_status(self, text):
        self.statuses.append(text)

    def update_mic_button(self, muted):
        self.mic_states.append(muted)

    def add_transcript(self, speaker, text):
        self.transcripts.append((speaker, text))

    def notify_reminder(self, description):
        self.reminders.append(description)


class TestAudioModule(unittest.TestCase):
    def test_resample_int16_and_chime(self):
        pcm = (np.ones(1600, dtype=np.int16) * 1000).tobytes()
        out = audio._resample_int16(pcm, 16000, 48000, src_channels=1, dst_channels=2)
        arr = np.frombuffer(out, dtype=np.int16)
        self.assertEqual(arr.size, 4800 * 2)

        chime = audio.generate_chime(24000)
        self.assertGreater(len(chime), 0)
        self.assertEqual(len(chime) % 2, 0)

    def test_list_input_devices_and_player_clear(self):
        fake_devices = [
            {"index": 0, "name": "Built-in Mic", "max_input_channels": 2, "hostapi": 0},
            {"index": 1, "name": "HDMI Output", "max_input_channels": 0, "hostapi": 0},
            {"index": 2, "name": "USB Mic", "max_input_channels": 1, "hostapi": 1},
        ]
        fake_hostapis = [{"name": "ALSA"}, {"name": "PulseAudio"}]
        with (
            patch("audio.sd.query_devices", return_value=fake_devices),
            patch("audio.sd.query_hostapis", return_value=fake_hostapis),
        ):
            devices = audio.list_input_devices()
        self.assertEqual(devices[0], (None, "System Default"))
        self.assertEqual(devices[1], (0, "Built-in Mic [ALSA]"))
        self.assertEqual(devices[2], (2, "USB Mic [PulseAudio]"))

        player = audio.AudioPlayer(samplerate=24000)
        player.enqueue(b"\x01\x00" * 100)
        self.assertTrue(player.is_playing())
        player.clear()
        self.assertFalse(player.is_playing())

    def test_recorder_set_device_restores_on_failure(self):
        rec = audio.AudioRecorder(device=1)
        rec._running = True
        rec.stream = MagicMock()

        def fake_open(*args, **kwargs):
            if kwargs.get("device") == 99:
                raise RuntimeError("Invalid device")
            return MagicMock(), 16000, 1

        with patch("audio._open_stream_with_fallback", side_effect=fake_open):
            with self.assertRaises(RuntimeError):
                rec.set_device(99)
            self.assertEqual(rec.device, 1)
            self.assertTrue(rec._running)

    def test_audio_level_metering_decay_clear_and_nonblocking_chunk(self):
        rec = audio.AudioRecorder()
        self.assertIsNone(rec.get_chunk(timeout=0))

        loud = (np.ones(1024, dtype=np.int16) * 16384).tobytes()
        silent = (np.zeros(1024, dtype=np.int16)).tobytes()

        rec._callback(loud, 1024, None, None)
        level_loud = rec.get_input_level()
        self.assertGreater(level_loud, 0.2)
        self.assertLessEqual(level_loud, 1.0)
        self.assertEqual(rec.get_chunk(timeout=0), loud)

        rec._callback(silent, 1024, None, None)
        level_decayed = rec.get_input_level()
        self.assertGreater(level_decayed, 0.0)
        self.assertLess(level_decayed, level_loud)

        rec.clear()
        self.assertEqual(rec.get_input_level(), 0.0)
        rec._callback(loud, 1024, None, None)
        self.assertGreater(rec.get_input_level(), 0.0)
        rec.stop()
        self.assertEqual(rec.get_input_level(), 0.0)

        player = audio.AudioPlayer(samplerate=24000)
        player.enqueue(loud)
        outbuf = bytearray(1024 * 2)
        player._callback(outbuf, 1024, None, None)
        out_loud = player.get_output_level()
        self.assertGreater(out_loud, 0.2)
        self.assertLessEqual(out_loud, 1.0)

        player._callback(outbuf, 1024, None, None)
        out_decayed = player.get_output_level()
        self.assertLess(out_decayed, out_loud)

        player.clear()
        self.assertEqual(player.get_output_level(), 0.0)
        player.enqueue(loud)
        player._callback(outbuf, 1024, None, None)
        self.assertGreater(player.get_output_level(), 0.0)
        player.stop()
        self.assertEqual(player.get_output_level(), 0.0)


class TestVoiceAssistant(unittest.TestCase):
    def setUp(self):
        self._orig_ui_mode = getattr(config, "UI_MODE", "assistant")
        self._orig_api_key = getattr(config, "GEMINI_API_KEY", "")
        self._orig_dev_active = coding_agent.is_dev_mode_active()
        self._orig_ptt_shortcut = getattr(config, "PTT_SHORTCUT", "F8")
        config.UI_MODE = "assistant"
        config.GEMINI_API_KEY = "test-voice-key"
        coding_agent.set_dev_mode_active(False)

    def tearDown(self):
        config.UI_MODE = self._orig_ui_mode
        config.GEMINI_API_KEY = self._orig_api_key
        config.PTT_SHORTCUT = self._orig_ptt_shortcut
        coding_agent.set_dev_mode_active(self._orig_dev_active)

    def test_public_interface_methods_present(self):
        gui = _DummyGUI()
        va = VoiceAssistant(gui)
        for method in (
            "start",
            "toggle_mic",
            "send_text_message",
            "set_voice",
            "set_live_model",
            "reload_settings",
            "get_settings_snapshot",
            "list_input_devices",
            "set_input_device",
            "set_ptt_mode",
            "set_ptt_active",
            "set_barge_in",
            "set_reminder_audio",
            "shutdown",
        ):
            self.assertTrue(callable(getattr(va, method, None)), f"Missing method {method}")

        snap = va.get_settings_snapshot()
        self.assertIn("voice_name", snap)
        self.assertIn("live_model", snap)
        self.assertIn("api_key_configured", snap)
        self.assertIn("connected", snap)

    def test_multi_turn_receive_interrupted_and_async_tool_call(self):
        gui = _DummyGUI()
        va = VoiceAssistant(gui)
        va.player.enqueue(b"\x10\x00" * 50)
        self.assertTrue(va.player.is_playing())

        turn1 = [
            types.SimpleNamespace(
                server_content=types.SimpleNamespace(
                    model_turn=types.SimpleNamespace(
                        parts=[types.SimpleNamespace(inline_data=types.SimpleNamespace(data=b"\x02\x00" * 20), text=None)]
                    ),
                    input_transcription=types.SimpleNamespace(text="hello"),
                    output_transcription=types.SimpleNamespace(text="hi there"),
                    interrupted=False,
                    turn_complete=True,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                session_resumption_update=types.SimpleNamespace(resumable=True, new_handle="handle-1"),
                go_away=None,
            )
        ]
        turn2 = [
            types.SimpleNamespace(
                server_content=types.SimpleNamespace(
                    model_turn=None,
                    input_transcription=None,
                    output_transcription=types.SimpleNamespace(text="partial"),
                    interrupted=True,
                    turn_complete=True,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                session_resumption_update=None,
                go_away=None,
            )
        ]

        class FakeSession:
            def __init__(self):
                self.turns = [turn1, turn2, []]
                self.tool_responses = []
                self.sent_client_content = []
                self.sent_realtime = []

            async def receive(self):
                batch = self.turns.pop(0) if self.turns else []
                for msg in batch:
                    yield msg

            async def send_tool_response(self, function_responses):
                self.tool_responses.append(function_responses)

            async def send_client_content(self, turns, turn_complete=True):
                self.sent_client_content.append((turns, turn_complete))

            async def send_realtime_input(self, **kwargs):
                self.sent_realtime.append(kwargs)

            async def close(self):
                pass

        session = FakeSession()
        va.current_session = session

        async def scenario():
            with patch.object(voice_assistant.memory, "log_exchange") as log_mock:
                await va._receive_audio(session)
                self.assertEqual(va.session_handle, "handle-1")
                self.assertFalse(va.player.is_playing())
                self.assertEqual(log_mock.call_count, 2)
                self.assertIn(("You", "hello"), gui.transcripts)
                self.assertIn(("Mave", "hi there"), gui.transcripts)
                self.assertIn(("Mave", "partial [interrupted]"), gui.transcripts)

                # Send text message directly into active session
                await va._send_text_async("open https://example.com")
                self.assertEqual(len(session.sent_client_content), 1)
                self.assertIn(("You", "open https://example.com"), gui.transcripts)

                # Async tool execution runs via to_thread and returns FunctionResponse
                fc = types.SimpleNamespace(id="call-1", name="list_facts", args={})
                with patch("voice_assistant.handle_tool_call", return_value={"result": "1. Test"}):
                    await va._execute_tool_calls(session, [fc])
                self.assertEqual(len(session.tool_responses), 1)
                self.assertEqual(session.tool_responses[0][0].response, {"result": "1. Test"})

        asyncio.run(scenario())

    def test_missing_api_key_waits_and_reload_settings_wakes_and_sets_live_model(self):
        gui = _DummyGUI()
        with (
            patch.object(config, "GEMINI_API_KEY", ""),
            patch.object(config, "GEMINI_LIVE_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025"),
        ):
            va = VoiceAssistant(gui)
            self.assertEqual(va.api_key, "")
            self.assertFalse(va.get_settings_snapshot()["api_key_configured"])

            sessions_started = []

            async def fake_run_session(_client):
                sessions_started.append((va.api_key, va.live_model, list(va.recent_exchanges)))
                if len(sessions_started) == 1:
                    va.recent_exchanges.append({"user": "hi", "assistant": "hello"})
                    va.session_handle = "handle-abc"
                    # Trigger model change mid-session; must preserve recent_exchanges
                    await va._set_live_model_async("gemini-2.0-flash-live-001")
                    return
                va._shutting_down = True
                if va._stop_event is not None:
                    va._stop_event.set()

            async def scenario():
                va.loop = asyncio.get_running_loop()
                with (
                    patch.object(va, "_start_audio_devices"),
                    patch.object(va.recorder, "stop"),
                    patch.object(va.player, "stop"),
                    patch.object(va, "_run_session", side_effect=fake_run_session),
                    patch("voice_assistant.genai.Client", return_value=MagicMock()) as client_cls,
                ):
                    main_task = asyncio.create_task(va._main())
                    # Give _main a moment to reach idle wait on missing API key
                    for _ in range(30):
                        if any("Set GEMINI_API_KEY in Options" in s for s in gui.statuses):
                            break
                        await asyncio.sleep(0.01)

                    self.assertTrue(any("Set GEMINI_API_KEY in Options" in s for s in gui.statuses))
                    self.assertEqual(sessions_started, [])

                    # Reload settings with a valid key wakes the event loop
                    await va._reload_settings_async(
                        {
                            "GEMINI_API_KEY": "AIzaReloadedKey",
                            "MAVE_LIVE_MODEL": "gemini-2.5-flash-native-audio-preview-12-2025",
                            "MAVE_VOICE_NAME": "Kore",
                            "MAVE_INPUT_DEVICE": "",
                            "MAVE_PTT_MODE": False,
                            "MAVE_BARGE_IN": True,
                            "MAVE_REMINDER_AUDIO": False,
                        }
                    )
                    await asyncio.wait_for(main_task, timeout=3.0)
                    client_cls.assert_called_with(api_key="AIzaReloadedKey")

            asyncio.run(scenario())

        self.assertEqual(len(sessions_started), 2)
        self.assertEqual(sessions_started[0][0], "AIzaReloadedKey")
        self.assertEqual(sessions_started[1][1], "gemini-2.0-flash-live-001")
        self.assertEqual(sessions_started[1][2], [{"user": "hi", "assistant": "hello"}])
        self.assertIsNone(va.session_handle)

    def test_invalid_api_key_auth_error_waits_without_retry_spam(self):
        gui = _DummyGUI()
        with patch.object(config, "GEMINI_API_KEY", "bad-key"):
            va = VoiceAssistant(gui)
            attempts = []

            async def failing_session(_client):
                attempts.append(va.api_key)
                if va.api_key == "bad-key":
                    raise RuntimeError("401 UNAUTHENTICATED: API key not valid")
                va._shutting_down = True
                if va._stop_event is not None:
                    va._stop_event.set()

            async def scenario():
                va.loop = asyncio.get_running_loop()
                with (
                    patch.object(va, "_start_audio_devices"),
                    patch.object(va.recorder, "stop"),
                    patch.object(va.player, "stop"),
                    patch.object(va, "_run_session", side_effect=failing_session),
                    patch("voice_assistant.genai.Client", return_value=MagicMock()),
                ):
                    main_task = asyncio.create_task(va._main())
                    for _ in range(30):
                        if va._auth_error_active:
                            break
                        await asyncio.sleep(0.01)

                    # Only a single failed attempt before parking on _credentials_event
                    self.assertEqual(attempts, ["bad-key"])
                    self.assertTrue(
                        any("Invalid GEMINI_API_KEY" in s for s in gui.statuses)
                    )

                    await va._reload_settings_async({"GEMINI_API_KEY": "good-key"})
                    await asyncio.wait_for(main_task, timeout=3.0)

            asyncio.run(scenario())
            self.assertEqual(attempts, ["bad-key", "good-key"])

    def test_get_audio_levels_all_visual_states(self):
        gui = _DummyGUI()
        with patch.object(config, "GEMINI_API_KEY", "test-key"):
            va = VoiceAssistant(gui)

        # No active session -> setup
        self.assertEqual(va.get_audio_levels()[2], "setup")

        va.current_session = object()
        self.assertEqual(va.get_audio_levels()[2], "listening")

        va.turn_ended_time = 123.0
        self.assertEqual(va.get_audio_levels()[2], "thinking")
        va.turn_ended_time = None

        va.is_turn_active = True
        self.assertEqual(va.get_audio_levels()[2], "user_speaking")
        va.is_turn_active = False

        va.ai_is_speaking = True
        self.assertEqual(va.get_audio_levels()[2], "speaking")
        va.ai_is_speaking = False

        va.recorder._input_level = 0.55
        va.mic_muted = True
        in_lvl, _, state = va.get_audio_levels()
        self.assertEqual(in_lvl, 0.0)
        self.assertEqual(state, "muted")

        va.mic_muted = False
        va._auth_error_active = True
        self.assertEqual(va.get_audio_levels()[2], "setup")

    def test_turn_complete_waits_for_player_drain_thought_filter_barge_in_and_transport_errors(self):
        gui = _DummyGUI()
        with patch.object(config, "GEMINI_API_KEY", "test-key"):
            va = VoiceAssistant(gui)

        # Turn 1: two audio chunks + thought part + visible text + turn_complete + go_away
        turn1 = [
            types.SimpleNamespace(
                server_content=types.SimpleNamespace(
                    model_turn=types.SimpleNamespace(
                        parts=[
                            types.SimpleNamespace(inline_data=None, text="secret reasoning", thought=True),
                            types.SimpleNamespace(
                                inline_data=types.SimpleNamespace(data=b"\x05\x00" * 30),
                                text=None,
                                thought=False,
                            ),
                            types.SimpleNamespace(
                                inline_data=types.SimpleNamespace(data=b"\x06\x00" * 30),
                                text=None,
                                thought=False,
                            ),
                        ]
                    ),
                    input_transcription=types.SimpleNamespace(text="hello"),
                    output_transcription=types.SimpleNamespace(text="still playing"),
                    interrupted=False,
                    turn_complete=True,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                session_resumption_update=None,
                go_away=types.SimpleNamespace(time_left="5s"),
            )
        ]

        class FakeSession:
            def __init__(self, turns):
                self.turns = turns

            async def receive(self):
                batch = self.turns.pop(0) if self.turns else []
                for msg in batch:
                    yield msg

            async def send_tool_response(self, function_responses):
                raise ConnectionError("ws dropped")

            async def send_realtime_input(self, **kwargs):
                raise ConnectionError("ws dropped")

        async def scenario():
            va._reconnect_event = asyncio.Event()
            session1 = FakeSession([turn1, []])
            va.current_session = session1

            with patch.object(voice_assistant.memory, "log_exchange"):
                await va._receive_audio(session1)

            # BUG 1: turn_complete must NOT clear ai_is_speaking while player still has buffered audio
            self.assertTrue(va.player.is_playing())
            self.assertTrue(va.ai_is_speaking)
            self.assertTrue(va._go_away_pending)
            self.assertFalse(va._reconnect_event.is_set())

            # BUG 2: "🔊 Mave is speaking" emitted only once on transition, not per chunk
            speaking_count = sum(1 for s in gui.statuses if s == "🔊 Mave is speaking")
            self.assertEqual(speaking_count, 1)

            # BUG 3: thought part was filtered out of transcripts
            self.assertFalse(any("secret reasoning" in txt for _, txt in gui.transcripts))

            # Once player drains, _ai_speaking_watchdog clears ai_is_speaking, restores idle status, and triggers deferred go_away
            va.player.clear()
            watchdog_task = asyncio.create_task(va._ai_speaking_watchdog())
            try:
                for _ in range(20):
                    if not va.ai_is_speaking:
                        break
                    await asyncio.sleep(0.05)
            finally:
                watchdog_task.cancel()
                await asyncio.gather(watchdog_task, return_exceptions=True)

            self.assertFalse(va.ai_is_speaking)
            self.assertFalse(va._go_away_pending)
            self.assertTrue(va._reconnect_event.is_set())
            self.assertEqual(gui.statuses[-1], va._idle_status())

            # BUG 4: Barge-in interrupted while is_turn_active=True preserves current_user_transcript
            va._reconnect_event.clear()
            va.is_turn_active = True
            va.current_user_transcript = "new barge-in speech"
            va.current_ai_transcript = "interrupted reply"
            barge_turn = [
                types.SimpleNamespace(
                    server_content=types.SimpleNamespace(
                        model_turn=None,
                        input_transcription=None,
                        output_transcription=None,
                        interrupted=True,
                        turn_complete=False,
                    ),
                    tool_call=None,
                    tool_call_cancellation=None,
                    session_resumption_update=None,
                    go_away=None,
                )
            ]
            session2 = FakeSession([barge_turn, []])
            va.current_session = session2
            with patch.object(voice_assistant.memory, "log_exchange") as log_mock:
                await va._receive_audio(session2)
                log_mock.assert_called_once_with("", "interrupted reply [interrupted]")
            self.assertEqual(va.current_user_transcript, "new barge-in speech")
            self.assertEqual(va.current_ai_transcript, "")

            # BUG 5: Transport errors in send_tool_response and _start_voice_turn trigger _force_reconnect cleanly
            va._reconnect_event.clear()
            fc = types.SimpleNamespace(id="c1", name="list_facts", args={})
            with patch("voice_assistant.handle_tool_call", return_value={"result": "ok"}):
                await va._execute_tool_calls(session2, [fc])
            self.assertTrue(va._reconnect_event.is_set())

            va._reconnect_event.clear()
            started = await va._start_voice_turn(session2, [b"\x01\x00" * 10])
            self.assertFalse(started)
            self.assertFalse(va.is_turn_active)
            self.assertTrue(va._reconnect_event.is_set())

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
