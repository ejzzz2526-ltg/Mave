"""Tests for gui.py (streamlined UI, OptionsDialog, permission prompt) and main.py wiring."""

import gc
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

import access_control
import gui
import main


class TestGuiAndMain(unittest.TestCase):
    def test_select_mono_font_family_os_fallbacks(self):
        fake_root = MagicMock()
        with patch("gui.tkfont.families", return_value=["DejaVu Sans Mono", "Arial"]):
            self.assertEqual(gui.select_mono_font_family(fake_root, "linux"), "DejaVu Sans Mono")
        with patch("gui.tkfont.families", return_value=["Consolas", "Arial"]):
            self.assertEqual(gui.select_mono_font_family(fake_root, "win32"), "Consolas")
        with patch("gui.tkfont.families", return_value=["Menlo"]):
            self.assertEqual(gui.select_mono_font_family(fake_root, "darwin"), "Menlo")

        fake_named = MagicMock()
        fake_named.actual.return_value = "Courier"
        with (
            patch("gui.tkfont.families", return_value=[]),
            patch("gui.tkfont.nametofont", return_value=fake_named),
        ):
            self.assertEqual(gui.select_mono_font_family(fake_root, "linux"), "Courier")

    def test_sanitize_display_text_linux_vs_windows(self):
        sample = "🎤 Listening ⚠️ Check 🔔 Reminder"
        self.assertEqual(gui.sanitize_display_text(sample, allow_emoji=True), sample)
        linux_clean = gui.sanitize_display_text(sample, allow_emoji=False)
        self.assertEqual(linux_clean, "[MIC] Listening [!] Check [REMINDER] Reminder")
        self.assertTrue(all(ord(ch) <= 0xFFFF for ch in linux_clean))

        ptt_clean = gui.sanitize_display_text("🎙️ Hold PTT to talk", allow_emoji=False)
        self.assertEqual(ptt_clean, "[PTT] Hold PTT to talk")

        opt_clean = gui.sanitize_display_text("⚙ Options 🔒 🛡 🔑 🤖 ✅ ❌", allow_emoji=False)
        self.assertEqual(opt_clean, "Options [LOCK] [SHIELD] [KEY] [AI] [OK] [X]")
        self.assertEqual(gui.sanitize_display_text("⚙", allow_emoji=False), "[OPT]")
        self.assertTrue(all(ord(ch) <= 0xFFFF for ch in opt_clean))

    def test_streamlined_gui_options_dialog_and_close_shutdown(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with (
                patch.object(gui.config, "PTT_MODE", False),
                patch.object(gui.config, "GEMINI_API_KEY", ""),
                patch.object(gui.config, "GEMINI_VOICE_NAME", "Pulcherrima"),
            ):
                app = gui.VoiceAssistantGUI(root)

                # Voice and Mic selectors were moved out of the main window into OptionsDialog
                self.assertFalse(hasattr(app, "voice_combo"))
                self.assertFalse(hasattr(app, "device_combo"))
                self.assertTrue(hasattr(app, "options_button"))
                self.assertTrue(hasattr(app, "summary_label"))
                self.assertTrue(hasattr(app, "setup_banner"))
                self.assertTrue(hasattr(app, "visualizer"))
                self.assertIsInstance(app.visualizer, gui.SpeakingVisualizer)

                mic_cb = MagicMock()
                text_cb = MagicMock()
                ptt_mode_cb = MagicMock()
                ptt_active_cb = MagicMock()
                shutdown_cb = MagicMock()
                options_save_cb = MagicMock()
                device_refresh_cb = MagicMock(return_value=[(None, "System Default"), (2, "USB Mic")])

                app.bind_mic_toggle(mic_cb)
                app.bind_send_text(text_cb)
                app.bind_ptt_mode(ptt_mode_cb)
                app.bind_ptt_active(ptt_active_cb)
                app.bind_shutdown(shutdown_cb)
                app.bind_options_save(options_save_cb)
                app.bind_device_refresh(device_refresh_cb)

                # Text submission clears input and triggers send callback
                app.text_input.insert(0, "  hello mave  ")
                app._submit_text()
                text_cb.assert_called_once_with("hello mave")
                self.assertEqual(app.text_input.get(), "")

                # PTT toggle enables hold button and fires ptt_active on press/release
                app._handle_ptt_toggle()
                ptt_mode_cb.assert_called_once_with(True)
                app._handle_ptt_press()
                ptt_active_cb.assert_called_with(True)
                app._handle_ptt_release()
                ptt_active_cb.assert_called_with(False)

                # Queue updates for devices, voice, transcript (incl. Coder tag), and reminder
                app.set_input_devices([(None, "System Default"), (2, "USB Mic")])
                app.set_selected_voice("Kore")
                app.add_transcript("You", "hi")
                app.add_transcript("Coder (gemini-2.5-pro)", "def ok(): pass")
                app.notify_reminder("Take break")
                app.update_settings_state(
                    {
                        "GEMINI_API_KEY": "",
                        "MAVE_LIVE_MODEL": "gemini-2.5-flash-native-audio-preview-12-2025",
                        "MAVE_CODING_MODEL": "gemini-2.5-pro",
                        "MAVE_ACCESS_MODE": "restricted",
                        "MAVE_VOICE_NAME": "Kore",
                        "MAVE_PTT_MODE": True,
                    }
                )
                if app._after_id is not None:
                    root.after_cancel(app._after_id)
                    app._after_id = None
                app.process_gui_queue()
                self.assertEqual(app._device_display_to_id["2: USB Mic"], 2)
                self.assertIn("Kore", app.summary_label.cget("text"))
                self.assertIn("Restricted", app.summary_label.cget("text"))
                self.assertIn("You: hi", app.transcript_area.get("1.0", tk.END))
                self.assertIn("Coder (gemini-2.5-pro): def ok(): pass", app.transcript_area.get("1.0", tk.END))
                self.assertIn("Reminder: Take break", app.status_label.cget("text"))
                self.assertTrue(bool(app.setup_banner.winfo_manager()))

                # Open OptionsDialog (mocking load_settings so real .env is untouched)
                fake_initial = {
                    "GEMINI_API_KEY": "",
                    "SPOTIFY_CLIENT_ID": "",
                    "SPOTIFY_CLIENT_SECRET": "",
                    "SPOTIFY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
                    "MAVE_DEBUG": False,
                    "MAVE_VOICE_NAME": "Kore",
                    "MAVE_INPUT_DEVICE": "",
                    "MAVE_LIVE_MODEL": "gemini-2.5-flash-native-audio-preview-12-2025",
                    "MAVE_CODING_MODEL": "gemini-2.5-pro",
                    "MAVE_ACCESS_MODE": "with_permission",
                    "MAVE_WORKSPACE_DIR": "/tmp/ws",
                    "MAVE_PTT_MODE": False,
                    "MAVE_BARGE_IN": False,
                    "MAVE_REMINDER_AUDIO": True,
                }
                with (
                    patch("gui.settings_store.load_settings", return_value=fake_initial),
                    patch("gui.access_control.get_access_mode", return_value="with_permission"),
                ):
                    dlg = app.open_options(initial_tab="audio")

                self.assertIsNotNone(dlg)
                self.assertTrue(hasattr(dlg, "voice_combo"))
                self.assertTrue(hasattr(dlg, "device_combo"))
                self.assertTrue(hasattr(dlg, "live_model_combo"))
                self.assertTrue(hasattr(dlg, "refresh_models_button"))
                self.assertTrue(hasattr(dlg, "ptt_shortcut_entry"))
                self.assertTrue(hasattr(dlg, "ptt_record_button"))
                self.assertTrue(hasattr(dlg, "ptt_clear_button"))
                for removed_attr in (
                    "coding_model_combo",
                    "coding_model_var",
                    "effort_combo",
                    "effort_var",
                    "workspace_entry",
                    "workspace_var",
                ):
                    self.assertFalse(hasattr(dlg, removed_attr), f"Removed field {removed_attr} still present")
                self.assertEqual(set(dlg.access_radios.keys()), set(access_control.ACCESS_MODES))

                # Select Voice, Mic device, Access mode, API key, and PTT shortcut inside OptionsDialog
                dlg.voice_var.set("Puck (Upbeat)")
                dlg.device_var.set("2: USB Mic")
                dlg.access_mode_var.set("full_control")
                dlg.gemini_key_var.set("AIzaTestKey123")
                dlg.ptt_shortcut_var.set("ctrl+space")
                dlg.barge_in_var.set(True)
                dlg.save_and_apply()

                options_save_cb.assert_called_once()
                saved_payload = options_save_cb.call_args[0][0]
                self.assertEqual(saved_payload["MAVE_VOICE_NAME"], "Puck")
                self.assertEqual(saved_payload["MAVE_INPUT_DEVICE"], "2")
                self.assertEqual(saved_payload["MAVE_ACCESS_MODE"], "full_control")
                self.assertEqual(saved_payload["GEMINI_API_KEY"], "AIzaTestKey123")
                self.assertEqual(saved_payload["MAVE_PTT_SHORTCUT"], "Control+Space")
                self.assertTrue(saved_payload["MAVE_BARGE_IN"])
                for removed_key in ("MAVE_CODING_MODEL", "MAVE_CODING_EFFORT", "MAVE_WORKSPACE_DIR"):
                    self.assertNotIn(removed_key, saved_payload)

                # Window close invokes shutdown callback and cancels animation/queue timers
                app._on_close()
                shutdown_cb.assert_called_once()
                self.assertIsNone(app._anim_after_id)
                self.assertIsNone(app._after_id)
                self.assertIsNone(app._reminder_reset_id)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()

    def test_visualizer_states_audio_provider_and_clean_teardown(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with patch.object(gui.config, "PTT_MODE", False):
                app = gui.VoiceAssistantGUI(root)

            # SpeakingVisualizer renders all 6 states and clamps invalid levels safely
            for state, expected_badge in (
                ("speaking", "SPEAKING"),
                ("user_speaking", "MIC LIVE"),
                ("thinking", "THINKING"),
                ("listening", "LISTENING"),
                ("muted", "MUTED"),
                ("setup", "SETUP"),
            ):
                app.bind_audio_level_provider(lambda s=state: (0.4, 0.7, s))
                if app._anim_after_id is not None:
                    root.after_cancel(app._anim_after_id)
                    app._anim_after_id = None
                app._animate_visualizer()
                self.assertEqual(app.visualizer.visual_state, state)
                self.assertEqual(app.state_pill.cget("text"), expected_badge)
                self.assertGreater(len(app.visualizer.find_all()), 0)

            app.visualizer.update_levels(float("nan"), 9.5, "unknown_state")
            self.assertEqual(app.visualizer.input_level, 0.0)
            self.assertEqual(app.visualizer.output_level, 1.0)
            self.assertEqual(app.visualizer.visual_state, "listening")

            # Active permission dialog is destroyed cleanly on _on_close
            dummy_perm_dlg = tk.Toplevel(root)
            app._active_permission_dialogs.add(dummy_perm_dlg)
            with patch.object(dummy_perm_dlg, "destroy", wraps=dummy_perm_dlg.destroy) as destroy_spy:
                app._on_close()
                destroy_spy.assert_called_once()
            self.assertEqual(len(app._active_permission_dialogs), 0)
            self.assertIsNone(app._anim_after_id)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()
            gc.collect()

    def test_reminder_tag_fix_options_snapshot_and_mousewheel_bindings(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with patch.object(gui.config, "PTT_MODE", False):
                app = gui.VoiceAssistantGUI(root)
            if app._after_id is not None:
                root.after_cancel(app._after_id)
                app._after_id = None

            # BUG 1 fix: speaker_reminder only for actual reminders, not ordinary "reminder" words
            app.add_transcript("Mave", "I set a reminder for 5 PM.")
            app.add_transcript("You", "Please set a reminder.")
            app.add_transcript("Mave", "(Reminder) Stretch now")
            app.add_transcript("Reminder", "Drink water")
            app.process_gui_queue()

            reminder_ranges = app.transcript_area.tag_ranges("speaker_reminder")
            reminder_tagged = "".join(
                app.transcript_area.get(reminder_ranges[i], reminder_ranges[i + 1])
                for i in range(0, len(reminder_ranges), 2)
            )
            self.assertIn("Mave: (Reminder) Stretch now", reminder_tagged)
            self.assertIn("Reminder: Drink water", reminder_tagged)
            self.assertNotIn("I set a reminder for 5 PM", reminder_tagged)
            self.assertNotIn("Please set a reminder", reminder_tagged)

            # BUG 3 fix: live settings snapshot overrides stale disk settings (incl. input_device=0)
            app.set_input_devices([(None, "System Default"), (0, "Default Mic"), (2, "USB Mic")])
            app.process_gui_queue()
            disk_settings = {
                "GEMINI_API_KEY": "disk-key",
                "SPOTIFY_CLIENT_ID": "",
                "SPOTIFY_CLIENT_SECRET": "",
                "SPOTIFY_REDIRECT_URI": "http://127.0.0.1:8888/callback",
                "MAVE_DEBUG": False,
                "MAVE_VOICE_NAME": "Pulcherrima",
                "MAVE_INPUT_DEVICE": "2",
                "MAVE_LIVE_MODEL": "gemini-2.5-flash-native-audio-preview-12-2025",
                "MAVE_CODING_MODEL": "gemini-2.5-pro",
                "MAVE_ACCESS_MODE": "with_permission",
                "MAVE_WORKSPACE_DIR": "/disk/ws",
                "MAVE_PTT_MODE": False,
                "MAVE_BARGE_IN": False,
                "MAVE_REMINDER_AUDIO": True,
            }
            live_snapshot = {
                "voice_name": "Kore",
                "live_model": "gemini-2.0-flash-live-001",
                "coding_model": "gemini-2.5-flash",
                "input_device": 0,
                "ptt_mode": True,
                "ptt_shortcut": "Control+Space",
                "barge_in_enabled": True,
                "reminder_audio_enabled": False,
                "access_mode": "full_control",
                "workspace_dir": "/live/ws",
            }
            app.bind_settings_snapshot(lambda: live_snapshot)
            with (
                patch("gui.settings_store.load_settings", return_value=disk_settings),
                patch("gui.access_control.get_access_mode", return_value="with_permission"),
            ):
                dlg = app.open_options(initial_tab="audio")

            self.assertEqual(dlg.voice_var.get(), "Kore (Firm)")
            self.assertEqual(dlg.device_var.get(), "0: Default Mic")
            self.assertEqual(dlg.live_model_var.get(), "gemini-2.0-flash-live-001")
            self.assertEqual(dlg.ptt_shortcut_var.get(), "Control+Space")
            self.assertTrue(dlg.ptt_var.get())
            self.assertTrue(dlg.barge_in_var.get())
            self.assertFalse(dlg.reminder_audio_var.get())
            self.assertEqual(dlg.access_mode_var.get(), "full_control")

            # BUG 2 fix: mouse-wheel bindings on scrollable tabs (Windows & Linux) skipping Combobox
            self.assertTrue(bool(dlg.voice_combo.winfo_parent()))
            tab_canvas = next(
                w for w in dlg.notebook.winfo_children()[0].winfo_children() if isinstance(w, tk.Canvas)
            )
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.assertTrue(bool(tab_canvas.bind(seq)), f"Missing {seq} binding on Options tab canvas")
                self.assertFalse(bool(dlg.voice_combo.bind(seq)), f"Combobox should not bind {seq}")

            app._on_close()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()

    def test_thread_safe_permission_prompt_allow_deny_and_close(self):
        root = tk.Tk()
        root.withdraw()
        try:
            app = gui.VoiceAssistantGUI(root)

            def run_prompt_from_worker(click_allow: bool) -> bool:
                result = {}

                def worker():
                    result["val"] = app.request_permission_prompt("Write file 'a.txt'", "Target: /tmp/a.txt")

                t = threading.Thread(target=worker, daemon=True)
                t.start()

                def click_dialog():
                    children = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
                    target_text = "Allow" if click_allow else "Deny"
                    for dlg in children:
                        for sub in dlg.winfo_children():
                            if isinstance(sub, tk.Frame):
                                for btn in sub.winfo_children():
                                    if isinstance(btn, tk.Button) and btn.cget("text") == target_text:
                                        btn.invoke()
                                        return
                    if t.is_alive():
                        root.after(20, click_dialog)

                root.after(30, click_dialog)
                deadline = time.time() + 3.0
                while t.is_alive() and time.time() < deadline:
                    if app._after_id is not None:
                        root.after_cancel(app._after_id)
                        app._after_id = None
                    app.process_gui_queue()
                    root.update()
                    time.sleep(0.01)
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive(), "Permission prompt worker did not finish in time")
                return result.get("val")

            self.assertTrue(run_prompt_from_worker(True))
            self.assertFalse(run_prompt_from_worker(False))

            # Closing GUI returns False cleanly without blocking
            app._on_close()
            self.assertFalse(app.request_permission_prompt("Blocked", "Closing"))
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()

    def test_main_entrypoint_wires_gui_and_assistant_without_touching_real_env(self):
        fake_root = MagicMock()
        fake_gui = MagicMock()
        fake_va = MagicMock()
        fake_va.list_input_devices.return_value = [(None, "System Default")]
        fake_settings = {
            "GEMINI_API_KEY": "",
            "MAVE_ACCESS_MODE": "with_permission",
        }
        saved_settings = {
            "GEMINI_API_KEY": "new-key",
            "MAVE_ACCESS_MODE": "full_control",
        }

        with (
            patch("main.settings_store.load_settings", return_value=fake_settings) as load_mock,
            patch("main.settings_store.save_settings", return_value=saved_settings) as save_mock,
            patch("main.access_control.set_access_mode") as set_mode_mock,
            patch("main.access_control.set_permission_handler") as set_perm_mock,
            patch("main.coding_agent.set_transcript_callback") as set_coder_cb_mock,
            patch("main.self_heal.set_status_callback") as set_heal_status_mock,
            patch("main.self_heal.set_restart_callback") as set_heal_restart_mock,
            patch("main.tk.Tk", return_value=fake_root),
            patch("main.VoiceAssistantGUI", return_value=fake_gui),
            patch("main.VoiceAssistant", return_value=fake_va),
        ):
            main.main()

            load_mock.assert_called_once()
            set_mode_mock.assert_called_with("with_permission")
            set_perm_mock.assert_called_once_with(fake_gui.request_permission_prompt)
            set_coder_cb_mock.assert_called_once_with(fake_gui.add_transcript)
            set_heal_status_mock.assert_called_once()
            set_heal_restart_mock.assert_called_once()

            # Verify self_heal status & restart callbacks route cleanly to GUI
            on_heal_status = set_heal_status_mock.call_args[0][0]
            on_heal_restart = set_heal_restart_mock.call_args[0][0]
            on_heal_status("Self-healing: running tests...")
            fake_gui.update_status.assert_called()
            fake_gui.set_dev_busy.assert_called_with(True, "Self-healing: running tests...")
            on_heal_status("")
            fake_gui.set_dev_busy.assert_called_with(False, "Ready")
            on_heal_restart()
            fake_gui.schedule_restart.assert_called_once()

            fake_gui.bind_mic_toggle.assert_called_once_with(fake_va.toggle_mic)
            fake_gui.bind_send_text.assert_called_once_with(fake_va.send_text_message)
            fake_gui.bind_voice_change.assert_called_once_with(fake_va.set_voice)
            fake_gui.bind_device_change.assert_called_once_with(fake_va.set_input_device)
            fake_gui.bind_ptt_mode.assert_called_once_with(fake_va.set_ptt_mode)
            fake_gui.bind_ptt_active.assert_called_once_with(fake_va.set_ptt_active)
            fake_gui.bind_device_refresh.assert_called_once_with(fake_va.list_input_devices)
            fake_gui.bind_audio_level_provider.assert_called_once_with(fake_va.get_audio_levels)
            fake_gui.bind_settings_snapshot.assert_called_once_with(fake_va.get_settings_snapshot)
            fake_gui.bind_shutdown.assert_called_once_with(fake_va.shutdown)
            fake_gui.bind_options_save.assert_called_once()
            fake_gui.set_input_devices.assert_called_once_with([(None, "System Default")])
            fake_gui.update_settings_state.assert_called_once_with(fake_settings)

            # Missing GEMINI_API_KEY schedules auto-opening Options on the API Keys tab
            fake_root.after.assert_called_once()
            after_delay, after_fn = fake_root.after.call_args[0]
            self.assertEqual(after_delay, 150)
            after_fn()
            fake_gui.open_options.assert_called_once_with(initial_tab="api")

            # Bound options save callback persists, updates access_control, reloads assistant, updates GUI
            on_save_cb = fake_gui.bind_options_save.call_args[0][0]
            on_save_cb({"GEMINI_API_KEY": "new-key", "MAVE_ACCESS_MODE": "full_control"})
            save_mock.assert_called_once_with({"GEMINI_API_KEY": "new-key", "MAVE_ACCESS_MODE": "full_control"})
            set_mode_mock.assert_called_with("full_control")
            fake_va.reload_settings.assert_called_once_with(saved_settings)
            fake_gui.update_settings_state.assert_called_with(saved_settings)

            fake_va.start.assert_called_once()
            fake_root.mainloop.assert_called_once()

    def test_ptt_shortcut_record_clear_global_debounce_entry_guard_and_restart(self):
        import types

        root = tk.Tk()
        root.withdraw()
        try:
            with (
                patch.object(gui.config, "PTT_MODE", True),
                patch.object(gui.config, "PTT_SHORTCUT", "F8"),
            ):
                app = gui.VoiceAssistantGUI(root)
                if app._after_id is not None:
                    root.after_cancel(app._after_id)
                    app._after_id = None
                if app._anim_after_id is not None:
                    root.after_cancel(app._anim_after_id)
                    app._anim_after_id = None

                ptt_events = []
                app.bind_ptt_active(ptt_events.append)
                self.assertIn("[F8]", app.ptt_hold_button.cget("text"))
                self.assertIn("[F8]", app.dev_ptt_hold_button.cget("text"))

                # Global KeyPress F8 triggers PTT press; rapid X11 auto-repeat KeyRelease+KeyPress stays active
                app._ptt_release_delay_ms = 35
                res = app._on_global_ptt_key_press(
                    types.SimpleNamespace(keysym="F8", state=0, widget=app.root)
                )
                self.assertEqual(res, "break")
                self.assertEqual(ptt_events, [True])

                # Simulated X11 auto-repeat: KeyRelease immediately followed (<35ms) by KeyPress
                app._on_global_ptt_key_release(
                    types.SimpleNamespace(keysym="F8", state=0, widget=app.root)
                )
                app._on_global_ptt_key_press(
                    types.SimpleNamespace(keysym="F8", state=0, widget=app.root)
                )
                deadline = time.time() + 0.08
                while time.time() < deadline:
                    root.update()
                    time.sleep(0.005)
                # Still held because auto-repeat cancelled the release timer
                self.assertEqual(ptt_events, [True])
                self.assertTrue(app._ptt_held)

                # Actual release waits past debounce and then fires False once
                app._on_global_ptt_key_release(
                    types.SimpleNamespace(keysym="F8", state=0, widget=app.root)
                )
                deadline = time.time() + 0.5
                while app._ptt_held and time.time() < deadline:
                    root.update()
                    time.sleep(0.005)
                self.assertEqual(ptt_events, [True, False])

                # Entry/Text widget guard: bare letter/space does NOT hijack typing inside Entry/Text,
                # whereas F-keys and Control/Alt combos DO work inside Entry/Text.
                app.update_settings_state({"MAVE_PTT_SHORTCUT": "t"})
                app.process_gui_queue()
                self.assertIn("[t]", app.ptt_hold_button.cget("text"))
                res_in_entry = app._on_global_ptt_key_press(
                    types.SimpleNamespace(keysym="t", state=0, widget=app.text_input)
                )
                self.assertIsNone(res_in_entry)
                self.assertFalse(app._ptt_held)

                app.update_settings_state({"MAVE_PTT_SHORTCUT": "Control+Space"})
                app.process_gui_queue()
                res_ctrl_in_text = app._on_global_ptt_key_press(
                    types.SimpleNamespace(keysym="space", state=0x0004, widget=app.dev_composer_input)
                )
                self.assertEqual(res_ctrl_in_text, "break")
                self.assertTrue(app._ptt_held)
                app._ptt_release_delay_ms = 0
                app._on_global_ptt_key_release(
                    types.SimpleNamespace(keysym="space", state=0x0004, widget=app.dev_composer_input)
                )
                self.assertFalse(app._ptt_held)

                # OptionsDialog Record Key..., Escape cancel, Clear, and Refresh Models -> dev_model_combo sync
                with (
                    patch("gui.settings_store.load_settings", return_value={"GEMINI_API_KEY": "AIzaFakeKey", "MAVE_PTT_SHORTCUT": "F8"}),
                    patch("gui.access_control.get_access_mode", return_value="with_permission"),
                    patch("gui.settings_store.fetch_available_models", return_value=(["gemini-live-test"], ["gemini-code-test"])) as fetch_mock,
                ):
                    dlg = app.open_options(initial_tab="audio")
                    dlg._start_ptt_key_record()
                    self.assertTrue(dlg._recording_ptt_key)
                    # Modifier-only press keeps recording active
                    dlg._on_ptt_record_keypress(types.SimpleNamespace(keysym="Control_L", state=0x0004))
                    self.assertTrue(dlg._recording_ptt_key)
                    # Combo press records normalized shortcut
                    dlg._on_ptt_record_keypress(types.SimpleNamespace(keysym="t", state=0x0008))
                    self.assertFalse(dlg._recording_ptt_key)
                    self.assertEqual(dlg.ptt_shortcut_var.get(), "Alt+t")
                    # Escape cancels recording without changing value
                    dlg._start_ptt_key_record()
                    dlg._on_ptt_record_keypress(types.SimpleNamespace(keysym="Escape", state=0))
                    self.assertFalse(dlg._recording_ptt_key)
                    self.assertEqual(dlg.ptt_shortcut_var.get(), "Alt+t")
                    # Clear empties shortcut
                    dlg._clear_ptt_shortcut()
                    self.assertEqual(dlg.ptt_shortcut_var.get(), "")

                    # Refresh Models updates Developer Mode's dev_model_combo
                    dlg._refresh_models()
                    deadline = time.time() + 2.0
                    while "gemini-code-test" not in list(app.dev_model_combo.cget("values")) and time.time() < deadline:
                        app.process_gui_queue()
                        root.update()
                        time.sleep(0.01)
                    fetch_mock.assert_called_once_with("AIzaFakeKey")
                    self.assertIn("gemini-code-test", list(app.dev_model_combo.cget("values")))
                    dlg._on_cancel()

                # Thread-safe schedule_restart shuts down cleanly and calls self_heal.restart_process
                with patch("gui.self_heal.restart_process") as restart_mock:
                    t = threading.Thread(
                        target=lambda: app.schedule_restart(main_script_path="/tmp/mave_main.py", delay_ms=10),
                        daemon=True,
                    )
                    t.start()
                    t.join(timeout=1.0)
                    app.process_gui_queue()
                    deadline = time.time() + 1.5
                    while not restart_mock.called and time.time() < deadline:
                        try:
                            root.update()
                        except tk.TclError:
                            break
                        time.sleep(0.01)
                    restart_mock.assert_called_once_with(main_script_path="/tmp/mave_main.py")
                    self.assertTrue(app._closing)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()


if __name__ == "__main__":
    unittest.main()
