"""Security and Windows+Linux cross-platform tests for tools_system.py."""

import asyncio
import os
import subprocess
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import access_control
import tools_system


class TestToolsSystemSecurityAndCrossPlatform(unittest.TestCase):
    def setUp(self):
        self._orig_mode = access_control.get_access_mode()
        self._orig_handler = access_control.get_permission_handler()
        access_control.set_access_mode("full_control")
        access_control.set_permission_handler(None)

    def tearDown(self):
        access_control.set_access_mode(self._orig_mode)
        access_control.set_permission_handler(self._orig_handler)

    def test_open_app_rejects_shell_injection(self):
        with patch("tools_system.subprocess.Popen") as popen_mock:
            for payload in (
                "notepad & calc",
                "chrome; rm -rf /",
                "calc | whoami",
                "$(whoami)",
                "`id`",
                "../../bin/sh",
                "http://evil.com/x",
                "cmd /c dir",
            ):
                res = tools_system.open_app(payload)
                self.assertIn("Invalid", res, f"Payload not rejected: {payload!r} -> {res}")
            popen_mock.assert_not_called()

    def test_open_app_windows_uses_list_popen_no_shell(self):
        with (
            patch("tools_system.platform.system", return_value="Windows"),
            patch("tools_system.shutil.which", return_value=r"C:\Windows\System32\notepad.exe"),
            patch("tools_system.subprocess.Popen") as popen_mock,
        ):
            res = tools_system.open_app("notepad")
            self.assertEqual(res, "Opening notepad.")
            popen_mock.assert_called_once()
            args, kwargs = popen_mock.call_args
            self.assertEqual(args[0], [r"C:\Windows\System32\notepad.exe"])
            self.assertFalse(kwargs.get("shell"))

    def test_open_app_linux_which_gtk_launch_and_uri(self):
        # 1. Direct binary found via shutil.which
        with (
            patch("tools_system.platform.system", return_value="Linux"),
            patch("tools_system.shutil.which", side_effect=lambda cmd: "/usr/bin/firefox" if cmd == "firefox" else None),
            patch("tools_system.subprocess.Popen") as popen_mock,
        ):
            res = tools_system.open_app("firefox")
            self.assertEqual(res, "Opening firefox.")
            args, kwargs = popen_mock.call_args
            self.assertEqual(args[0], ["/usr/bin/firefox"])
            self.assertFalse(kwargs.get("shell"))
            self.assertTrue(kwargs.get("start_new_session"))

        # 2. Allowlisted URI protocol via xdg-open when binary not on PATH
        with (
            patch("tools_system.platform.system", return_value="Linux"),
            patch("tools_system.shutil.which", side_effect=lambda cmd: "/usr/bin/xdg-open" if cmd == "xdg-open" else None),
            patch("tools_system.subprocess.Popen") as popen_mock,
        ):
            res = tools_system.open_app("spotify")
            self.assertEqual(res, "Opening spotify.")
            args, kwargs = popen_mock.call_args
            self.assertEqual(args[0], ["/usr/bin/xdg-open", "spotify:"])
            self.assertFalse(kwargs.get("shell"))

    def test_close_app_protects_self_parents_and_os_processes(self):
        self_pid = os.getpid()

        self_proc = MagicMock()
        self_proc.info = {"pid": self_pid, "name": "python.exe", "exe": r"C:\venv\python.exe"}

        unrelated_proc = MagicMock()
        unrelated_proc.info = {"pid": 999991, "name": "notepad_helper.exe", "exe": r"C:\app\notepad_helper.exe"}

        explorer_proc = MagicMock()
        explorer_proc.info = {"pid": 999992, "name": "explorer.exe", "exe": r"C:\Windows\explorer.exe"}

        with (
            patch("tools_system._get_protected_pids", return_value={self_pid, 1234}),
            patch("tools_system.psutil.process_iter", return_value=[self_proc, unrelated_proc, explorer_proc]),
        ):
            # Must not match Mave's own PID
            res_self = tools_system.close_app("python")
            self.assertIn("Refused to close Mave's own process", res_self)
            self_proc.terminate.assert_not_called()

            # Must not substring-match notepad_helper when closing notepad
            res_sub = tools_system.close_app("notepad")
            self.assertIn("Couldn't find", res_sub)
            unrelated_proc.terminate.assert_not_called()

            # Must refuse protected system process explorer
            res_exp = tools_system.close_app("explorer")
            self.assertIn("Refused to close protected system process", res_exp)
            explorer_proc.terminate.assert_not_called()

    def test_close_app_graceful_terminate_then_kill(self):
        target = MagicMock()
        target.info = {"pid": 55555, "name": "discord.exe", "exe": r"C:\Users\u\Discord.exe"}

        with (
            patch("tools_system._get_protected_pids", return_value={os.getpid()}),
            patch("tools_system.psutil.process_iter", return_value=[target]),
            patch("tools_system.psutil.wait_procs", side_effect=[([], [target]), ([target], [])]),
        ):
            res = tools_system.close_app("discord")
            target.terminate.assert_called_once()
            target.kill.assert_called_once()
            self.assertIn("Closed: discord.exe", res)
            self.assertIn("force-killed", res)

    def test_windows_volume_and_mute_com_in_worker_thread(self):
        fake_comtypes = types.ModuleType("comtypes")
        fake_comtypes.CLSCTX_ALL = 23
        fake_comtypes.CoInitialize = MagicMock()
        fake_comtypes.CoUninitialize = MagicMock()

        fake_endpoint = MagicMock()
        fake_speakers = types.SimpleNamespace(EndpointVolume=fake_endpoint)

        fake_pycaw_pkg = types.ModuleType("pycaw")
        fake_pycaw_mod = types.ModuleType("pycaw.pycaw")
        fake_pycaw_mod.AudioUtilities = types.SimpleNamespace(GetSpeakers=lambda: fake_speakers)
        fake_pycaw_mod.IAudioEndpointVolume = types.SimpleNamespace(_iid_="iid")

        with (
            patch("tools_system.platform.system", return_value="Windows"),
            patch.dict(sys.modules, {
                "comtypes": fake_comtypes,
                "pycaw": fake_pycaw_pkg,
                "pycaw.pycaw": fake_pycaw_mod,
            }),
        ):
            async def run_in_thread():
                r1 = await asyncio.to_thread(tools_system.set_system_volume, 42)
                r2 = await asyncio.to_thread(tools_system.set_system_mute, True)
                return r1, r2

            r1, r2 = asyncio.run(run_in_thread())
            self.assertEqual(r1, "System volume set to 42%.")
            self.assertEqual(r2, "System audio muted.")
            fake_endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(0.42, None)
            fake_endpoint.SetMute.assert_called_once_with(1, None)
            self.assertEqual(fake_comtypes.CoInitialize.call_count, 2)
            self.assertEqual(fake_comtypes.CoUninitialize.call_count, 2)

    def test_linux_volume_and_mute_fallback_no_shell(self):
        # wpctl missing, pactl fails, amixer succeeds
        def fake_which(name):
            return f"/usr/bin/{name}" if name in ("pactl", "amixer") else None

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[0].endswith("pactl"):
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("tools_system.platform.system", return_value="Linux"),
            patch("tools_system.shutil.which", side_effect=fake_which),
            patch("tools_system.subprocess.run", side_effect=fake_run),
        ):
            res_vol = tools_system.set_system_volume(65)
            res_mute = tools_system.set_system_mute(False)

        self.assertEqual(res_vol, "System volume set to 65%.")
        self.assertEqual(res_mute, "System audio unmuted.")
        self.assertTrue(all(kwargs.get("shell") is False for _, kwargs in calls))
        self.assertEqual(calls[1][0], ["/usr/bin/amixer", "-q", "sset", "Master", "65%"])
        self.assertEqual(calls[3][0], ["/usr/bin/amixer", "-q", "sset", "Master", "unmute"])

    def test_system_status_cross_platform_disk_root(self):
        fake_disk = types.SimpleNamespace(free=50 * 1024**3, total=100 * 1024**3)
        fake_mem = types.SimpleNamespace(percent=55.0)
        with (
            patch("tools_system.platform.system", return_value="Linux"),
            patch("tools_system.psutil.sensors_battery", return_value=None),
            patch("tools_system.psutil.disk_usage", return_value=fake_disk) as du_mock,
            patch("tools_system.psutil.cpu_percent", return_value=12.0),
            patch("tools_system.psutil.virtual_memory", return_value=fake_mem),
        ):
            status = tools_system.system_status()
            du_mock.assert_called_once_with("/")
            self.assertIn("Disk: 50.0 GB free of 100.0 GB", status)
            self.assertIn("CPU usage: 12%", status)
            self.assertIn("Memory usage: 55%", status)

    def test_access_control_modes_in_tools_system(self):
        fake_disk = types.SimpleNamespace(free=10 * 1024**3, total=100 * 1024**3)
        fake_mem = types.SimpleNamespace(percent=40.0)
        target = MagicMock()
        target.info = {"pid": 77777, "name": "discord.exe", "exe": r"C:\app\discord.exe"}

        # 1. Restricted mode blocks system controls while allowing system_status
        access_control.set_access_mode("restricted")
        with (
            patch("tools_system.psutil.sensors_battery", return_value=None),
            patch("tools_system.psutil.disk_usage", return_value=fake_disk),
            patch("tools_system.psutil.cpu_percent", return_value=5.0),
            patch("tools_system.psutil.virtual_memory", return_value=fake_mem),
        ):
            self.assertIn("CPU usage: 5%", tools_system.system_status())

        with patch("tools_system.subprocess.Popen") as popen_mock:
            self.assertIn("Restricted", tools_system.open_app("notepad"))
            popen_mock.assert_not_called()
        self.assertIn("Restricted", tools_system.set_system_volume(50))
        self.assertIn("Restricted", tools_system.set_system_mute(True))
        with (
            patch("tools_system._get_protected_pids", return_value={os.getpid()}),
            patch("tools_system.psutil.process_iter", return_value=[target]),
        ):
            self.assertIn("Restricted", tools_system.close_app("discord"))
            target.terminate.assert_not_called()

        # 2. With-permission mode obeys handler allow/deny
        access_control.set_access_mode("with_permission")
        deny_cb = MagicMock(return_value=False)
        access_control.set_permission_handler(deny_cb)
        with (
            patch("tools_system.platform.system", return_value="Windows"),
            patch("tools_system.shutil.which", return_value=r"C:\Windows\System32\notepad.exe"),
            patch("tools_system.subprocess.Popen") as popen_mock,
        ):
            self.assertIn("Permission denied", tools_system.open_app("notepad"))
            popen_mock.assert_not_called()

        allow_cb = MagicMock(return_value=True)
        access_control.set_permission_handler(allow_cb)
        with (
            patch("tools_system.platform.system", return_value="Windows"),
            patch("tools_system.shutil.which", return_value=r"C:\Windows\System32\notepad.exe"),
            patch("tools_system.subprocess.Popen") as popen_mock,
        ):
            self.assertEqual(tools_system.open_app("notepad"), "Opening notepad.")
            popen_mock.assert_called_once()
        allow_cb.assert_called_once()

    def test_input_validation_bool_mute_parsing_and_linux_pcm_fallback(self):
        # Reject bool and inf volume values
        for bad_vol in (True, False, float("inf"), "loud"):
            self.assertIn("Invalid volume percentage", tools_system.set_system_volume(bad_vol))

        # Parse mute strings properly ("false" must NOT behave like bool("false") == True)
        self.assertFalse(tools_system._parse_mute_flag("false"))
        self.assertFalse(tools_system._parse_mute_flag("unmute"))
        self.assertTrue(tools_system._parse_mute_flag("true"))
        self.assertIn("Invalid mute state", tools_system.set_system_mute("maybe"))

        # Reject bool app names
        self.assertEqual(tools_system.open_app(True), "No app name given.")
        self.assertEqual(tools_system.close_app(False), "No app name given.")

        # Refuses protected OS process name directly even if absent from process_iter
        with patch("tools_system.psutil.process_iter", return_value=[]):
            self.assertIn("Refused to close protected system process", tools_system.close_app("svchost"))

        # _process_name_forms splits both '/' and '\'
        self.assertEqual(
            tools_system._process_name_forms({"name": "Code.exe", "exe": "/opt/vscode/Code"}),
            {"code.exe", "code"},
        )

        # Linux volume falls back to amixer PCM when Master fails
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "Master" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="no Master control")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("tools_system.platform.system", return_value="Linux"),
            patch("tools_system.shutil.which", side_effect=lambda name: "/usr/bin/amixer" if name == "amixer" else None),
            patch("tools_system.subprocess.run", side_effect=fake_run),
        ):
            self.assertEqual(tools_system.set_system_volume(50), "System volume set to 50%.")
            self.assertEqual(calls[-1], ["/usr/bin/amixer", "-q", "sset", "PCM", "50%"])


if __name__ == "__main__":
    unittest.main()
