"""Tests for Developer Mode in coding_agent.py, tools_registry.py, and voice_assistant.py."""

import asyncio
import os
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

from google.genai import types as genai_types

import access_control
import coding_agent
import config
import dev_memory
import memory
import tools_files
import tools_registry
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


class TestDevEngine(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.proj_dir = os.path.join(self.root, "repo")
        self.sandbox = os.path.join(self.root, "sandbox")
        os.makedirs(self.proj_dir, exist_ok=True)
        os.makedirs(self.sandbox, exist_ok=True)

        self.dev_mem_path = os.path.join(self.root, "dev_memory.json")
        self.dev_conv_path = os.path.join(self.root, "dev_conversations.json")
        self.asst_mem_path = os.path.join(self.root, "memory.json")
        self.asst_conv_path = os.path.join(self.root, "conversations.jsonl")
        self.asst_db_path = os.path.join(self.root, "conversations.fts.db")

        self._orig_mode = access_control.get_access_mode()
        self._orig_ws = config.CODING_WORKSPACE_DIR
        self._orig_effort = coding_agent.get_coding_effort()
        self._orig_dev_active = coding_agent.is_dev_mode_active()
        self._orig_dev_cb = coding_agent.get_dev_chat_callback()
        self._orig_tx_cb = coding_agent.get_transcript_callback()
        self._orig_ui_mode = config.UI_MODE

        self._patches = [
            patch.object(dev_memory, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(dev_memory, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(config, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(config, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(memory, "MEMORY_FILE", self.asst_mem_path),
            patch.object(memory, "CONVERSATION_LOG_FILE", self.asst_conv_path),
            patch.object(tools_files, "FILES_READ_ROOT", self.proj_dir),
            patch.object(tools_files, "FILES_WRITE_ROOT", self.proj_dir),
            patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox),
            patch.object(config, "CODING_WORKSPACE_DIR", self.proj_dir),
            patch.object(config, "GEMINI_API_KEY", "test-dev-key"),
            patch.object(config, "GEMINI_CODING_MODEL", "gemini-2.5-pro"),
        ]
        for p in self._patches:
            p.start()

        coding_agent.reset_coding_session()
        coding_agent.set_coding_effort("medium")
        coding_agent.set_dev_mode_active(False)
        coding_agent.set_dev_chat_callback(None)
        coding_agent.set_transcript_callback(None)
        access_control.set_access_mode("full_control")

    def tearDown(self):
        coding_agent.reset_coding_session()
        coding_agent.set_coding_effort(self._orig_effort)
        coding_agent.set_dev_mode_active(self._orig_dev_active)
        coding_agent.set_dev_chat_callback(self._orig_dev_cb)
        coding_agent.set_transcript_callback(self._orig_tx_cb)
        access_control.set_access_mode(self._orig_mode)
        config.CODING_WORKSPACE_DIR = self._orig_ws
        config.UI_MODE = self._orig_ui_mode
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_effort_levels_thinking_config_and_fallback(self):
        with self.assertRaises(ValueError):
            coding_agent.set_coding_effort("ultra")

        for level, expected_rounds, expected_budget, expected_g3 in (
            ("low", 5, 1024, genai_types.ThinkingLevel.LOW),
            ("medium", 10, 4096, genai_types.ThinkingLevel.MEDIUM),
            ("high", 16, 8192, genai_types.ThinkingLevel.HIGH),
        ):
            self.assertEqual(coding_agent.set_coding_effort(level), level)
            self.assertEqual(coding_agent.get_coding_effort(), level)
            self.assertEqual(coding_agent._get_tool_round_budget(level), expected_rounds)

            tc_25 = coding_agent._build_thinking_config("gemini-2.5-pro", level)
            self.assertIsNotNone(tc_25)
            self.assertEqual(tc_25.thinking_budget, expected_budget)

            tc_3 = coding_agent._build_thinking_config("gemini-3-pro-preview", level)
            self.assertIsNotNone(tc_3)
            self.assertEqual(tc_3.thinking_level, expected_g3)

        self.assertIsNone(coding_agent._build_thinking_config("custom-model", "high"))

        # Fallback retries once without thinking_config when rejected
        fake_client = MagicMock()
        ok_resp = types.SimpleNamespace(function_calls=[], candidates=[], text="Fallback succeeded.")
        fake_client.models.generate_content.side_effect = [
            RuntimeError("400 INVALID_ARGUMENT: thinking_config is unsupported"),
            ok_resp,
        ]
        resp, active_tc = coding_agent._generate_content_with_thinking_fallback(
            client=fake_client,
            model_name="gemini-2.5-pro",
            contents=[],
            system_instruction="sys",
            tools=[coding_agent.CODING_FILE_TOOLS],
            thinking_config=coding_agent._build_thinking_config("gemini-2.5-pro", "high"),
        )
        self.assertIs(resp, ok_resp)
        self.assertIsNone(active_tc)
        self.assertEqual(fake_client.models.generate_content.call_count, 2)
        first_cfg = fake_client.models.generate_content.call_args_list[0].kwargs["config"]
        second_cfg = fake_client.models.generate_content.call_args_list[1].kwargs["config"]
        self.assertIsNotNone(first_cfg.thinking_config)
        self.assertIsNone(second_cfg.thinking_config)

        # Auth/quota errors must NOT be silently retried as thinking_config errors
        quota_client = MagicMock()
        quota_client.models.generate_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")
        with self.assertRaises(RuntimeError):
            coding_agent._generate_content_with_thinking_fallback(
                client=quota_client,
                model_name="gemini-2.5-pro",
                contents=[],
                system_instruction="sys",
                thinking_config=coding_agent._build_thinking_config("gemini-2.5-pro", "low"),
            )
        self.assertEqual(quota_client.models.generate_content.call_count, 1)

    def test_run_dev_chat_turn_history_project_notes_and_dev_memory_tools(self):
        dev_memory.add_dev_note("Prefer explicit type annotations", project_dir=self.proj_dir)
        dev_memory.add_dev_note("Keep functions concise")

        fc_save_note = types.SimpleNamespace(
            name="save_dev_note",
            args={"note": "Run unittest after edits", "scope": "project"},
        )
        fc_write = types.SimpleNamespace(
            name="write_file",
            args={"path": "app.py", "content": "def ping():\n    return 'pong'\n", "overwrite": False},
        )
        r1 = types.SimpleNamespace(function_calls=[fc_save_note, fc_write], candidates=[], text="")
        r2 = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="Created app.py.\n\n```python\ndef ping():\n    return 'pong'\n```",
        )
        r_turn2 = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="ping() returns 'pong'.",
        )

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [r1, r2, r_turn2]
        statuses = []

        with patch("coding_agent._create_client", return_value=fake_client):
            res1 = coding_agent.run_dev_chat_turn(
                task="Create app.py with ping() and save test convention",
                project_dir=self.proj_dir,
                model_name="gemini-3-flash-preview",
                effort_level="high",
                on_status=statuses.append,
            )
            self.assertIsNone(res1["error"])
            self.assertEqual(res1["effort"], "high")
            self.assertEqual(res1["model"], "gemini-3-flash-preview")
            self.assertEqual(res1["modified_files"], ["app.py"])
            self.assertTrue(os.path.isfile(os.path.join(self.proj_dir, "app.py")))
            self.assertIn("Thinking (High)...", statuses)
            self.assertEqual(statuses[-1], "")

            # Verify system prompt injected project_dir and dev_memory notes
            call0_cfg = fake_client.models.generate_content.call_args_list[0].kwargs["config"]
            self.assertIn(self.proj_dir, call0_cfg.system_instruction)
            self.assertIn("Prefer explicit type annotations", call0_cfg.system_instruction)
            self.assertIn("Keep functions concise", call0_cfg.system_instruction)
            self.assertEqual(call0_cfg.thinking_config.thinking_level, genai_types.ThinkingLevel.HIGH)

            # Verify dev note saved to dev_memory and Assistant memory untouched
            self.assertIn("Run unittest after edits", dev_memory.load_dev_notes(self.proj_dir))
            self.assertFalse(os.path.exists(self.asst_mem_path))
            self.assertFalse(os.path.exists(self.asst_conv_path))

            # Follow-up turn passes rolling conversation history from dev_memory
            res2 = coding_agent.run_dev_chat_turn(
                task="What does ping return?",
                conversation_id=res1["conversation_id"],
                project_dir=self.proj_dir,
                model_name="gemini-3-flash-preview",
                effort_level="low",
            )
            self.assertEqual(res2["conversation_id"], res1["conversation_id"])
            self.assertEqual(res2["assistant_text"], "ping() returns 'pong'.")
            call2_contents = fake_client.models.generate_content.call_args_list[2].kwargs["contents"]
            self.assertEqual(len(call2_contents), 3)

            conv = dev_memory.get_conversation(res1["conversation_id"])
            self.assertEqual(len(conv["messages"]), 4)
            self.assertEqual(conv["messages"][1]["modified_files"], ["app.py"])

    def test_ask_coding_model_voice_delegation_in_dev_mode(self):
        dev_events = []
        coding_agent.set_dev_mode_active(True)
        coding_agent.set_dev_chat_callback(dev_events.append)
        dev_memory.set_active_project(self.proj_dir)

        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="Added helper.\n\n```python\nx = 42\n```",
        )
        with patch("coding_agent._create_client", return_value=fake_client):
            spoken = coding_agent.ask_coding_model("Add x = 42", context="helper.py")

        self.assertIn("Added helper.", spoken)
        self.assertNotIn("x = 42", spoken)
        self.assertEqual(coding_agent.get_history_length(), 0)
        types_seen = [e.get("type") for e in dev_events]
        self.assertIn("status", types_seen)
        self.assertIn("turn_complete", types_seen)
        tc_event = next(e for e in dev_events if e.get("type") == "turn_complete")
        self.assertEqual(tc_event["source"], "voice")
        self.assertIn("Add x = 42", tc_event["user_text"])
        self.assertIsNotNone(dev_memory.get_conversation(tc_event["conversation_id"]))

    def test_tools_registry_mode_filtering_and_blocking(self):
        asst_tools = tools_registry.get_tools_for_mode("assistant")
        dev_tools = tools_registry.get_tools_for_mode("developer")

        asst_names = {
            decl.name for tool in asst_tools for decl in tool.function_declarations
        }
        dev_names = {
            decl.name for tool in dev_tools for decl in tool.function_declarations
        }

        for mem_tool in ("remember_fact", "list_facts", "forget_fact", "recall_past_conversation"):
            self.assertIn(mem_tool, asst_names)
            self.assertNotIn(mem_tool, dev_names)
            blocked = tools_registry.handle_tool_call(
                types.SimpleNamespace(name=mem_tool, args={}),
                mode="developer",
            )
            self.assertIn("error", blocked)
            self.assertIn("disabled in Developer Mode", blocked["error"])

        for shared_tool in (
            "ask_coding_model",
            "reset_coding_session",
            "read_file",
            "system_status",
            "self_heal_application",
        ):
            self.assertIn(shared_tool, asst_names)
            self.assertIn(shared_tool, dev_names)

    def test_voice_assistant_developer_mode_isolation_and_interrupt_reset(self):
        dev_memory.set_active_project(self.proj_dir)
        dev_memory.add_dev_note("Use dataclasses for DTOs", project_dir=self.proj_dir)
        memory.add_fact("Personal Assistant Fact")

        gui = _DummyGUI()
        with patch.object(config, "UI_MODE", "assistant"):
            va = VoiceAssistant(gui)

        self.assertEqual(va.get_operation_mode(), "assistant")
        va.set_operation_mode("developer")
        self.assertEqual(va.get_operation_mode(), "developer")
        self.assertTrue(coding_agent.is_dev_mode_active())

        va.set_coding_model("gemini-3-pro-preview")
        va.set_coding_effort("high")
        va.reload_settings({"MAVE_PTT_SHORTCUT": "Control+Space"})
        snap = va.get_settings_snapshot()
        self.assertEqual(snap["operation_mode"], "developer")
        self.assertEqual(snap["coding_model"], "gemini-3-pro-preview")
        self.assertEqual(snap["coding_effort"], "high")
        self.assertEqual(snap["ptt_shortcut"], "Control+Space")
        self.assertEqual(snap["workspace_dir"], os.path.abspath(self.proj_dir))

        live_cfg = va._build_live_config()
        live_tool_names = {
            decl.name for tool in live_cfg.tools for decl in tool.function_declarations
        }
        self.assertNotIn("remember_fact", live_tool_names)
        self.assertNotIn("recall_past_conversation", live_tool_names)
        self.assertIn("ask_coding_model", live_tool_names)
        self.assertIn("self_heal_application", live_tool_names)
        self.assertIn("Use dataclasses for DTOs", live_cfg.system_instruction)
        self.assertNotIn("Personal Assistant Fact", live_cfg.system_instruction)

        dev_events = []
        coding_agent.set_dev_chat_callback(dev_events.append)

        class FakeSession:
            def __init__(self):
                self.tool_responses = []

            async def send_tool_response(self, function_responses):
                self.tool_responses.append(function_responses)

        session = FakeSession()
        va.current_session = session

        async def scenario():
            # 1. Blocked assistant memory tool in developer mode
            fc_mem = types.SimpleNamespace(id="c1", name="remember_fact", args={"fact": "secret"})
            await va._execute_tool_calls(session, [fc_mem])
            self.assertIn("disabled in Developer Mode", session.tool_responses[0][0].response["error"])

            # 2. ask_coding_model followed by interrupted spoken summary must reset flag
            fc_code = types.SimpleNamespace(id="c2", name="ask_coding_model", args={"task": "Build X"})
            with patch("voice_assistant.handle_tool_call", return_value={"result": "Built X."}):
                await va._execute_tool_calls(session, [fc_code])
            self.assertTrue(va._dev_turn_logged_by_coding_tool)

            with patch.object(voice_assistant.memory, "log_exchange") as asst_log_mock:
                await va._log_completed_exchange("Build X", "Built", interrupted=True)
                self.assertFalse(va._dev_turn_logged_by_coding_tool)

                # 3. Subsequent normal voice turn in dev mode MUST log to dev_memory, NOT memory.py
                await va._log_completed_exchange("What is PEP 8?", "Python style guide.", interrupted=False)
                asst_log_mock.assert_not_called()

        asyncio.run(scenario())

        convs = dev_memory.list_conversations()
        self.assertEqual(len(convs), 1)
        msgs = convs[0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual(msgs[0]["content"], "What is PEP 8?")
        self.assertEqual(msgs[1]["content"], "Python style guide.")
        self.assertFalse(os.path.exists(self.asst_conv_path))

        voice_tx_events = [e for e in dev_events if e.get("type") == "voice_transcript"]
        self.assertEqual(len(voice_tx_events), 2)
        self.assertTrue(voice_tx_events[0]["logged_by_coding_tool"])
        self.assertFalse(voice_tx_events[1]["logged_by_coding_tool"])

        # Switching active project re-scopes voice conversation creation to the new project
        proj_two = os.path.join(self._tmp.name, "proj_two")
        os.makedirs(proj_two, exist_ok=True)
        dev_memory.set_active_project(proj_two)
        asyncio.run(va._log_completed_exchange("Init proj two", "Ready on proj two.", interrupted=False))
        proj_two_convs = dev_memory.list_conversations(proj_two)
        self.assertEqual(len(proj_two_convs), 1)
        self.assertEqual(proj_two_convs[0]["project_dir"], os.path.abspath(proj_two))
        self.assertEqual(len(dev_memory.list_conversations(self.proj_dir)), 1)


if __name__ == "__main__":
    unittest.main()
