"""Tests for Developer Mode UI in gui.py and full Developer Mode wiring in main.py."""

import gc
import os
import tempfile
import threading
import time
import tkinter as tk
import types
import unittest
from unittest.mock import MagicMock, patch

import access_control
import coding_agent
import config
import dev_memory
import gui
import main
import memory
import self_heal
import settings_store
import tools_files


class TestDevUIAndMain(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root_dir = self._tmp.name
        self.proj_dir = os.path.join(self.root_dir, "demo_proj")
        self.proj_two = os.path.join(self.root_dir, "other_proj")
        self.sandbox = os.path.join(self.root_dir, "sandbox")
        os.makedirs(os.path.join(self.proj_dir, "src"), exist_ok=True)
        os.makedirs(self.proj_two, exist_ok=True)
        os.makedirs(self.sandbox, exist_ok=True)
        with open(os.path.join(self.proj_dir, "src", "app.py"), "w", encoding="utf-8") as f:
            f.write("print('hello')\n")

        self.dev_mem_path = os.path.join(self.root_dir, "dev_memory.json")
        self.dev_conv_path = os.path.join(self.root_dir, "dev_conversations.json")
        self.debug_mem_path = os.path.join(self.root_dir, "debug_memory.json")
        self.env_path = os.path.join(self.root_dir, ".env.test")
        self.asst_mem_path = os.path.join(self.root_dir, "memory.json")
        self.asst_conv_path = os.path.join(self.root_dir, "conversations.jsonl")

        self._orig_environ = os.environ.copy()
        self._orig_access = access_control.get_access_mode()
        self._orig_ws = config.CODING_WORKSPACE_DIR
        self._orig_ui_mode = config.UI_MODE
        self._orig_effort = coding_agent.get_coding_effort()
        self._orig_dev_active = coding_agent.is_dev_mode_active()
        self._orig_dev_cb = coding_agent.get_dev_chat_callback()
        self._orig_tx_cb = coding_agent.get_transcript_callback()
        self._orig_perm = access_control.get_permission_handler()
        self._orig_heal_status_cb = self_heal.get_status_callback()
        self._orig_heal_restart_cb = self_heal.get_restart_callback()

        os.environ.pop("MAVE_UI_MODE", None)
        os.environ.pop("MAVE_WORKSPACE_DIR", None)

        self._patches = [
            patch.object(dev_memory, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(dev_memory, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(config, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(config, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(config, "DEBUG_MEMORY_FILE", self.debug_mem_path),
            patch.object(self_heal, "DEBUG_MEMORY_FILE", self.debug_mem_path),
            patch.object(settings_store, "DEFAULT_ENV_PATH", self.env_path),
            patch.object(memory, "MEMORY_FILE", self.asst_mem_path),
            patch.object(memory, "CONVERSATION_LOG_FILE", self.asst_conv_path),
            patch.object(tools_files, "FILES_READ_ROOT", self.proj_dir),
            patch.object(tools_files, "FILES_WRITE_ROOT", self.proj_dir),
            patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox),
            patch.object(config, "CODING_WORKSPACE_DIR", self.proj_dir),
            patch.object(config, "UI_MODE", "assistant"),
            patch.object(config, "PTT_MODE", False),
            patch.object(config, "GEMINI_API_KEY", "test-key"),
        ]
        for p in self._patches:
            p.start()

        access_control.set_access_mode("full_control")
        coding_agent.set_coding_effort("medium")
        coding_agent.set_dev_mode_active(False)

    def tearDown(self):
        self_heal.set_status_callback(self._orig_heal_status_cb)
        self_heal.set_restart_callback(self._orig_heal_restart_cb)
        access_control.set_access_mode(self._orig_access)
        access_control.set_permission_handler(self._orig_perm)
        coding_agent.set_coding_effort(self._orig_effort)
        coding_agent.set_dev_mode_active(self._orig_dev_active)
        coding_agent.set_dev_chat_callback(self._orig_dev_cb)
        coding_agent.set_transcript_callback(self._orig_tx_cb)
        config.CODING_WORKSPACE_DIR = self._orig_ws
        config.UI_MODE = self._orig_ui_mode
        os.environ.clear()
        os.environ.update(self._orig_environ)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_gui_mode_switching_sidebar_selectors_and_dev_voice_controls(self):
        root = tk.Tk()
        root.withdraw()
        try:
            app = gui.VoiceAssistantGUI(root)
            if app._after_id is not None:
                root.after_cancel(app._after_id)
                app._after_id = None
            if app._anim_after_id is not None:
                root.after_cancel(app._anim_after_id)
                app._anim_after_id = None

            self.assertEqual(app.get_mode(), "assistant")
            self.assertTrue(bool(app.assistant_frame.winfo_manager()))
            self.assertFalse(bool(app.dev_frame.winfo_manager()))

            mode_events = []
            send_events = []
            new_chat_events = []
            select_chat_events = []
            delete_chat_events = []
            proj_events = []
            model_events = []
            effort_events = []
            perm_events = []
            mic_events = []
            ptt_mode_events = []
            ptt_active_events = []

            app.bind_mode_change(mode_events.append)
            app.bind_dev_send(send_events.append)
            app.bind_dev_new_chat(lambda: new_chat_events.append(True))
            app.bind_dev_select_chat(select_chat_events.append)
            app.bind_dev_delete_chat(delete_chat_events.append)
            app.bind_dev_project_change(proj_events.append)
            app.bind_dev_coding_model_change(model_events.append)
            app.bind_dev_effort_change(effort_events.append)
            app.bind_dev_permission_change(perm_events.append)
            app.bind_mic_toggle(lambda: mic_events.append(True))
            app.bind_ptt_mode(ptt_mode_events.append)
            app.bind_ptt_active(ptt_active_events.append)

            # Switch to Developer Mode via click
            app._handle_mode_click("developer")
            self.assertEqual(app.get_mode(), "developer")
            self.assertEqual(mode_events, ["developer"])
            self.assertFalse(bool(app.assistant_frame.winfo_manager()))
            self.assertTrue(bool(app.dev_frame.winfo_manager()))

            # Thread-safe set_mode back to assistant from worker thread
            t = threading.Thread(target=lambda: app.set_mode("assistant"), daemon=True)
            t.start()
            t.join(timeout=1.0)
            app.process_gui_queue()
            self.assertEqual(app.get_mode(), "assistant")

            app.set_mode("developer")
            self.assertEqual(app.get_mode(), "developer")

            # Sidebar: projects, file tree double-click, conversations (+ New Chat / select / delete)
            convs = [
                {"id": "c1", "title": "Fix Auth Bug", "project_dir": self.proj_dir, "messages": []},
                {"id": "c2", "title": "Add Tests", "project_dir": self.proj_dir, "messages": []},
            ]
            app.refresh_dev_sidebar(
                projects=[
                    {"path": self.proj_dir, "name": "demo_proj"},
                    {"path": self.proj_two, "name": "other_proj"},
                ],
                active_project=self.proj_dir,
                conversations=convs,
                active_conv_id="c1",
            )
            self.assertEqual(app.dev_conv_title_label.cget("text"), "Fix Auth Bug")

            # Verify file tree populated and double-clicking a file inserts rel_path
            file_item_id = next(
                iid for iid, info in app._dev_tree_paths.items() if info["rel_path"] == "src/app.py"
            )
            dir_item_id = next(
                iid for iid, info in app._dev_tree_paths.items() if info["rel_path"] == "src"
            )
            app.dev_file_tree.selection_set(dir_item_id)
            app._handle_dev_file_double_click()
            self.assertEqual(app.dev_composer_input.get("1.0", tk.END).strip(), "")

            app.dev_file_tree.selection_set(file_item_id)
            app._handle_dev_file_double_click()
            self.assertEqual(app.dev_composer_input.get("1.0", tk.END).strip(), "src/app.py")

            # Mousewheel bindings on file tree & conv list (Windows + Linux)
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.assertTrue(bool(app.dev_file_tree.bind(seq)))
                self.assertTrue(bool(app.dev_conv_canvas.bind(seq)))

            # New Chat, Select, Delete buttons
            app.dev_new_chat_btn.invoke()
            self.assertEqual(new_chat_events, [True])
            app._handle_dev_select_chat("c2")
            self.assertEqual(select_chat_events, ["c2"])
            app._handle_dev_delete_chat("c2")
            self.assertEqual(delete_chat_events, ["c2"])

            # Shift+Return inserts newline, Return submits
            app.dev_composer_input.delete("1.0", tk.END)
            app.dev_composer_input.insert("1.0", "Inspect")
            app._handle_dev_shift_return()
            app.dev_composer_input.insert(tk.INSERT, "src/app.py")
            app._handle_dev_send_event(types.SimpleNamespace(state=0))
            self.assertEqual(send_events, ["Inspect\nsrc/app.py"])
            self.assertEqual(app.dev_composer_input.get("1.0", tk.END).strip(), "")

            # Rich message rendering: code fences + modified-file badges + busy state
            app.set_dev_busy(True, "Thinking (High)...")
            self.assertEqual(str(app.dev_send_button.cget("state")), "disabled")
            self.assertEqual(app.dev_status_label.cget("text"), "Thinking (High)...")
            app.set_dev_busy(False, "Ready")
            self.assertEqual(str(app.dev_send_button.cget("state")), "normal")

            app.append_dev_message(
                "assistant",
                "Updated code:\n\n```python\ndef ok():\n    return True\n```",
                model="gemini-3-pro-preview",
                effort="high",
                modified_files=["src/app.py"],
            )
            chat_text = app.dev_chat_area.get("1.0", tk.END)
            self.assertIn("DEVELOPER AI", chat_text)
            self.assertIn("def ok():", chat_text)
            self.assertIn("Modified: src/app.py", chat_text)
            self.assertGreater(len(app.dev_chat_area.tag_ranges("dev_code")), 0)
            self.assertGreater(len(app.dev_chat_area.tag_ranges("dev_modified_badge")), 0)

            # Inline selectors: Model, Effort, Permission, Project
            app.dev_model_var.set("gemini-3-flash-preview")
            app._handle_dev_model_selected()
            self.assertEqual(model_events, ["gemini-3-flash-preview"])

            app.dev_effort_var.set("High")
            app._handle_dev_effort_selected()
            self.assertEqual(effort_events, ["high"])

            app.dev_permission_var.set("Restricted")
            app._handle_dev_permission_selected()
            self.assertEqual(perm_events, ["restricted"])
            self.assertEqual(access_control.get_access_mode(), "restricted")

            other_label = next(
                lbl for lbl, p in app._dev_project_display_to_path.items() if p == self.proj_two
            )
            app.dev_project_var.set(other_label)
            app._handle_dev_project_selected()
            self.assertEqual(proj_events, [os.path.abspath(self.proj_two)])

            # Voice controls in Dev Mode + reactive voice meter
            app.dev_mic_button.invoke()
            self.assertEqual(mic_events, [True])
            app.update_mic_button(True)
            app.process_gui_queue()
            self.assertIn("Unmute", app.dev_mic_button.cget("text"))

            app.dev_ptt_toggle_button.invoke()
            self.assertEqual(ptt_mode_events, [True])
            self.assertEqual(str(app.dev_ptt_hold_button.cget("state")), "normal")
            app._handle_ptt_press()
            app._handle_ptt_release()
            self.assertEqual(ptt_active_events, [True, False])

            # Animated Dev voice meter: consecutive frames advance _dev_phase, _dev_meter_bars,
            # and canvas coordinates across all 6 states (not static!)
            for state_name, expected_badge, levels in (
                ("speaking", "SPEAKING", (0.1, 0.85)),
                ("user_speaking", "MIC LIVE", (0.8, 0.05)),
                ("thinking", "THINKING", (0.0, 0.0)),
                ("listening", "LISTENING", (0.05, 0.0)),
                ("muted", "MUTED", (0.0, 0.0)),
                ("setup", "SETUP", (0.0, 0.0)),
            ):
                app.bind_audio_level_provider(
                    lambda lv=levels, st=state_name: (lv[0], lv[1], st)
                )
                app._animate_visualizer()
                if app._anim_after_id is not None:
                    root.after_cancel(app._anim_after_id)
                    app._anim_after_id = None
                self.assertEqual(app.dev_voice_badge.cget("text"), expected_badge)
                phase_1 = app._dev_phase
                bars_1 = list(app._dev_meter_bars)
                coords_1 = [app.dev_voice_canvas.coords(iid) for iid in app.dev_voice_canvas.find_all()]
                self.assertGreater(len(coords_1), 0)

                for _ in range(3):
                    app._animate_visualizer()
                    if app._anim_after_id is not None:
                        root.after_cancel(app._anim_after_id)
                        app._anim_after_id = None
                phase_2 = app._dev_phase
                bars_2 = list(app._dev_meter_bars)
                coords_2 = [app.dev_voice_canvas.coords(iid) for iid in app.dev_voice_canvas.find_all()]
                self.assertNotEqual(phase_1, phase_2, f"Phase did not advance in state {state_name}")
                self.assertNotEqual(bars_1, bars_2, f"Bars did not animate in state {state_name}")
                self.assertNotEqual(coords_1, coords_2, f"Canvas geometry stayed static in {state_name}")

            # Streamlined OptionsDialog removed Coding Model / Effort / Workspace (managed in Dev Mode)
            with (
                patch("gui.settings_store.load_settings", return_value={
                    "MAVE_ACCESS_MODE": "restricted",
                    "MAVE_PTT_SHORTCUT": "F8",
                }),
                patch("gui.access_control.get_access_mode", return_value="restricted"),
            ):
                dlg = app.open_options(initial_tab="models")
                self.assertFalse(hasattr(dlg, "effort_var"))
                self.assertFalse(hasattr(dlg, "coding_model_var"))
                self.assertFalse(hasattr(dlg, "workspace_var"))
                collected = dlg.collect_settings()
                self.assertNotIn("MAVE_CODING_EFFORT", collected)
                self.assertNotIn("MAVE_CODING_MODEL", collected)
                self.assertNotIn("MAVE_WORKSPACE_DIR", collected)
                dlg._on_cancel()

            app._on_close()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
            gc.collect()

    def test_main_full_developer_mode_wiring_isolated(self):
        fake_root = MagicMock()
        fake_gui = MagicMock()
        fake_va = MagicMock()
        fake_va.list_input_devices.return_value = [(None, "System Default")]

        # Pre-seed isolated project-scoped conversations
        c_old = dev_memory.create_conversation(project_dir=self.proj_dir, title="Existing Chat", set_active=False)
        c_other = dev_memory.create_conversation(project_dir=self.proj_two, title="Other Project Chat", set_active=False)
        proj_empty = os.path.join(self.root_dir, "empty_proj")
        os.makedirs(proj_empty, exist_ok=True)
        dev_memory.set_active_conversation_id(None)
        dev_memory.set_active_project(self.proj_dir)

        with (
            patch("main.tk.Tk", return_value=fake_root),
            patch("main.VoiceAssistantGUI", return_value=fake_gui),
            patch("main.VoiceAssistant", return_value=fake_va),
        ):
            main.main()

        fake_va.set_operation_mode.assert_called_with("assistant")
        self.assertFalse(coding_agent.is_dev_mode_active())
        # Fallback in _refresh_dev_workspace scopes to proj_dir and selects c_old (not c_other)
        self.assertEqual(dev_memory.get_active_conversation_id(), c_old["id"])
        last_sidebar_kwargs = fake_gui.refresh_dev_sidebar.call_args.kwargs
        self.assertEqual([c["id"] for c in last_sidebar_kwargs["conversations"]], [c_old["id"]])

        # Extract bound callbacks
        on_mode_change = fake_gui.bind_mode_change.call_args[0][0]
        on_dev_project = fake_gui.bind_dev_project_change.call_args[0][0]
        on_dev_model = fake_gui.bind_dev_coding_model_change.call_args[0][0]
        on_dev_effort = fake_gui.bind_dev_effort_change.call_args[0][0]
        on_dev_perm = fake_gui.bind_dev_permission_change.call_args[0][0]
        on_dev_new = fake_gui.bind_dev_new_chat.call_args[0][0]
        on_dev_select = fake_gui.bind_dev_select_chat.call_args[0][0]
        on_dev_delete = fake_gui.bind_dev_delete_chat.call_args[0][0]
        on_dev_send = fake_gui.bind_dev_send.call_args[0][0]

        # Mode switch -> developer
        on_mode_change("developer")
        fake_va.set_operation_mode.assert_called_with("developer")
        self.assertTrue(coding_agent.is_dev_mode_active())

        # Antigravity project-scoped conversation switching:
        # 1) Switching to proj_two scopes sidebar to [c_other] and selects c_other
        on_dev_project(self.proj_two)
        self.assertEqual(dev_memory.get_active_project(), os.path.abspath(self.proj_two))
        self.assertEqual(dev_memory.get_active_conversation_id(), c_other["id"])
        sidebar_two = fake_gui.refresh_dev_sidebar.call_args.kwargs
        self.assertEqual([c["id"] for c in sidebar_two["conversations"]], [c_other["id"]])
        self.assertEqual(fake_gui.render_dev_conversation.call_args[0][0]["id"], c_other["id"])

        # 2) Switching to proj_empty clears active_conversation_id -> None (New Chat view)
        on_dev_project(proj_empty)
        self.assertEqual(dev_memory.get_active_project(), os.path.abspath(proj_empty))
        self.assertIsNone(dev_memory.get_active_conversation_id())
        self.assertIsNone(fake_gui.render_dev_conversation.call_args[0][0])

        # 3) Sending in proj_empty auto-binds the created conversation to proj_empty
        send_empty_done = threading.Event()

        def fake_turn_for_empty(**kwargs):
            created = dev_memory.create_conversation(project_dir=kwargs.get("project_dir"), title="Empty Init")
            send_empty_done.set()
            return {
                "conversation_id": created["id"],
                "title": created["title"],
                "user_text": kwargs["task"],
                "assistant_text": "Initialized empty project.",
                "model": "gemini-2.5-pro",
                "effort": "medium",
                "modified_files": [],
                "denied_actions": [],
                "error": None,
            }

        with patch("main.coding_agent.run_dev_chat_turn", side_effect=fake_turn_for_empty) as empty_run_mock:
            on_dev_send("Bootstrap proj_empty")
            self.assertTrue(send_empty_done.wait(timeout=2.0))
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if dev_memory.list_conversations(proj_empty):
                    break
                time.sleep(0.01)
        self.assertEqual(empty_run_mock.call_args.kwargs["project_dir"], os.path.abspath(proj_empty))
        self.assertIsNone(empty_run_mock.call_args.kwargs["conversation_id"])
        self.assertEqual(len(dev_memory.list_conversations(proj_empty)), 1)

        # 4) Switching back to proj_dir restores c_old
        on_dev_project(self.proj_dir)
        self.assertEqual(dev_memory.get_active_conversation_id(), c_old["id"])

        # Inline selectors
        on_dev_model("gemini-3-pro-preview")
        fake_va.set_coding_model.assert_called_with("gemini-3-pro-preview")
        on_dev_effort("high")
        fake_va.set_coding_effort.assert_called_with("high")
        self.assertEqual(coding_agent.get_coding_effort(), "high")
        on_dev_perm("restricted")
        self.assertEqual(access_control.get_access_mode(), "restricted")
        on_dev_perm("full_control")

        # New chat (bound to active project proj_dir), select chat, delete chat fallback
        on_dev_new()
        new_cid = dev_memory.get_active_conversation_id()
        self.assertNotEqual(new_cid, c_old["id"])
        self.assertEqual(dev_memory.get_conversation(new_cid)["project_dir"], os.path.abspath(self.proj_dir))
        on_dev_select(c_old["id"])
        self.assertEqual(dev_memory.get_active_conversation_id(), c_old["id"])
        on_dev_delete(c_old["id"])
        self.assertEqual(dev_memory.get_active_conversation_id(), new_cid)

        # Dev chat send spawns background worker calling run_dev_chat_turn
        dev_turn_done = threading.Event()
        fake_turn_result = {
            "conversation_id": new_cid,
            "title": "Check main.py",
            "user_text": "Check main.py",
            "assistant_text": "Looks good.",
            "model": "gemini-3-pro-preview",
            "effort": "high",
            "modified_files": ["src/app.py"],
            "denied_actions": [],
            "error": None,
        }

        def fake_run_turn(**kwargs):
            if callable(kwargs.get("on_status")):
                kwargs["on_status"]("Thinking (High)...")
            dev_turn_done.set()
            return fake_turn_result

        with patch("main.coding_agent.run_dev_chat_turn", side_effect=fake_run_turn) as run_mock:
            on_dev_send("Check main.py")
            self.assertTrue(dev_turn_done.wait(timeout=2.0))
            # Give worker thread a moment to post append_dev_message + set_dev_busy(False)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if any(call.args == (False, "Ready") for call in fake_gui.set_dev_busy.call_args_list):
                    break
                time.sleep(0.01)

        run_mock.assert_called_once()
        fake_gui.append_dev_message.assert_any_call("user", "Check main.py")
        fake_gui.append_dev_message.assert_any_call(
            "assistant",
            "Looks good.",
            model="gemini-3-pro-preview",
            effort="high",
            modified_files=["src/app.py"],
        )

        # Voice dev chat callback wiring (turn_complete + voice_transcript dedup)
        dev_cb = coding_agent.get_dev_chat_callback()
        self.assertIsNotNone(dev_cb)
        fake_gui.append_dev_message.reset_mock()
        dev_cb({
            "type": "voice_transcript",
            "conversation_id": new_cid,
            "user_text": "dup",
            "assistant_text": "dup",
            "logged_by_coding_tool": True,
        })
        fake_gui.append_dev_message.assert_not_called()

        dev_cb({
            "type": "voice_transcript",
            "conversation_id": new_cid,
            "user_text": "Hello voice",
            "assistant_text": "Hi developer",
            "interrupted": False,
            "logged_by_coding_tool": False,
        })
        fake_gui.append_dev_message.assert_any_call("user", "Hello voice")
        fake_gui.append_dev_message.assert_any_call("assistant", "Hi developer", model="Voice Live")

        # Verify Assistant & Self-Heal memory files were never created during the whole main.py session
        self.assertFalse(os.path.exists(self.asst_mem_path))
        self.assertFalse(os.path.exists(self.asst_conv_path))
        self.assertFalse(os.path.exists(self.debug_mem_path))


if __name__ == "__main__":
    unittest.main()
