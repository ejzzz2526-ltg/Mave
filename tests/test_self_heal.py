"""Isolated unit and integration tests for self_heal.py and 3-way memory isolation."""

import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import access_control
import coding_agent
import config
import dev_memory
import memory
import self_heal
import tools_files
import tools_registry


class TestSelfHealAndIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.repo_dir = os.path.join(self.root, "repo")
        self.outside_dir = os.path.join(self.root, "outside")
        self.sandbox_dir = os.path.join(self.root, "sandbox")
        os.makedirs(os.path.join(self.repo_dir, "tests"), exist_ok=True)
        os.makedirs(os.path.join(self.repo_dir, "venv", "lib"), exist_ok=True)
        os.makedirs(os.path.join(self.repo_dir, ".git"), exist_ok=True)
        os.makedirs(os.path.join(self.repo_dir, "__pycache__"), exist_ok=True)
        os.makedirs(self.outside_dir, exist_ok=True)
        os.makedirs(self.sandbox_dir, exist_ok=True)

        # Populate fake repo files & protected files inside isolated TemporaryDirectory
        with open(os.path.join(self.repo_dir, "main.py"), "w", encoding="utf-8") as f:
            f.write("def run():\n    return 'v1'\n")
        with open(os.path.join(self.repo_dir, "helper.py"), "w", encoding="utf-8") as f:
            f.write("VALUE = 1\n")
        for protected_name, content in (
            (".env", "GEMINI_API_KEY=real-secret\n"),
            (".env.local", "TOKEN=secret\n"),
            (".spotify_cache", "{}"),
            ("memory.json", '{"facts": ["User secret"]}'),
            ("conversations.jsonl", '{"user": "hi"}\n'),
            ("conversations.fts.db", "sqlite"),
            ("schedule.json", "[]"),
            ("dev_memory.json", '{"global_notes": ["dev secret"]}'),
            ("dev_conversations.json", '{"conversations": []}'),
            ("debug_memory.json", '{"notes": ["debug secret"], "heal_history": []}'),
        ):
            with open(os.path.join(self.repo_dir, protected_name), "w", encoding="utf-8") as f:
                f.write(content)
        with open(os.path.join(self.repo_dir, ".git", "config"), "w", encoding="utf-8") as f:
            f.write("[core]\n")
        with open(os.path.join(self.repo_dir, "venv", "lib", "site.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        with open(os.path.join(self.repo_dir, "__pycache__", "main.cpython-310.pyc"), "w", encoding="utf-8") as f:
            f.write("pyc")
        with open(os.path.join(self.outside_dir, "secret.txt"), "w", encoding="utf-8") as f:
            f.write("outside secret\n")

        self.debug_mem_path = os.path.join(self.root, "isolated_debug_memory.json")
        self.asst_mem_path = os.path.join(self.root, "isolated_memory.json")
        self.asst_conv_path = os.path.join(self.root, "isolated_conversations.jsonl")
        self.dev_mem_path = os.path.join(self.root, "isolated_dev_memory.json")
        self.dev_conv_path = os.path.join(self.root, "isolated_dev_conversations.json")

        self._orig_access = access_control.get_access_mode()
        self._orig_perm = access_control.get_permission_handler()
        self._orig_restart_cb = self_heal.get_restart_callback()
        self._orig_status_cb = self_heal.get_status_callback()
        self._orig_dev_active = coding_agent.is_dev_mode_active()
        self._orig_effort = coding_agent.get_coding_effort()

        self._patches = [
            patch.object(self_heal, "MAVE_REPO_DIR", self.repo_dir),
            patch.object(self_heal, "DEBUG_MEMORY_FILE", self.debug_mem_path),
            patch.object(config, "DEBUG_MEMORY_FILE", self.debug_mem_path),
            patch.object(config, "MEMORY_FILE", self.asst_mem_path),
            patch.object(config, "CONVERSATION_LOG_FILE", self.asst_conv_path),
            patch.object(config, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(config, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(memory, "MEMORY_FILE", self.asst_mem_path),
            patch.object(memory, "CONVERSATION_LOG_FILE", self.asst_conv_path),
            patch.object(dev_memory, "DEV_MEMORY_FILE", self.dev_mem_path),
            patch.object(dev_memory, "DEV_CONVERSATIONS_FILE", self.dev_conv_path),
            patch.object(tools_files, "FILES_READ_ROOT", self.root),
            patch.object(tools_files, "FILES_WRITE_ROOT", self.root),
            patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox_dir),
            patch.object(
                tools_files,
                "_MAVE_PROTECTED_FILES",
                {
                    os.path.realpath(self.asst_mem_path),
                    os.path.realpath(self.asst_conv_path),
                    os.path.realpath(self.dev_mem_path),
                    os.path.realpath(self.dev_conv_path),
                    os.path.realpath(self.debug_mem_path),
                },
            ),
            patch.object(config, "GEMINI_API_KEY", "test-heal-key"),
            patch.object(config, "GEMINI_CODING_MODEL", "gemini-2.5-pro"),
            patch.object(config, "CODING_EFFORT_LEVEL", "medium"),
        ]
        for p in self._patches:
            p.start()

        self_heal.set_restart_callback(None)
        self_heal.set_status_callback(None)
        access_control.set_access_mode("full_control")
        access_control.set_permission_handler(None)
        coding_agent.set_coding_effort("medium")
        coding_agent.set_dev_mode_active(False)

    def tearDown(self):
        self_heal.set_restart_callback(self._orig_restart_cb)
        self_heal.set_status_callback(self._orig_status_cb)
        access_control.set_access_mode(self._orig_access)
        access_control.set_permission_handler(self._orig_perm)
        coding_agent.set_dev_mode_active(self._orig_dev_active)
        coding_agent.set_coding_effort(self._orig_effort)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_three_way_memory_isolation_debug_vs_assistant_vs_dev(self):
        # Write debug notes & heal history -> only debug_memory.json is touched
        self.assertTrue(self_heal.add_debug_note("Always check X11 KeyRelease debounce"))
        self.assertFalse(self_heal.add_debug_note("always check x11 keyrelease debounce"))
        self.assertTrue(self_heal.add_debug_note("Run py_compile before unittest"))
        self.assertEqual(
            self_heal.load_debug_notes(),
            ["Always check X11 KeyRelease debounce", "Run py_compile before unittest"],
        )

        self_heal.record_heal_attempt(
            issue="Fix meter",
            status="succeeded",
            summary="Animated bars",
            modified_files=["gui.py"],
            tests_passed=True,
            restarted=True,
            model="gemini-2.5-pro",
            effort="medium",
        )
        history = self_heal.list_heal_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["issue"], "Fix meter")

        self.assertFalse(os.path.exists(self.asst_mem_path))
        self.assertFalse(os.path.exists(self.asst_conv_path))
        self.assertFalse(os.path.exists(self.dev_mem_path))
        self.assertFalse(os.path.exists(self.dev_conv_path))

        # Populate Assistant & Developer memories separately
        memory.add_fact("User prefers green tea")
        memory.log_exchange("Hi", "Hello")
        dev_memory.add_dev_note("Use black formatter")
        dev_memory.create_conversation(project_dir=self.outside_dir, title="Dev Chat")

        # None of Assistant or Dev notes leak into debug memory block, and vice versa
        debug_block = self_heal.build_debug_memory_block()
        self.assertIn("Always check X11 KeyRelease debounce", debug_block)
        self.assertIn("[succeeded] Fix meter", debug_block)
        self.assertNotIn("green tea", debug_block)
        self.assertNotIn("black formatter", debug_block)

        dev_block = dev_memory.build_dev_memory_block()
        self.assertIn("black formatter", dev_block)
        self.assertNotIn("KeyRelease debounce", dev_block)
        self.assertNotIn("green tea", dev_block)

        self.assertEqual(memory.list_facts(), ["User prefers green tea"])
        forget_msg = self_heal.forget_debug_note(1)
        self.assertIn("Forgot debug note #1", forget_msg)
        self.assertEqual(self_heal.load_debug_notes(), ["Run py_compile before unittest"])

    def test_heal_file_scoping_blocks_protected_files_and_escapes(self):
        listed = self_heal.heal_list_files("")
        self.assertIn("main.py", listed)
        self.assertIn("helper.py", listed)
        for hidden in (
            ".env",
            ".env.local",
            ".spotify_cache",
            "memory.json",
            "conversations.jsonl",
            "conversations.fts.db",
            "schedule.json",
            "dev_memory.json",
            "dev_conversations.json",
            "debug_memory.json",
            "venv",
            ".git",
            "__pycache__",
        ):
            self.assertNotIn(hidden, listed.splitlines())
            self.assertNotIn(f"{hidden}/", listed.splitlines())

        blocked_targets = [
            ".env",
            ".env.local",
            ".spotify_cache",
            "memory.json",
            "conversations.jsonl",
            "conversations.fts.db",
            "schedule.json",
            "dev_memory.json",
            "dev_conversations.json",
            "debug_memory.json",
            "venv/lib/site.py",
            ".git/config",
            "__pycache__/main.cpython-310.pyc",
            "../outside/secret.txt",
            self.outside_dir,
            r"\\server\share\file.txt",
        ]
        for target in blocked_targets:
            read_res = self_heal.heal_read_file(target)
            self.assertTrue(
                "denied" in read_res.lower() or "not allowed" in read_res.lower(),
                f"Expected read block for {target}, got: {read_res}",
            )
            write_res = self_heal.heal_write_file(target, "CORRUPT", overwrite=True)
            self.assertTrue(
                "denied" in write_res.lower() or "not allowed" in write_res.lower(),
                f"Expected write block for {target}, got: {write_res}",
            )

        # Verify .env was never modified
        with open(os.path.join(self.repo_dir, ".env"), "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "GEMINI_API_KEY=real-secret\n")

        # Normal tools_files also protects debug_memory.json
        self.assertIn("protected", tools_files.read_file(self.debug_mem_path).lower())
        self.assertIn("protected", tools_files.write_file(self.debug_mem_path, "{}", overwrite=True).lower())

        # Symlink escape inside repo pointing outside is also blocked if OS supports symlinks
        symlink_path = os.path.join(self.repo_dir, "escape_link.txt")
        try:
            os.symlink(os.path.join(self.outside_dir, "secret.txt"), symlink_path)
        except (OSError, NotImplementedError):
            pass
        else:
            self.assertIn("outside", self_heal.heal_read_file("escape_link.txt").lower())
            self.assertIn("outside", self_heal.heal_write_file("escape_link.txt", "x").lower())

    def test_access_control_enforcement_restricted_with_permission_full_control(self):
        # 1. Restricted mode blocks self_heal immediately without calling model
        access_control.set_access_mode("restricted")
        with patch("self_heal._create_client") as client_mock:
            res = self_heal.run_self_heal("Fix typo in helper.py")
            client_mock.assert_not_called()
        self.assertIn("Restricted", res)
        self.assertEqual(self_heal.list_heal_history(1)[0]["status"], "blocked")

        # 2. With Permission mode prompts via access_control.authorize('self_heal', ...)
        access_control.set_access_mode("with_permission")
        prompts = []

        def deny_handler(title, detail):
            prompts.append((title, detail))
            return False

        access_control.set_permission_handler(deny_handler)
        with patch("self_heal._create_client") as client_mock:
            res_denied = self_heal.run_self_heal("Fix typo in helper.py")
            client_mock.assert_not_called()
        self.assertEqual(len(prompts), 1)
        self.assertIn("Self-heal Mave", prompts[0][0])
        self.assertIn("denied", res_denied.lower())

        # Approved prompt allows diagnosis to proceed
        access_control.set_permission_handler(lambda _t, _d: True)
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = types.SimpleNamespace(
            function_calls=[], candidates=[], text="Diagnosed: no edit needed."
        )
        with patch("self_heal._create_client", return_value=fake_client):
            res_ok = self_heal.run_self_heal("Check helper.py")
        self.assertIn("Diagnosed", res_ok)
        self.assertEqual(self_heal.list_heal_history(1)[0]["status"], "no_changes")

        # 3. Full Control runs directly without prompting
        access_control.set_access_mode("full_control")
        prompt_spy = MagicMock(return_value=False)
        access_control.set_permission_handler(prompt_spy)
        with patch("self_heal._create_client", return_value=fake_client):
            res_full = self_heal.run_self_heal("Check helper.py")
        prompt_spy.assert_not_called()
        self.assertIn("Diagnosed", res_full)

    def test_bak_backup_and_rollback_when_tests_fail_never_restarts(self):
        restart_cb = MagicMock()
        status_updates = []
        self_heal.set_restart_callback(restart_cb)
        self_heal.set_status_callback(status_updates.append)

        # Model edits helper.py (existing) and creates temp_bad.py (new), then reports done;
        # verification tests fail both before and after repair pass -> must roll back BOTH!
        fc_edit = types.SimpleNamespace(
            name="heal_write_file",
            args={"path": "helper.py", "content": "VALUE = BROKEN_SYNTAX(\n", "overwrite": True},
        )
        fc_new = types.SimpleNamespace(
            name="heal_write_file",
            args={"path": "temp_bad.py", "content": "BAD = 1\n", "overwrite": True},
        )
        resp_edit = types.SimpleNamespace(function_calls=[fc_edit, fc_new], candidates=[], text="")
        resp_done = types.SimpleNamespace(function_calls=[], candidates=[], text="Applied changes.")
        resp_repair = types.SimpleNamespace(function_calls=[], candidates=[], text="Could not repair.")

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [resp_edit, resp_done, resp_repair]

        with (
            patch("self_heal._create_client", return_value=fake_client),
            patch("self_heal.heal_run_tests", return_value=(False, "SyntaxError in helper.py")),
        ):
            out = self_heal.run_self_heal("Break helper.py", auto_restart=True)

        self.assertIn("verification failed", out.lower())
        self.assertIn("rolled back", out.lower())
        self.assertIn("NOT restarted", out)
        restart_cb.assert_not_called()

        # Original helper.py restored from .bak, .bak exists, and newly created temp_bad.py removed
        with open(os.path.join(self.repo_dir, "helper.py"), "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "VALUE = 1\n")
        self.assertTrue(os.path.isfile(os.path.join(self.repo_dir, "helper.py.bak")))
        self.assertFalse(os.path.exists(os.path.join(self.repo_dir, "temp_bad.py")))

        latest = self_heal.list_heal_history(1)[0]
        self.assertEqual(latest["status"], "rolled_back")
        self.assertFalse(latest["tests_passed"])
        self.assertFalse(latest["restarted"])
        self.assertEqual(status_updates[-1], "")

    def test_verification_gate_and_restart_callback_only_when_tests_pass(self):
        restart_cb = MagicMock()
        self_heal.set_restart_callback(restart_cb)

        fc_write = types.SimpleNamespace(
            name="heal_write_file",
            args={"path": "helper.py", "content": "VALUE = 2\n", "overwrite": True},
        )
        fc_note = types.SimpleNamespace(
            name="save_debug_note",
            args={"note": "Updated VALUE to 2 safely"},
        )
        fc_test = types.SimpleNamespace(name="heal_run_tests", args={})

        resp1 = types.SimpleNamespace(function_calls=[fc_write, fc_note, fc_test], candidates=[], text="")
        resp2 = types.SimpleNamespace(function_calls=[], candidates=[], text="Fixed helper.py to VALUE = 2.")

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [resp1, resp2]

        with (
            patch("self_heal._create_client", return_value=fake_client),
            patch("self_heal.heal_run_tests", return_value=(True, "py_compile: OK\nRan 1 test\nOK")) as test_mock,
        ):
            out = self_heal.run_self_heal("Set VALUE to 2", auto_restart=True)

        test_mock.assert_called_once()
        restart_cb.assert_called_once_with()
        self.assertIn("Fixed helper.py", out)
        self.assertIn("Restarting Mave", out)
        with open(os.path.join(self.repo_dir, "helper.py"), "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "VALUE = 2\n")
        self.assertIn("Updated VALUE to 2 safely", self_heal.load_debug_notes())

        latest = self_heal.list_heal_history(1)[0]
        self.assertEqual(latest["status"], "succeeded")
        self.assertTrue(latest["tests_passed"])
        self.assertTrue(latest["restarted"])

        # auto_restart=False skips restart callback even when tests pass
        restart_cb.reset_mock()
        fake_client.models.generate_content.side_effect = [
            types.SimpleNamespace(function_calls=[fc_write], candidates=[], text=""),
            types.SimpleNamespace(function_calls=[], candidates=[], text="Updated without restart."),
        ]
        with (
            patch("self_heal._create_client", return_value=fake_client),
            patch("self_heal.heal_run_tests", return_value=(True, "OK")),
        ):
            out_no_restart = self_heal.run_self_heal("Update quietly", auto_restart=False)
        restart_cb.assert_not_called()
        self.assertNotIn("Restarting Mave", out_no_restart)
        self.assertFalse(self_heal.list_heal_history(1)[0]["restarted"])

    def test_heal_run_tests_and_restart_process_cross_platform(self):
        # heal_run_tests invokes py_compile + unittest without shell=True
        fake_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK", stderr="")
        with patch("self_heal.subprocess.run", return_value=fake_ok) as run_mock:
            passed, output = self_heal.heal_run_tests()
        self.assertTrue(passed)
        self.assertIn("py_compile: OK", output)
        self.assertEqual(run_mock.call_count, 2)
        for call in run_mock.call_args_list:
            self.assertFalse(call.kwargs.get("shell", False))
            self.assertEqual(call.args[0][0], sys.executable)

        # restart_process on Windows vs Linux
        fake_proc = types.SimpleNamespace(pid=4242)
        with (
            patch("self_heal.sys.platform", "win32"),
            patch("self_heal.os.name", "nt"),
            patch("self_heal.subprocess.Popen", return_value=fake_proc) as popen_win,
        ):
            pid = self_heal.restart_process()
            self.assertEqual(pid, 4242)
            self.assertEqual(popen_win.call_args.args[0], [sys.executable, os.path.join(self.repo_dir, "main.py")])
            self.assertIn("creationflags", popen_win.call_args.kwargs)

        with (
            patch("self_heal.sys.platform", "linux"),
            patch("self_heal.os.name", "posix"),
            patch("self_heal.subprocess.Popen", return_value=fake_proc) as popen_lin,
        ):
            pid = self_heal.restart_process()
            self.assertEqual(pid, 4242)
            self.assertTrue(popen_lin.call_args.kwargs.get("start_new_session"))

    def test_tools_registry_and_coding_agent_self_heal_in_both_modes(self):
        for mode in ("assistant", "developer"):
            tool_names = {
                decl.name
                for tool in tools_registry.get_tools_for_mode(mode)
                for decl in tool.function_declarations
            }
            self.assertIn("self_heal_application", tool_names)

            with patch.object(self_heal, "run_self_heal", return_value=f"healed-{mode}") as run_mock:
                fc = types.SimpleNamespace(
                    name="self_heal_application",
                    args={"issue": f"bug in {mode}", "auto_restart": False},
                )
                res = tools_registry.handle_tool_call(fc, mode=mode)
                self.assertEqual(res, {"result": f"healed-{mode}"})
                run_mock.assert_called_once_with(f"bug in {mode}", auto_restart=False)

        # Developer chat loop (coding_agent.run_dev_chat_turn) also exposes & dispatches self_heal_application
        fc_heal = types.SimpleNamespace(
            name="self_heal_application",
            args={"issue": "fix dev animation", "auto_restart": True},
        )
        resp1 = types.SimpleNamespace(function_calls=[fc_heal], candidates=[], text="")
        resp2 = types.SimpleNamespace(function_calls=[], candidates=[], text="Self-heal ran cleanly.")
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [resp1, resp2]

        with (
            patch("coding_agent._create_client", return_value=fake_client),
            patch("self_heal.run_self_heal", return_value="Self-heal verified.") as dev_heal_mock,
        ):
            result = coding_agent.run_dev_chat_turn(
                task="Please self-heal the dev animation",
                project_dir=self.outside_dir,
            )
        dev_heal_mock.assert_called_once_with("fix dev animation", auto_restart=True)
        self.assertEqual(result["assistant_text"], "Self-heal ran cleanly.")


if __name__ == "__main__":
    unittest.main()
