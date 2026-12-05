"""Tests for dev_memory.py, Developer Mode config/settings, and tools_files.list_project_tree."""

import os
import tempfile
import time
import unittest
from unittest.mock import patch

import access_control
import coding_agent
import config
import dev_memory
import memory
import settings_store
import tools_files


class TestDevMemoryAndIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.proj_a = os.path.join(self.root, "project_alpha")
        self.proj_b = os.path.join(self.root, "project_beta")
        self.sandbox = os.path.join(self.root, "sandbox")
        os.makedirs(self.proj_a, exist_ok=True)
        os.makedirs(self.proj_b, exist_ok=True)
        os.makedirs(self.sandbox, exist_ok=True)

        self.dev_mem_path = os.path.join(self.proj_a, "dev_memory.json")
        self.dev_conv_path = os.path.join(self.proj_a, "dev_conversations.json")
        self.asst_mem_path = os.path.join(self.root, "memory.json")
        self.asst_conv_path = os.path.join(self.root, "conversations.jsonl")
        self.asst_db_path = os.path.join(self.root, "conversations.fts.db")

        self._orig_ws = config.CODING_WORKSPACE_DIR
        self._orig_mode = access_control.get_access_mode()

        self._patches = [
            patch.object(dev_memory, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(dev_memory, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(config, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(config, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(memory, "MEMORY_FILE", self.asst_mem_path),
            patch.object(memory, "CONVERSATION_LOG_FILE", self.asst_conv_path),
            patch.object(tools_files, "FILES_READ_ROOT", self.proj_a),
            patch.object(tools_files, "FILES_WRITE_ROOT", self.proj_a),
            patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox),
        ]
        for p in self._patches:
            p.start()
        access_control.set_access_mode("full_control")

    def tearDown(self):
        access_control.set_access_mode(self._orig_mode)
        config.CODING_WORKSPACE_DIR = self._orig_ws
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_projects_crud_and_active_workspace_sync(self):
        self.assertEqual(dev_memory.list_projects(), [])
        self.assertEqual(dev_memory.get_active_project(), "")

        entry_a = dev_memory.add_project(self.proj_a, name="Alpha", set_active=True)
        self.assertEqual(entry_a["path"], os.path.abspath(self.proj_a))
        self.assertEqual(entry_a["name"], "Alpha")
        self.assertEqual(dev_memory.get_active_project(), os.path.abspath(self.proj_a))
        self.assertEqual(config.CODING_WORKSPACE_DIR, os.path.abspath(self.proj_a))

        time.sleep(0.01)
        dev_memory.add_project(self.proj_b)
        projects = dev_memory.list_projects()
        self.assertEqual(len(projects), 2)
        self.assertEqual(projects[0]["path"], os.path.abspath(self.proj_b))

        # set_active_project adds missing projects and updates CODING_WORKSPACE_DIR
        proj_c = os.path.join(self.root, "project_gamma")
        os.makedirs(proj_c, exist_ok=True)
        active = dev_memory.set_active_project(proj_c)
        self.assertEqual(active, os.path.abspath(proj_c))
        self.assertEqual(config.CODING_WORKSPACE_DIR, os.path.abspath(proj_c))
        self.assertEqual(len(dev_memory.list_projects()), 3)

        # remove_project clears active_project when matching
        self.assertTrue(dev_memory.remove_project(proj_c))
        self.assertEqual(dev_memory.get_active_project(), "")
        self.assertFalse(dev_memory.remove_project(proj_c))

        with self.assertRaises(ValueError):
            dev_memory.add_project("   ")

    def test_dev_notes_crud_global_and_project_scoped(self):
        self.assertTrue(dev_memory.add_dev_note("Always use pytest for backend"))
        self.assertFalse(dev_memory.add_dev_note("ALWAYS USE PYTEST FOR BACKEND"))
        self.assertFalse(dev_memory.add_dev_note("   "))
        self.assertFalse(dev_memory.add_dev_note(True))

        self.assertTrue(dev_memory.add_dev_note("Entry point is app.py", project_dir=self.proj_a))
        self.assertTrue(dev_memory.add_dev_note("Uses Ruff linter", project_dir=self.proj_a))
        self.assertTrue(dev_memory.add_dev_note("Entry point is main.go", project_dir=self.proj_b))

        self.assertEqual(dev_memory.load_dev_notes(), ["Always use pytest for backend"])
        self.assertEqual(
            dev_memory.load_dev_notes(self.proj_a),
            ["Entry point is app.py", "Uses Ruff linter"],
        )
        self.assertEqual(
            dev_memory.load_dev_notes(self.proj_b),
            ["Entry point is main.go"],
        )

        block_a = dev_memory.build_dev_memory_block(self.proj_a)
        self.assertIn("Developer Notes (Global):", block_a)
        self.assertIn("Always use pytest for backend", block_a)
        self.assertIn("Developer Notes (Project: project_alpha):", block_a)
        self.assertIn("Entry point is app.py", block_a)
        self.assertNotIn("main.go", block_a)

        # Forget by #index, substring, ambiguous substring, and bool guard
        self.assertIn("Invalid", dev_memory.forget_dev_note(False, project_dir=self.proj_a))
        msg = dev_memory.forget_dev_note("#2", project_dir=self.proj_a)
        self.assertIn("Forgot developer note #2", msg)
        self.assertEqual(dev_memory.load_dev_notes(self.proj_a), ["Entry point is app.py"])

        msg2 = dev_memory.forget_dev_note("app.py", project_dir=self.proj_a)
        self.assertIn("Forgot developer note", msg2)
        self.assertEqual(dev_memory.load_dev_notes(self.proj_a), [])

        self.assertTrue(dev_memory.add_dev_note("Rule one"))
        self.assertTrue(dev_memory.add_dev_note("Rule two"))
        ambiguous = dev_memory.forget_dev_note("Rule")
        self.assertIn("Multiple developer notes match", ambiguous)

    def test_conversations_crud_and_strict_isolation_from_assistant_memory(self):
        c1 = dev_memory.create_conversation(project_dir=self.proj_a, title="Refactor API")
        time.sleep(0.01)
        c2 = dev_memory.create_conversation(project_dir=self.proj_b, title="Fix Tests")

        self.assertEqual(dev_memory.get_active_conversation_id(), c2["id"])
        listed_all = dev_memory.list_conversations()
        self.assertEqual([c["id"] for c in listed_all], [c2["id"], c1["id"]])
        self.assertEqual([c["id"] for c in dev_memory.list_conversations(self.proj_a)], [c1["id"]])

        msg = dev_memory.append_message(
            c1["id"],
            "assistant",
            "Updated handler",
            model="gemini-2.5-pro",
            effort="high",
            modified_files=["src/api.py"],
        )
        self.assertEqual(msg["role"], "assistant")
        self.assertEqual(msg["modified_files"], ["src/api.py"])
        self.assertEqual(msg["effort"], "high")

        self.assertTrue(dev_memory.rename_conversation(c1["id"], "API Cleanup"))
        fetched = dev_memory.get_conversation(c1["id"])
        self.assertEqual(fetched["title"], "API Cleanup")
        self.assertEqual(len(fetched["messages"]), 1)

        dev_memory.set_active_conversation_id(c1["id"])
        self.assertEqual(dev_memory.get_active_conversation_id(), c1["id"])
        self.assertTrue(dev_memory.delete_conversation(c1["id"]))
        self.assertIsNone(dev_memory.get_active_conversation_id())

        with self.assertRaises(KeyError):
            dev_memory.set_active_conversation_id("missing_id")
        with self.assertRaises(KeyError):
            dev_memory.append_message("missing_id", "user", "hi")

        # Assistant memory files must remain untouched, and Assistant memory data must never leak into dev_memory
        self.assertFalse(os.path.exists(self.asst_mem_path))
        self.assertFalse(os.path.exists(self.asst_conv_path))
        self.assertFalse(os.path.exists(self.asst_db_path))

        memory.add_fact("User lives in Seattle")
        memory.log_exchange("Remember my dog", "Got it")
        self.assertNotIn("Seattle", dev_memory.build_dev_memory_block(self.proj_a))
        self.assertEqual(memory.list_facts(), ["User lives in Seattle"])
        self.assertEqual(dev_memory.load_dev_notes(self.proj_a), [])

    def test_project_scoped_conversation_creation_and_selection(self):
        # create_conversation(project_dir=None) binds automatically to active project
        dev_memory.set_active_project(self.proj_a)
        ca1 = dev_memory.create_conversation(title="Alpha One")
        self.assertEqual(ca1["project_dir"], os.path.abspath(self.proj_a))
        time.sleep(0.01)
        ca2 = dev_memory.create_conversation(title="Alpha Two")
        self.assertEqual(ca2["project_dir"], os.path.abspath(self.proj_a))

        # Project B has no conversations yet -> selects None and clears active_conversation_id
        proj_c = os.path.join(self.root, "project_gamma")
        os.makedirs(proj_c, exist_ok=True)
        selected_c = dev_memory.get_or_select_project_conversation(proj_c)
        self.assertIsNone(selected_c)
        self.assertIsNone(dev_memory.get_active_conversation_id())

        # Switching back to Project A selects newest conversation in Project A (ca2)
        selected_a = dev_memory.get_or_select_project_conversation(self.proj_a)
        self.assertIsNotNone(selected_a)
        self.assertEqual(selected_a["id"], ca2["id"])
        self.assertEqual(dev_memory.get_active_conversation_id(), ca2["id"])

        # Project B gets its own conversation; list_conversations(proj_b) excludes Project A
        cb1 = dev_memory.create_conversation(project_dir=self.proj_b, title="Beta One")
        self.assertEqual([c["id"] for c in dev_memory.list_conversations(self.proj_b)], [cb1["id"]])
        self.assertEqual(
            [c["id"] for c in dev_memory.list_conversations(self.proj_a)],
            [ca2["id"], ca1["id"]],
        )

    def test_config_and_settings_store_effort_and_ui_mode(self):
        self.assertEqual(config.EFFORT_LEVELS, ("low", "medium", "high"))
        self.assertEqual(config.UI_MODES, ("assistant", "developer"))
        self.assertIn("MAVE_CODING_EFFORT", settings_store.MANAGED_KEYS)
        self.assertIn("MAVE_UI_MODE", settings_store.MANAGED_KEYS)

        env_path = os.path.join(self.root, ".env.test")
        orig_environ = os.environ.copy()
        orig_config = {
            attr: getattr(config, attr)
            for attr in (
                "GEMINI_API_KEY",
                "SPOTIFY_CLIENT_ID",
                "SPOTIFY_CLIENT_SECRET",
                "SPOTIFY_REDIRECT_URI",
                "DEBUG",
                "GEMINI_VOICE_NAME",
                "INPUT_DEVICE",
                "GEMINI_LIVE_MODEL",
                "GEMINI_CODING_MODEL",
                "CODING_EFFORT_LEVEL",
                "UI_MODE",
                "ACCESS_MODE",
                "CODING_WORKSPACE_DIR",
                "PTT_MODE",
                "PTT_SHORTCUT",
                "BARGE_IN",
                "REMINDER_AUDIO",
            )
            if hasattr(config, attr)
        }
        orig_coding_effort = coding_agent.get_coding_effort()

        try:
            saved = settings_store.save_settings(
                {
                    "MAVE_CODING_EFFORT": "HIGH",
                    "MAVE_UI_MODE": "DEVELOPER",
                },
                env_path=env_path,
            )
            self.assertEqual(saved["MAVE_CODING_EFFORT"], "high")
            self.assertEqual(saved["MAVE_UI_MODE"], "developer")
            self.assertEqual(config.CODING_EFFORT_LEVEL, "high")
            self.assertEqual(config.UI_MODE, "developer")
            self.assertEqual(coding_agent.get_coding_effort(), "high")

            # Invalid values normalize safely to defaults
            reloaded = settings_store.save_settings(
                {
                    "MAVE_CODING_EFFORT": "extreme",
                    "MAVE_UI_MODE": "unknown",
                },
                env_path=env_path,
            )
            self.assertEqual(reloaded["MAVE_CODING_EFFORT"], "medium")
            self.assertEqual(reloaded["MAVE_UI_MODE"], "assistant")
        finally:
            for attr, val in orig_config.items():
                setattr(config, attr, val)
            coding_agent.set_coding_effort(orig_coding_effort)
            os.environ.clear()
            os.environ.update(orig_environ)

    def test_list_project_tree_and_dev_file_protection(self):
        # Populate project tree with normal files + ignored/sensitive dirs
        os.makedirs(os.path.join(self.proj_a, "src", "utils"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_a, ".git"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_a, "venv"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_a, "__pycache__"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_a, "node_modules"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_a, ".ssh"), exist_ok=True)

        with open(os.path.join(self.proj_a, "README.md"), "w", encoding="utf-8") as f:
            f.write("# Alpha\n")
        with open(os.path.join(self.proj_a, "src", "main.py"), "w", encoding="utf-8") as f:
            f.write("print('ok')\n")
        with open(os.path.join(self.proj_a, ".env"), "w", encoding="utf-8") as f:
            f.write("SECRET=1\n")
        with open(os.path.join(self.proj_a, ".git", "config"), "w", encoding="utf-8") as f:
            f.write("[core]\n")
        with open(os.path.join(self.proj_a, "src", "utils", "deep.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")

        entries = tools_files.list_project_tree(self.proj_a, max_depth=3, max_entries=300)
        rel_paths = {e["rel_path"] for e in entries}
        self.assertIn("README.md", rel_paths)
        self.assertIn("src", rel_paths)
        self.assertIn("src/main.py", rel_paths)
        self.assertIn("src/utils/deep.py", rel_paths)
        for skipped in (".git", ".git/config", "venv", "__pycache__", "node_modules", ".ssh", ".env"):
            self.assertNotIn(skipped, rel_paths)

        src_entry = next(e for e in entries if e["rel_path"] == "src")
        self.assertTrue(src_entry["is_dir"])
        self.assertEqual(src_entry["depth"], 0)
        deep_entry = next(e for e in entries if e["rel_path"] == "src/utils/deep.py")
        self.assertEqual(deep_entry["depth"], 2)

        # Restricted mode lists only SAFE_SANDBOX_DIR
        with open(os.path.join(self.sandbox, "sandbox_only.txt"), "w", encoding="utf-8") as f:
            f.write("safe\n")
        access_control.set_access_mode("restricted")
        restricted_entries = tools_files.list_project_tree(self.proj_a, max_depth=2, max_entries=50)
        restricted_rels = {e["rel_path"] for e in restricted_entries}
        self.assertEqual(restricted_rels, {"sandbox_only.txt"})

        # dev_memory.json and dev_conversations.json are protected from read_file / write_file / list_project_tree
        access_control.set_access_mode("full_control")
        dev_memory.add_dev_note("secret dev note")
        dev_memory.create_conversation(self.proj_a, "secret chat")
        self.assertIn("protected", tools_files.read_file(self.dev_mem_path).lower())
        self.assertIn("protected", tools_files.write_file(self.dev_mem_path, "{}", overwrite=True).lower())
        self.assertIn("protected", tools_files.read_file(self.dev_conv_path).lower())
        tree_after = {e["rel_path"] for e in tools_files.list_project_tree(self.proj_a, max_depth=2, max_entries=100)}
        self.assertNotIn("dev_memory.json", tree_after)
        self.assertNotIn("dev_conversations.json", tree_after)


if __name__ == "__main__":
    unittest.main()
