"""Cross-platform and error-handling tests for tools_web.py and tools_spotify.py."""

import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import config
import tools_spotify
import tools_web


class TestWebAndSpotify(unittest.TestCase):
    def test_search_web_formatting_and_timeout(self):
        self.assertEqual(tools_web.search_web("   "), "No search query given.")

        fake_ddgs_mod = types.ModuleType("ddgs")

        class FakeDDGS:
            def __init__(self, timeout=10):
                self.timeout = timeout

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def text(self, query, max_results=5):
                return [{"title": "Py", "body": "Lang", "href": "https://python.org"}]

        fake_ddgs_mod.DDGS = FakeDDGS
        with patch.dict(sys.modules, {"ddgs": fake_ddgs_mod}):
            res = tools_web.search_web("python")
            self.assertIn("Py: Lang (https://python.org)", res)

        class TimeoutDDGS(FakeDDGS):
            def text(self, query, max_results=5):
                raise TimeoutError("timed out")

        fake_ddgs_mod.DDGS = TimeoutDDGS
        with patch.dict(sys.modules, {"ddgs": fake_ddgs_mod}):
            self.assertIn("timed out", tools_web.search_web("python").lower())

    def test_open_search_linux_xdg_open_fallback(self):
        with (
            patch("tools_web.webbrowser.open", return_value=False),
            patch("tools_web.sys.platform", "linux"),
            patch("tools_web.shutil.which", return_value="/usr/bin/xdg-open"),
            patch("tools_web.subprocess.Popen") as popen_mock,
        ):
            res = tools_web.open_search("cats", engine="duckduckgo")
            self.assertIn("Opened duckduckgo", res)
            args, kwargs = popen_mock.call_args
            self.assertEqual(args[0][0], "/usr/bin/xdg-open")
            self.assertIn("duckduckgo.com/?q=cats", args[0][1])
            self.assertTrue(kwargs.get("start_new_session"))

    def test_spotify_headless_linux_and_friendly_errors(self):
        with patch("tools_spotify.sys.platform", "linux"), patch.dict(os.environ, {}, clear=True):
            self.assertFalse(tools_spotify._can_open_browser())

        with patch("tools_spotify.sys.platform", "linux"), patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True):
            self.assertTrue(tools_spotify._can_open_browser())

        # Friendly errors
        self.assertIn("timed out", tools_spotify._friendly_error(TimeoutError("read timed out")).lower())
        self.assertIn("Premium", tools_spotify._friendly_error(RuntimeError("403 Forbidden: Premium required")))
        self.assertIn("No active Spotify device", tools_spotify._friendly_error(RuntimeError("404 NO_ACTIVE_DEVICE")))
        self.assertIn("rate limit", tools_spotify._friendly_error(RuntimeError("429 Too Many Requests")).lower())

        # Missing credentials returns clear message without touching real .spotify_cache
        with (
            patch.object(tools_spotify, "_client", None),
            patch.object(tools_spotify, "_unavailable_reason", None),
            patch.object(config, "SPOTIFY_CLIENT_ID", None),
            patch.object(config, "SPOTIFY_CLIENT_SECRET", None),
        ):
            msg = tools_spotify.pause()
            self.assertIn("SPOTIFY_CLIENT_ID", msg)

        # reset_client clears cached client and unavailable reason
        with (
            patch.object(tools_spotify, "_client", MagicMock()),
            patch.object(tools_spotify, "_unavailable_reason", "old error"),
        ):
            tools_spotify.reset_client()
            self.assertIsNone(tools_spotify._client)
            self.assertIsNone(tools_spotify._unavailable_reason)

        # Mocked playback control
        fake_sp = MagicMock()
        fake_sp.devices.return_value = {"devices": [{"id": "dev1", "is_active": True}]}
        fake_sp.search.return_value = {
            "tracks": {
                "items": [
                    {
                        "name": "Starlight",
                        "artists": [{"name": "Muse"}],
                        "uri": "spotify:track:123",
                    }
                ]
            }
        }
        with patch.object(tools_spotify, "_get_client", return_value=fake_sp):
            res = tools_spotify.play("Starlight")
            self.assertEqual(res, "Playing 'Starlight' by Muse.")
            fake_sp.start_playback.assert_called_once_with(device_id="dev1", uris=["spotify:track:123"])

    def test_web_input_validation_and_spotify_lock_and_error_clearing(self):
        # search_web normalizes invalid timeout/max_results and handles None/malformed results
        captured = {}
        fake_ddgs_mod = types.ModuleType("ddgs")

        class FakeDDGS:
            def __init__(self, timeout=10):
                captured["timeout"] = timeout

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def text(self, query, max_results=5):
                captured["max_results"] = max_results
                return None

        fake_ddgs_mod.DDGS = FakeDDGS
        with patch.dict(sys.modules, {"ddgs": fake_ddgs_mod}):
            res = tools_web.search_web("test", max_results=True, timeout=float("inf"))
            self.assertEqual(res, "No results found.")
            self.assertEqual(captured["max_results"], 5)
            self.assertEqual(captured["timeout"], tools_web.DEFAULT_SEARCH_TIMEOUT)

        # Spotify rejects bool and inf volume
        with patch.object(tools_spotify, "_get_client", return_value=MagicMock()):
            self.assertIn("between 0 and 100", tools_spotify.set_volume(True))
            self.assertIn("between 0 and 100", tools_spotify.set_volume(float("inf")))

        # Spotify clears stale _unavailable_reason when cached client exists or 401 resets auth
        with (
            patch.object(tools_spotify, "_client", MagicMock()),
            patch.object(tools_spotify, "_unavailable_reason", "stale error"),
        ):
            self.assertIsNotNone(tools_spotify._get_client())
            self.assertIsNone(tools_spotify._unavailable_reason)

        with (
            patch.object(tools_spotify, "_client", MagicMock()),
            patch.object(tools_spotify, "_unavailable_reason", "stale error"),
        ):
            err = tools_spotify._friendly_error(RuntimeError("401 invalid_grant"))
            self.assertIn("expired", err.lower())
            self.assertIsNone(tools_spotify._client)
            self.assertIsNone(tools_spotify._unavailable_reason)

        self.assertIn(
            "internet connection",
            tools_spotify._friendly_error(ConnectionError("offline")).lower(),
        )
        self.assertEqual(tools_spotify._extract_track_info(None, fallback_name="Fallback"), ("Fallback", ""))


if __name__ == "__main__":
    unittest.main()
