"""Tests for config exports and tools_registry schema/dispatch alignment."""

import sys
import types as pytypes
import unittest
from unittest.mock import patch

import config
import tools_registry


class TestConfigAndRegistry(unittest.TestCase):
    def test_config_voices_and_debug(self):
        self.assertIsInstance(config.DEBUG, bool)
        self.assertEqual(len(config.VOICES), 30)
        self.assertEqual(len(config.VOICE_NAMES), 30)
        self.assertEqual(len(config.VOICE_STYLES), 30)
        self.assertIn(config.GEMINI_VOICE_NAME, config.VOICE_NAMES)
        for name, style in config.VOICES:
            self.assertIsInstance(name, str)
            self.assertIsInstance(style, str)
            self.assertEqual(config.VOICE_STYLES[name], style)

    def test_config_models_access_and_workspace_exports(self):
        self.assertIsInstance(config.GEMINI_API_KEY, str)
        self.assertTrue(config.DEFAULT_LIVE_MODEL)
        self.assertIn(config.DEFAULT_LIVE_MODEL, config.LIVE_MODELS)
        self.assertTrue(config.DEFAULT_CODING_MODEL)
        self.assertIn(config.DEFAULT_CODING_MODEL, config.CODING_MODELS)
        self.assertEqual(config.ACCESS_MODES, ("restricted", "with_permission", "full_control"))
        self.assertIn(config.ACCESS_MODE, config.ACCESS_MODES)
        self.assertTrue(config.CODING_WORKSPACE_DIR)
        self.assertTrue(config.DEBUG_MEMORY_FILE.endswith("debug_memory.json"))
        self.assertEqual(config.DEFAULT_PTT_SHORTCUT, "F8")
        self.assertIsInstance(config.PTT_SHORTCUT, str)

    def test_dead_vosk_constants_removed(self):
        for stale in ("VOSK_MODEL_PATH", "MUTE_PHRASES", "UNMUTE_PHRASES"):
            self.assertFalse(hasattr(config, stale), f"Stale constant {stale} still in config")

    def test_system_prompt_mentions_new_tools_and_safety(self):
        prompt = config.SYSTEM_PROMPT
        for phrase in (
            "list_facts",
            "forget_fact",
            "overwrite=true",
            "date_from",
            "ask_coding_model",
            "reset_coding_session",
            "self_heal_application",
            "with_permission",
            "full_control",
            "restricted",
        ):
            self.assertIn(phrase, prompt)

    def test_all_tools_match_tool_handlers_1_to_1(self):
        declared = {}
        for tool in tools_registry.ALL_TOOLS:
            for decl in tool.function_declarations:
                declared[decl.name] = decl

        self.assertEqual(set(declared.keys()), set(tools_registry.TOOL_HANDLERS.keys()))

        # Check updated parameter schemas
        write_props = declared["write_file"].parameters.properties
        self.assertIn("overwrite", write_props)

        recall_props = declared["recall_past_conversation"].parameters.properties
        self.assertIn("date_from", recall_props)
        self.assertIn("date_to", recall_props)

        forget_props = declared["forget_fact"].parameters.properties
        self.assertIn("fact_or_index", forget_props)

        coding_props = declared["ask_coding_model"].parameters.properties
        self.assertIn("task", coding_props)
        self.assertIn("context", coding_props)
        self.assertIn("reset_coding_session", declared)

        self.assertIn("list_facts", declared)

    def test_handle_tool_call_dispatch_and_errors(self):
        unknown = pytypes.SimpleNamespace(name="nonexistent_tool", args={})
        self.assertIn("error", tools_registry.handle_tool_call(unknown))

        with patch.object(tools_registry.memory, "list_facts", return_value=["Fact A"]):
            fc = pytypes.SimpleNamespace(name="list_facts", args={})
            res = tools_registry.handle_tool_call(fc)
            self.assertEqual(res, {"result": "1. Fact A"})

        with patch.object(tools_registry.tools_files, "write_file", return_value="ok") as wf:
            fc = pytypes.SimpleNamespace(
                name="write_file",
                args={"path": "note.txt", "content": "hi", "overwrite": True},
            )
            res = tools_registry.handle_tool_call(fc)
            self.assertEqual(res, {"result": "ok"})
            wf.assert_called_once_with("note.txt", "hi", overwrite=True)

        with patch.object(tools_registry.coding_agent, "ask_coding_model", return_value="coded") as ask_mock:
            fc = pytypes.SimpleNamespace(
                name="ask_coding_model",
                args={"task": "fix bug", "context": "app.py"},
            )
            res = tools_registry.handle_tool_call(fc)
            self.assertEqual(res, {"result": "coded"})
            ask_mock.assert_called_once_with("fix bug", context="app.py")

        with patch.object(tools_registry.coding_agent, "reset_coding_session", return_value="reset ok") as rst_mock:
            fc = pytypes.SimpleNamespace(name="reset_coding_session", args={})
            res = tools_registry.handle_tool_call(fc)
            self.assertEqual(res, {"result": "reset ok"})
            rst_mock.assert_called_once_with()

        with patch.object(tools_registry.tools_system, "system_status", side_effect=RuntimeError("boom")):
            fc = pytypes.SimpleNamespace(name="system_status", args=None)
            res = tools_registry.handle_tool_call(fc)
            self.assertIn("error", res)
            self.assertIn("boom", res["error"])


if __name__ == "__main__":
    unittest.main()
