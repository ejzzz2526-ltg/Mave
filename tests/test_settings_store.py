"""Tests for settings_store.py (.env round-trip, config sync, missing API key, model fetch)."""

import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import access_control
import config
import settings_store


class TestSettingsStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.env_path = os.path.join(self._tmp.name, ".env")
        self._orig_environ = os.environ.copy()
        self._orig_mode = access_control.get_access_mode()
        self._orig_config = {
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
                "ACCESS_MODE",
                "CODING_WORKSPACE_DIR",
                "PTT_MODE",
                "PTT_SHORTCUT",
                "BARGE_IN",
                "REMINDER_AUDIO",
            )
            if hasattr(config, attr)
        }

    def tearDown(self):
        for attr, val in self._orig_config.items():
            setattr(config, attr, val)
        access_control.set_access_mode(self._orig_mode)
        os.environ.clear()
        os.environ.update(self._orig_environ)
        self._tmp.cleanup()

    def test_missing_gemini_api_key_allows_clean_import(self):
        env = os.environ.copy()
        env["GEMINI_API_KEY"] = ""
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import config; assert config.GEMINI_API_KEY == ''; print('OK')",
            ],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_env_roundtrip_preserves_comments_and_syncs_config_and_spotify(self):
        with open(self.env_path, "w", encoding="utf-8") as f:
            f.write(
                "# User header comment\n"
                "UNRELATED_KEY=keep_me\n"
                "GEMINI_API_KEY=old-key\n"
            )

        updates = {
            "GEMINI_API_KEY": "AIzaNewKey#1",
            "SPOTIFY_CLIENT_ID": "sp_id_123",
            "SPOTIFY_CLIENT_SECRET": "sp_sec_456",
            "SPOTIFY_REDIRECT_URI": "http://127.0.0.1:9999/cb",
            "MAVE_DEBUG": True,
            "MAVE_VOICE_NAME": "Kore",
            "MAVE_INPUT_DEVICE": "3",
            "MAVE_LIVE_MODEL": "gemini-2.0-flash-live-001",
            "MAVE_CODING_MODEL": "gemini-3-pro-preview",
            "MAVE_ACCESS_MODE": "full control",
            "MAVE_WORKSPACE_DIR": self._tmp.name,
            "MAVE_PTT_MODE": True,
            "MAVE_PTT_SHORTCUT": "ctrl+space",
            "MAVE_BARGE_IN": True,
            "MAVE_REMINDER_AUDIO": False,
        }

        with patch("settings_store.tools_spotify.reset_client") as reset_mock:
            saved = settings_store.save_settings(updates, env_path=self.env_path)
            reset_mock.assert_called_once()

        self.assertEqual(saved["GEMINI_API_KEY"], "AIzaNewKey#1")
        self.assertEqual(saved["MAVE_ACCESS_MODE"], "full_control")
        self.assertTrue(saved["MAVE_DEBUG"])
        self.assertTrue(saved["MAVE_PTT_MODE"])
        self.assertEqual(saved["MAVE_PTT_SHORTCUT"], "Control+Space")
        self.assertFalse(saved["MAVE_REMINDER_AUDIO"])

        # Verify live config attributes and access_control synced
        self.assertEqual(config.GEMINI_API_KEY, "AIzaNewKey#1")
        self.assertEqual(config.SPOTIFY_CLIENT_ID, "sp_id_123")
        self.assertEqual(config.SPOTIFY_CLIENT_SECRET, "sp_sec_456")
        self.assertEqual(config.SPOTIFY_REDIRECT_URI, "http://127.0.0.1:9999/cb")
        self.assertTrue(config.DEBUG)
        self.assertEqual(config.GEMINI_VOICE_NAME, "Kore")
        self.assertEqual(config.INPUT_DEVICE, 3)
        self.assertEqual(config.GEMINI_LIVE_MODEL, "gemini-2.0-flash-live-001")
        self.assertEqual(config.GEMINI_CODING_MODEL, "gemini-3-pro-preview")
        self.assertEqual(config.ACCESS_MODE, "full_control")
        self.assertEqual(access_control.get_access_mode(), "full_control")
        self.assertEqual(config.CODING_WORKSPACE_DIR, self._tmp.name)
        self.assertTrue(config.PTT_MODE)
        self.assertEqual(config.PTT_SHORTCUT, "Control+Space")
        self.assertTrue(config.BARGE_IN)
        self.assertFalse(config.REMINDER_AUDIO)

        # Verify comment & unrelated key preserved on disk
        with open(self.env_path, "r", encoding="utf-8") as f:
            raw = f.read()
        self.assertIn("# User header comment", raw)
        self.assertIn("UNRELATED_KEY=keep_me", raw)

        # Reload from .env into config
        config.GEMINI_API_KEY = ""
        reloaded = settings_store.load_settings(env_path=self.env_path, apply_to_config=True)
        self.assertEqual(reloaded["GEMINI_API_KEY"], "AIzaNewKey#1")
        self.assertEqual(config.GEMINI_API_KEY, "AIzaNewKey#1")
        self.assertEqual(reloaded["MAVE_VOICE_NAME"], "Kore")
        self.assertEqual(reloaded["MAVE_PTT_SHORTCUT"], "Control+Space")

        # Explicit clear ("") persists and disables PTT shortcut without reverting to F8
        with patch("settings_store.tools_spotify.reset_client"):
            cleared = settings_store.save_settings({"MAVE_PTT_SHORTCUT": ""}, env_path=self.env_path)
        self.assertEqual(cleared["MAVE_PTT_SHORTCUT"], "")
        self.assertEqual(config.PTT_SHORTCUT, "")
        reloaded_cleared = settings_store.load_settings(env_path=self.env_path, apply_to_config=False)
        self.assertEqual(reloaded_cleared["MAVE_PTT_SHORTCUT"], "")

    def test_posix_chmod_0600_called_for_env_write(self):
        with (
            patch("settings_store.os.name", "posix"),
            patch("settings_store.os.chmod") as chmod_mock,
        ):
            settings_store.save_settings({"GEMINI_API_KEY": "abc"}, env_path=self.env_path)
        self.assertTrue(
            any(call.args[1] == 0o600 for call in chmod_mock.call_args_list),
            f"Expected chmod 0o600, got: {chmod_mock.call_args_list}",
        )

    def test_fetch_available_models_success_and_fallback(self):
        # Empty key returns configured defaults
        live_fb, coding_fb = settings_store.fetch_available_models("")
        self.assertEqual(live_fb, list(config.LIVE_MODELS))
        self.assertEqual(coding_fb, list(config.CODING_MODELS))

        fake_models = [
            types.SimpleNamespace(
                name="models/gemini-2.5-flash-native-audio-preview-12-2025",
                supported_actions=["bidiGenerateContent"],
            ),
            types.SimpleNamespace(
                name="models/gemini-2.5-pro",
                supported_actions=["generateContent"],
            ),
            types.SimpleNamespace(
                name="models/gemini-embedding-001",
                supported_actions=["embedContent", "generateContent"],
            ),
        ]
        fake_client = MagicMock()
        fake_client.models.list.return_value = fake_models

        with patch("google.genai.Client", return_value=fake_client):
            live, coding = settings_store.fetch_available_models("valid-key")
        self.assertEqual(live, ["gemini-2.5-flash-native-audio-preview-12-2025"])
        self.assertEqual(coding, ["gemini-2.5-pro"])

        # Network/API error falls back safely
        with patch("google.genai.Client", side_effect=RuntimeError("network down")):
            live_err, coding_err = settings_store.fetch_available_models("valid-key")
        self.assertEqual(live_err, list(config.LIVE_MODELS))
        self.assertEqual(coding_err, list(config.CODING_MODELS))

    def test_drive_root_normalization_and_duplicate_key_cleanup(self):
        with open(self.env_path, "w", encoding="utf-8") as f:
            f.write(
                "GEMINI_API_KEY=first\n"
                "GEMINI_API_KEY=second\n"
                "MAVE_WORKSPACE_DIR=C:\n"
            )
        with patch("settings_store.os.name", "nt"):
            loaded = settings_store.load_settings(env_path=self.env_path, apply_to_config=False)
            self.assertEqual(loaded["MAVE_WORKSPACE_DIR"], "C:\\")
            saved = settings_store.save_settings({"GEMINI_API_KEY": "deduped"}, env_path=self.env_path)
            self.assertEqual(saved["MAVE_WORKSPACE_DIR"], "C:\\")

        with open(self.env_path, "r", encoding="utf-8") as f:
            key_lines = [line for line in f.read().splitlines() if line.startswith("GEMINI_API_KEY=")]
        self.assertEqual(key_lines, ["GEMINI_API_KEY=deduped"])


if __name__ == "__main__":
    unittest.main()
