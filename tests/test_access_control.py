"""Unit tests for access_control.py across all 3 machine access modes."""

import threading
import unittest
from unittest.mock import MagicMock

import access_control
import config


class TestAccessControl(unittest.TestCase):
    def setUp(self):
        self._orig_mode = access_control.get_access_mode()
        self._orig_handler = access_control.get_permission_handler()
        self._orig_cfg_mode = getattr(config, "ACCESS_MODE", "with_permission")

    def tearDown(self):
        access_control.set_access_mode(self._orig_mode)
        access_control.set_permission_handler(self._orig_handler)
        config.ACCESS_MODE = self._orig_cfg_mode

    def test_normalize_and_set_access_mode(self):
        self.assertEqual(access_control.normalize_access_mode("Restricted"), "restricted")
        self.assertEqual(access_control.normalize_access_mode("with permission"), "with_permission")
        self.assertEqual(access_control.normalize_access_mode("full-control"), "full_control")

        with self.assertRaises(ValueError):
            access_control.normalize_access_mode("sudo_root")

        self.assertEqual(access_control.set_access_mode("full control"), "full_control")
        self.assertEqual(access_control.get_access_mode(), "full_control")
        self.assertEqual(config.ACCESS_MODE, "full_control")

        with self.assertRaises(TypeError):
            access_control.set_permission_handler("not_callable")

    def test_restricted_mode_blocks_mutations_and_allows_reads(self):
        access_control.set_access_mode("restricted")
        handler = MagicMock(return_value=True)
        access_control.set_permission_handler(handler)

        for read_act in ("list_files", "read_file", "system_status"):
            ok, reason = access_control.authorize(read_act, f"Run {read_act}")
            self.assertTrue(ok)
            self.assertEqual(reason, "")

        for write_act in (
            "write_file",
            "create_folder",
            "open_app",
            "close_app",
            "set_system_volume",
            "set_system_mute",
        ):
            ok, reason = access_control.authorize(write_act, f"Run {write_act}")
            self.assertFalse(ok)
            self.assertIn("Restricted", reason)
            self.assertIn("Options", reason)
        handler.assert_not_called()

    def test_with_permission_mode_prompts_and_fails_closed(self):
        access_control.set_access_mode("with_permission")

        # Reads allowed without prompting
        access_control.set_permission_handler(None)
        self.assertEqual(access_control.authorize("read_file", "Read"), (True, ""))
        self.assertEqual(access_control.authorize("system_status", "Status"), (True, ""))

        # No handler -> fail-closed
        ok, reason = access_control.authorize("write_file", "Write x.txt", "detail")
        self.assertFalse(ok)
        self.assertIn("Permission denied", reason)

        # Handler denies -> denied
        deny_cb = MagicMock(return_value=False)
        access_control.set_permission_handler(deny_cb)
        ok, reason = access_control.authorize("open_app", "Open notepad", "Launch notepad")
        self.assertFalse(ok)
        self.assertIn("Permission denied", reason)
        deny_cb.assert_called_once_with("Open notepad", "Launch notepad")

        # Handler raises -> fail-closed
        err_cb = MagicMock(side_effect=RuntimeError("dialog crashed"))
        access_control.set_permission_handler(err_cb)
        ok, reason = access_control.authorize("set_system_volume", "Volume 50%")
        self.assertFalse(ok)
        self.assertIn("Permission denied", reason)

        # Handler approves -> allowed
        allow_cb = MagicMock(return_value=True)
        access_control.set_permission_handler(allow_cb)
        ok, reason = access_control.authorize("create_folder", "Create docs", "docs")
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_full_control_skips_prompts_and_is_thread_safe(self):
        access_control.set_access_mode("full_control")
        spy = MagicMock(return_value=False)
        access_control.set_permission_handler(spy)

        for action in ("write_file", "create_folder", "open_app", "close_app", "set_system_volume"):
            self.assertEqual(access_control.authorize(action, action), (True, ""))
        spy.assert_not_called()

        # Concurrent mode switches + authorize calls should not race
        errors = []

        def worker(idx):
            try:
                mode = access_control.ACCESS_MODES[idx % len(access_control.ACCESS_MODES)]
                access_control.set_access_mode(mode)
                access_control.authorize("system_status", "check")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
