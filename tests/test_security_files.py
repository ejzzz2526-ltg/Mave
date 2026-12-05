"""Security and cross-platform tests for tools_files.py."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import access_control
import tools_files


class TestToolsFilesSecurity(unittest.TestCase):
    def setUp(self):
        self._orig_mode = access_control.get_access_mode()
        self._orig_handler = access_control.get_permission_handler()
        access_control.set_access_mode("full_control")
        access_control.set_permission_handler(None)

        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self._sandbox_tmp = tempfile.TemporaryDirectory()
        self.sandbox = self._sandbox_tmp.name
        self.p_read = patch.object(tools_files, "FILES_READ_ROOT", self.root)
        self.p_write = patch.object(tools_files, "FILES_WRITE_ROOT", self.root)
        self.p_sandbox = patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox)
        self.p_read.start()
        self.p_write.start()
        self.p_sandbox.start()

    def tearDown(self):
        self.p_sandbox.stop()
        self.p_read.stop()
        self.p_write.stop()
        self._sandbox_tmp.cleanup()
        self._tmp.cleanup()
        access_control.set_access_mode(self._orig_mode)
        access_control.set_permission_handler(self._orig_handler)

    def test_traversal_and_invalid_paths_blocked(self):
        for bad in (
            "../outside.txt",
            "..\\..\\outside.txt",
            "sub/../../outside.txt",
            "/etc/passwd",
            "foo.txt\x00.txt",
            "notes.txt:ads_stream",
        ):
            res_read = tools_files.read_file(bad)
            res_write = tools_files.write_file(bad, "x")
            res_mkdir = tools_files.create_folder(bad)
            self.assertTrue(
                any(k in res_read.lower() for k in ("outside", "invalid", "unsupported", "denied", "isn't a file")),
                f"Unexpected read_file result for {bad!r}: {res_read}",
            )
            self.assertTrue(
                any(k in res_write.lower() for k in ("outside", "invalid", "unsupported", "denied")),
                f"Unexpected write_file result for {bad!r}: {res_write}",
            )
            self.assertTrue(
                any(k in res_mkdir.lower() for k in ("outside", "invalid", "unsupported", "denied")),
                f"Unexpected create_folder result for {bad!r}: {res_mkdir}",
            )

    def test_posix_backslash_normalization(self):
        with patch.object(tools_files.os, "sep", "/"):
            # On POSIX, backslashes are normalized so ..\..\outside.txt cannot slip through
            norm = tools_files._normalize_relative_path("..\\..\\outside.txt")
            self.assertEqual(norm, "../../outside.txt")

    def test_symlink_escape_blocked(self):
        outside_dir = tempfile.TemporaryDirectory()
        try:
            outside_file = os.path.join(outside_dir.name, "secret.txt")
            with open(outside_file, "w", encoding="utf-8") as f:
                f.write("TOP SECRET")

            link_path = os.path.join(self.root, "escape_link.txt")
            os.symlink(outside_file, link_path)

            self.assertIn("outside", tools_files.read_file("escape_link.txt").lower())
            self.assertIn("outside", tools_files.write_file("escape_link.txt", "overwrite", overwrite=True).lower())
            with open(outside_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "TOP SECRET")
        finally:
            outside_dir.cleanup()

    def test_sensitive_files_and_mave_dir_blocked(self):
        os.makedirs(os.path.join(self.root, ".ssh"), exist_ok=True)
        os.makedirs(os.path.join(self.root, ".git"), exist_ok=True)
        for rel in (".env", ".env.local", ".spotify_cache", ".ssh/id_rsa", ".git/config", "cert.pem", "secrets.json"):
            full = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write("SENSITIVE")

            self.assertIn("denied", tools_files.read_file(rel).lower(), f"read_file allowed {rel}")
            self.assertIn("denied", tools_files.write_file(rel, "evil", overwrite=True).lower(), f"write_file allowed {rel}")

        self.assertIn("denied", tools_files.list_files(".ssh").lower())
        self.assertIn("denied", tools_files.create_folder(".aws/keys").lower())

        # list_files at root should filter out sensitive entries
        with open(os.path.join(self.root, "public.txt"), "w", encoding="utf-8") as f:
            f.write("hello")
        listed = tools_files.list_files("")
        self.assertIn("public.txt", listed)
        for hidden in (".env", ".spotify_cache", ".ssh", ".git", "cert.pem", "secrets.json"):
            self.assertNotIn(hidden, listed)

        # Mave's own directory must always be recognized as sensitive
        self.assertTrue(
            tools_files._is_sensitive_path(os.path.join(tools_files._MAVE_DIR, "config.py"))
        )

    def test_write_file_overwrite_and_backup(self):
        res1 = tools_files.write_file("docs/note.txt", "v1")
        self.assertIn("Saved to", res1)

        # Refuses silent overwrite by default
        res2 = tools_files.write_file("docs/note.txt", "v2")
        self.assertIn("Refusing to overwrite", res2)
        self.assertEqual(tools_files.read_file("docs/note.txt"), "v1")

        # Explicit overwrite=True creates .bak and updates file
        res3 = tools_files.write_file("docs/note.txt", "v2", overwrite=True)
        self.assertIn("backed up to note.txt.bak", res3)
        self.assertEqual(tools_files.read_file("docs/note.txt"), "v2")
        self.assertEqual(tools_files.read_file("docs/note.txt.bak"), "v1")

        # Second overwrite creates a distinct timestamped backup without losing note.txt.bak
        res4 = tools_files.write_file("docs/note.txt", "v3", overwrite=True)
        self.assertIn("backed up to note.txt.bak.", res4)
        self.assertEqual(tools_files.read_file("docs/note.txt"), "v3")
        self.assertEqual(tools_files.read_file("docs/note.txt.bak"), "v1")

    def test_access_control_modes_in_tools_files(self):
        with open(os.path.join(self.root, "workspace.txt"), "w", encoding="utf-8") as f:
            f.write("workspace content")
        with open(os.path.join(self.sandbox, "sandbox.txt"), "w", encoding="utf-8") as f:
            f.write("sandbox content")

        # 1. Restricted mode scopes reads/lists to sandbox and blocks writes/mkdir
        access_control.set_access_mode("restricted")
        self.assertIn("sandbox.txt", tools_files.list_files(""))
        self.assertNotIn("workspace.txt", tools_files.list_files(""))
        self.assertEqual(tools_files.read_file("sandbox.txt"), "sandbox content")
        self.assertIn("isn't a file", tools_files.read_file("workspace.txt"))
        self.assertIn("Restricted", tools_files.write_file("blocked.txt", "nope"))
        self.assertIn("Restricted", tools_files.create_folder("blocked_dir"))
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "blocked.txt")))

        # 2. With-permission mode allows reads directly and prompts for writes/mkdir
        access_control.set_access_mode("with_permission")
        self.assertEqual(tools_files.read_file("workspace.txt"), "workspace content")

        # Fail-closed when no handler is registered
        access_control.set_permission_handler(None)
        self.assertIn("Permission denied", tools_files.write_file("denied.txt", "x"))
        self.assertFalse(os.path.exists(os.path.join(self.root, "denied.txt")))

        # Handler denies -> write/mkdir blocked
        deny_handler = MagicMock(return_value=False)
        access_control.set_permission_handler(deny_handler)
        self.assertIn("Permission denied", tools_files.write_file("denied.txt", "x"))
        self.assertIn("Permission denied", tools_files.create_folder("denied_dir"))
        self.assertEqual(deny_handler.call_count, 2)

        # Handler allows -> write/mkdir succeed
        allow_handler = MagicMock(return_value=True)
        access_control.set_permission_handler(allow_handler)
        self.assertIn("Saved to", tools_files.write_file("approved.txt", "ok"))
        self.assertIn("Created folder", tools_files.create_folder("approved_dir"))
        self.assertEqual(allow_handler.call_count, 2)

        # 3. Full control skips prompts while still blocking secrets
        access_control.set_access_mode("full_control")
        prompt_spy = MagicMock(return_value=False)
        access_control.set_permission_handler(prompt_spy)
        self.assertIn("Saved to", tools_files.write_file("full.txt", "fast"))
        prompt_spy.assert_not_called()
        with open(os.path.join(self.root, ".env"), "w", encoding="utf-8") as f:
            f.write("SECRET=1")
        self.assertIn("denied", tools_files.read_file(".env").lower())
        self.assertIn("denied", tools_files.write_file(".env", "evil", overwrite=True).lower())


class TestToolsFilesEntireDriveAccess(unittest.TestCase):
    def setUp(self):
        self._orig_mode = access_control.get_access_mode()
        self._orig_handler = access_control.get_permission_handler()
        access_control.set_access_mode("full_control")
        access_control.set_permission_handler(None)

        self._ws_tmp = tempfile.TemporaryDirectory()
        self.workspace = self._ws_tmp.name
        self._other_tmp = tempfile.TemporaryDirectory()
        self.other_dir = self._other_tmp.name
        self._sandbox_tmp = tempfile.TemporaryDirectory()
        self.sandbox = self._sandbox_tmp.name

        # Keep FILES_READ_ROOT / FILES_WRITE_ROOT at _INITIAL_* so drive-wide mode is active.
        self.p_read = patch.object(tools_files, "FILES_READ_ROOT", tools_files._INITIAL_READ_ROOT)
        self.p_write = patch.object(tools_files, "FILES_WRITE_ROOT", tools_files._INITIAL_WRITE_ROOT)
        self.p_cfg_read = patch.object(tools_files.config, "FILES_READ_ROOT", tools_files._INITIAL_READ_ROOT)
        self.p_cfg_write = patch.object(tools_files.config, "FILES_WRITE_ROOT", tools_files._INITIAL_WRITE_ROOT)
        self.p_ws = patch.object(tools_files.config, "CODING_WORKSPACE_DIR", self.workspace)
        self.p_sandbox = patch.object(tools_files, "SAFE_SANDBOX_DIR", self.sandbox)
        for p in (self.p_read, self.p_write, self.p_cfg_read, self.p_cfg_write, self.p_ws, self.p_sandbox):
            p.start()

    def tearDown(self):
        for p in (self.p_sandbox, self.p_ws, self.p_cfg_write, self.p_cfg_read, self.p_write, self.p_read):
            p.stop()
        self._sandbox_tmp.cleanup()
        self._other_tmp.cleanup()
        self._ws_tmp.cleanup()
        access_control.set_access_mode(self._orig_mode)
        access_control.set_permission_handler(self._orig_handler)

    def test_relative_workspace_and_absolute_drive_wide_paths(self):
        # Relative path resolves against CODING_WORKSPACE_DIR
        self.assertIn("Created folder", tools_files.create_folder("rel_dir"))
        self.assertIn("Saved to", tools_files.write_file("rel_dir/hello.txt", "from workspace"))
        self.assertEqual(tools_files.read_file("rel_dir/hello.txt"), "from workspace")
        self.assertIn("hello.txt", tools_files.list_files("rel_dir"))

        # Full absolute path outside workspace works in full_control & with_permission
        abs_sub = os.path.join(self.other_dir, "drive_wide_sub")
        abs_file = os.path.join(abs_sub, "note.txt")
        self.assertIn("Created folder", tools_files.create_folder(abs_sub))
        self.assertIn("Saved to", tools_files.write_file(abs_file, "anywhere on drive"))
        self.assertEqual(tools_files.read_file(abs_file), "anywhere on drive")
        self.assertIn("note.txt", tools_files.list_files(abs_sub))

        # with_permission allows reads without prompting, prompts for writes
        access_control.set_access_mode("with_permission")
        prompt_cb = MagicMock(return_value=True)
        access_control.set_permission_handler(prompt_cb)
        self.assertEqual(tools_files.read_file(abs_file), "anywhere on drive")
        prompt_cb.assert_not_called()
        abs_file2 = os.path.join(self.other_dir, "approved.txt")
        self.assertIn("Saved to", tools_files.write_file(abs_file2, "approved"))
        prompt_cb.assert_called_once()

    def test_restricted_mode_stays_sandboxed_to_mave_files(self):
        outside_file = os.path.join(self.other_dir, "secret_outside.txt")
        with open(outside_file, "w", encoding="utf-8") as f:
            f.write("OUTSIDE")
        with open(os.path.join(self.sandbox, "inside.txt"), "w", encoding="utf-8") as f:
            f.write("INSIDE")

        access_control.set_access_mode("restricted")
        self.assertEqual(tools_files.read_file("inside.txt"), "INSIDE")
        self.assertIn("outside", tools_files.read_file(outside_file).lower())
        self.assertIn("outside", tools_files.list_files(self.other_dir).lower())
        self.assertIn("Restricted", tools_files.write_file("new.txt", "blocked"))
        self.assertIn("Restricted", tools_files.create_folder("new_dir"))

    def test_windows_multi_drive_unc_and_protected_write_paths(self):
        with patch.object(tools_files.os, "name", "nt"):
            # Bare drive letter normalizes to C:\
            self.assertEqual(tools_files._normalize_relative_path("C:"), f"C:{os.sep}")
            # Drive-relative and UNC/device paths are rejected
            with self.assertRaises(ValueError):
                tools_files._normalize_relative_path("C:relative.txt")
            with self.assertRaises(ValueError):
                tools_files._normalize_relative_path(r"\\server\share\file.txt")
            with self.assertRaises(ValueError):
                tools_files._normalize_relative_path("//server/share/file.txt")

            # Critical Windows system directories and per-drive metadata dirs blocked on write
            self.assertTrue(tools_files._is_protected_write_path(r"C:\Windows\System32\drivers\etc\hosts"))
            self.assertTrue(tools_files._is_protected_write_path(r"C:\Program Files\SomeApp\app.exe"))
            self.assertTrue(tools_files._is_protected_write_path(r"C:\Program Files (x86)\SomeApp\app.exe"))
            self.assertTrue(tools_files._is_protected_write_path(r"D:\$Recycle.Bin\item.txt"))
            self.assertTrue(tools_files._is_protected_write_path(r"D:\System Volume Information\data"))

            # Non-system D:\ path is allowed for writes
            with patch.object(tools_files.os.path, "realpath", side_effect=lambda p: p), patch.object(
                tools_files.os.path, "abspath", side_effect=lambda p: p
            ):
                self.assertFalse(tools_files._is_protected_write_path(r"D:\Projects\notes.txt"))

        # Multi-drive style write_file block when target is in protected Windows directory
        with patch.object(tools_files, "_is_protected_write_path", return_value=True):
            res = tools_files.write_file(os.path.join(self.other_dir, "sys.dll"), "x")
            self.assertIn("protected system directories", res.lower())

    def test_linux_root_paths_pseudo_fs_and_protected_writes(self):
        with (
            patch.object(tools_files.os, "name", "posix"),
            patch.object(tools_files.os, "sep", "/"),
            patch.object(tools_files.os.path, "realpath", side_effect=lambda p: p),
            patch.object(tools_files.os.path, "abspath", side_effect=lambda p: p),
        ):
            # Pseudo-filesystems and critical POSIX secret files blocked for both reads & writes
            for blocked in ("/proc/cpuinfo", "/sys/kernel/notes", "/dev/sda", "/etc/shadow", "/etc/sudoers"):
                self.assertTrue(tools_files._is_sensitive_path(blocked), f"Expected sensitive: {blocked}")

            # Reading non-sensitive /etc/hosts is allowed, writing /etc/hosts is blocked
            self.assertFalse(tools_files._is_sensitive_path("/etc/hosts"))
            for sys_write in ("/etc/hosts", "/boot/grub/grub.cfg", "/usr/bin/python3", "/bin/sh", "/sbin/init"):
                self.assertTrue(tools_files._is_protected_write_path(sys_write), f"Expected write-protected: {sys_write}")
            self.assertFalse(tools_files._is_protected_write_path("/home/alice/notes.txt"))

    def test_tilde_expansion_and_sensitive_symlink_blocked_in_drive_wide_mode(self):
        fake_home = os.path.join(self.other_dir, "fake_home")
        os.makedirs(fake_home, exist_ok=True)
        with patch.object(tools_files.os.path, "expanduser", side_effect=lambda p: p.replace("~", fake_home, 1) if p.startswith("~") else p):
            self.assertIn("Saved to", tools_files.write_file("~/home_note.txt", "tilde ok"))
            self.assertEqual(tools_files.read_file("~/home_note.txt"), "tilde ok")

        # Symlink inside workspace pointing to a sensitive .env file is blocked
        secret_env = os.path.join(self.other_dir, ".env")
        with open(secret_env, "w", encoding="utf-8") as f:
            f.write("API_KEY=secret")
        link_path = os.path.join(self.workspace, "harmless_name.txt")
        os.symlink(secret_env, link_path)
        self.assertIn("denied", tools_files.read_file("harmless_name.txt").lower())
        self.assertIn("denied", tools_files.write_file("harmless_name.txt", "x", overwrite=True).lower())


if __name__ == "__main__":
    unittest.main()
