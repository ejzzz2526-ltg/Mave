"""Tests for coding_agent.py delegation, tool loop, access control, and session reset."""

import asyncio
import os
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import access_control
import coding_agent
import config
import tools_files
import tools_registry


class TestCodingAgent(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = self._tmp.name
        self._sandbox_tmp = tempfile.TemporaryDirectory()
        self.sandbox = self._sandbox_tmp.name

        self._orig_mode = access_control.get_access_mode()
        self._orig_handler = access_control.get_permission_handler()
        self._orig_cb = coding_agent.get_transcript_callback()
        self._orig_dev_active = coding_agent.is_dev_mode_active()

        self.p_read = patch.object(tools_files, "FILES_READ_ROOT", self.workspace)
        self.p_write = patch.object(tools_files, "FILES_WRITE_ROOT", self.workspace)
        self.p_sandbox = patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox)
        self.p_ws = patch.object(config, "CODING_WORKSPACE_DIR", self.workspace)
        self.p_model = patch.object(config, "GEMINI_CODING_MODEL", "gemini-2.5-pro")
        self.p_key = patch.object(config, "GEMINI_API_KEY", "test-coding-key")

        for p in (self.p_read, self.p_write, self.p_sandbox, self.p_ws, self.p_model, self.p_key):
            p.start()

        coding_agent.set_dev_mode_active(False)
        coding_agent.reset_coding_session()
        coding_agent.set_transcript_callback(None)
        access_control.set_access_mode("full_control")
        access_control.set_permission_handler(None)

    def tearDown(self):
        coding_agent.reset_coding_session()
        coding_agent.set_dev_mode_active(self._orig_dev_active)
        coding_agent.set_transcript_callback(self._orig_cb)
        access_control.set_access_mode(self._orig_mode)
        access_control.set_permission_handler(self._orig_handler)

        for p in (self.p_key, self.p_model, self.p_ws, self.p_sandbox, self.p_write, self.p_read):
            p.stop()
        self._sandbox_tmp.cleanup()
        self._tmp.cleanup()

    def test_missing_api_key_and_error_formatting(self):
        with patch.object(config, "GEMINI_API_KEY", ""):
            res = coding_agent.ask_coding_model("Write hello.py")
            self.assertIn("Options -> API Keys", res)

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED quota")
        with patch("coding_agent._create_client", return_value=fake_client):
            res_quota = coding_agent.ask_coding_model("Refactor app.py")
            self.assertIn("quota", res_quota.lower())
            self.assertIn("Options -> AI Models", res_quota)

    def test_multi_turn_tool_loop_transcript_callback_and_reset(self):
        transcript_events = []
        coding_agent.set_transcript_callback(lambda spk, txt: transcript_events.append((spk, txt)))

        # Turn 1: model issues create_folder + write_file, then returns final explanation with code block
        fc1 = types.SimpleNamespace(name="create_folder", args={"path": "src"})
        fc2 = types.SimpleNamespace(
            name="write_file",
            args={"path": "src/app.py", "content": "def greet():\n    return 'hi'\n", "overwrite": False},
        )
        resp_round1 = types.SimpleNamespace(
            function_calls=[fc1, fc2],
            candidates=[],
            text="",
        )
        resp_round2 = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="Created src/app.py with a greet helper.\n\n```python\ndef greet():\n    return 'hi'\n```",
        )
        # Turn 2: follow-up question sees rolling history
        resp_turn2 = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="The greet function returns 'hi'.",
        )

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [resp_round1, resp_round2, resp_turn2]

        with patch("coding_agent._create_client", return_value=fake_client):
            summary1 = coding_agent.ask_coding_model("Create src/app.py with greet()")
            self.assertIn("Created src/app.py", summary1)
            self.assertIn("Modified files: src, src/app.py", summary1)
            self.assertNotIn("def greet():", summary1)
            self.assertTrue(os.path.isfile(os.path.join(self.workspace, "src", "app.py")))
            self.assertEqual(coding_agent.get_history_length(), 1)
            self.assertEqual(transcript_events[0][0], "Coder (gemini-2.5-pro)")
            self.assertIn("```python", transcript_events[0][1])

            summary2 = coding_agent.ask_coding_model("What does greet return?")
            self.assertIn("returns 'hi'", summary2)
            self.assertEqual(coding_agent.get_history_length(), 2)
            # Second turn call received prior contents from turn 1
            third_call_contents = fake_client.models.generate_content.call_args_list[2].kwargs["contents"]
            self.assertGreater(len(third_call_contents), 1)

        # Reset clears history
        reset_msg = coding_agent.reset_coding_session()
        self.assertIn("fresh coding session", reset_msg.lower())
        self.assertEqual(coding_agent.get_history_length(), 0)

    def test_coding_agent_respects_access_control_denials(self):
        access_control.set_access_mode("restricted")

        fc_write = types.SimpleNamespace(
            name="write_file",
            args={"path": "blocked.py", "content": "print(1)", "overwrite": False},
        )
        resp_tool = types.SimpleNamespace(function_calls=[fc_write], candidates=[], text="")
        resp_final = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="Write was blocked because Access Control is set to Restricted.",
        )

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [resp_tool, resp_final]

        with patch("coding_agent._create_client", return_value=fake_client):
            res = coding_agent.ask_coding_model("Create blocked.py")
            self.assertIn("Restricted", res)
            self.assertFalse(os.path.exists(os.path.join(self.sandbox, "blocked.py")))
            self.assertFalse(os.path.exists(os.path.join(self.workspace, "blocked.py")))

    def test_tools_registry_dispatches_coding_tools_via_asyncio_to_thread(self):
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="Architecture looks solid.",
        )

        async def run():
            fc_ask = types.SimpleNamespace(
                name="ask_coding_model",
                args={"task": "Review architecture", "context": "main.py"},
            )
            fc_reset = types.SimpleNamespace(name="reset_coding_session", args={})
            with patch("coding_agent._create_client", return_value=fake_client):
                r1 = await asyncio.to_thread(tools_registry.handle_tool_call, fc_ask)
                r2 = await asyncio.to_thread(tools_registry.handle_tool_call, fc_reset)
            return r1, r2

        r1, r2 = asyncio.run(run())
        self.assertEqual(r1, {"result": "Architecture looks solid."})
        self.assertIn("fresh coding session", r2["result"].lower())

    def test_mid_loop_api_error_preserves_modified_files_and_prompts_describe_drive_access(self):
        prompt = coding_agent._build_system_prompt(self.workspace, "full_control")
        self.assertIn("absolute paths", prompt.lower())
        for decl in coding_agent.CODING_FILE_TOOLS.function_declarations:
            self.assertIn("full absolute paths", decl.description.lower())

        fc_write = types.SimpleNamespace(
            name="write_file",
            args={"path": "partial.py", "content": "x = 1\n", "overwrite": False},
        )
        resp_round1 = types.SimpleNamespace(function_calls=[fc_write], candidates=[], text="")

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            resp_round1,
            RuntimeError("503 service unavailable"),
        ]
        with patch("coding_agent._create_client", return_value=fake_client):
            res = coding_agent.ask_coding_model("Create partial.py then summarize")
            self.assertIn("Modified files: partial.py", res)
            self.assertIn("503", res)


if __name__ == "__main__":
    unittest.main()
