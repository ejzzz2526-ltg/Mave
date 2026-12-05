import os
import sys
import threading

import config

DEFAULT_REQUEST_TIMEOUT = 10

_lock = threading.RLock()
_client = None
_unavailable_reason = None


def reset_client():
    """Clear the cached Spotify client and error state so updated config takes effect."""
    global _client, _unavailable_reason
    with _lock:
        _client = None
        _unavailable_reason = None


def _can_open_browser():
    """Return True if a graphical browser launch is plausible on this platform."""
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def _get_unavailable_reason():
    """Read _unavailable_reason safely under _lock."""
    with _lock:
        return _unavailable_reason or "Spotify is currently unavailable."


def _get_client():
    """Lazily creates and caches the authenticated Spotify client. Returns
    None (with _unavailable_reason set) if Spotify isn't configured or auth
    fails, so callers can report a clear message instead of crashing.

    NOTE: the very first call, before a cached token exists, opens a
    browser for the user to log in and approve access - this blocks
    whatever thread calls it until that finishes. Run spotify_setup.py once
    beforehand so this has already happened before the assistant is live.
    """
    global _client, _unavailable_reason
    with _lock:
        if _client is not None:
            _unavailable_reason = None
            return _client
        raw_id = getattr(config, "SPOTIFY_CLIENT_ID", None)
        raw_secret = getattr(config, "SPOTIFY_CLIENT_SECRET", None)
        raw_redirect = getattr(config, "SPOTIFY_REDIRECT_URI", None)
        client_id = raw_id.strip() if isinstance(raw_id, str) else ""
        client_secret = raw_secret.strip() if isinstance(raw_secret, str) else ""
        redirect_uri = (
            raw_redirect.strip() if isinstance(raw_redirect, str) else ""
        ) or "http://127.0.0.1:8888/callback"
        scope = getattr(
            config,
            "SPOTIFY_SCOPE",
            "user-modify-playback-state user-read-playback-state user-read-currently-playing",
        )
        cache_path = getattr(config, "SPOTIFY_CACHE_PATH", ".spotify_cache")

        if not client_id or not client_secret:
            _unavailable_reason = (
                "Spotify isn't set up yet - SPOTIFY_CLIENT_ID and "
                "SPOTIFY_CLIENT_SECRET need to be configured in Options -> API Keys (or .env)."
            )
            return None
        try:
            import spotipy
            from spotipy.oauth2 import SpotifyOAuth
        except ImportError:
            _unavailable_reason = (
                "Spotify isn't set up yet - the 'spotipy' package needs to be "
                "installed (pip install spotipy)."
            )
            return None
        try:
            auth_kwargs = dict(
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=redirect_uri,
                scope=scope,
                cache_path=cache_path,
                open_browser=_can_open_browser(),
                requests_timeout=DEFAULT_REQUEST_TIMEOUT,
            )
            try:
                auth_manager = SpotifyOAuth(**auth_kwargs)
            except TypeError:
                auth_kwargs.pop("requests_timeout", None)
                auth_manager = SpotifyOAuth(**auth_kwargs)

            client_kwargs = dict(
                auth_manager=auth_manager,
                requests_timeout=DEFAULT_REQUEST_TIMEOUT,
                retries=1,
            )
            try:
                _client = spotipy.Spotify(**client_kwargs)
            except TypeError:
                _client = spotipy.Spotify(auth_manager=auth_manager)
            _unavailable_reason = None
        except Exception as e:
            _client = None
            _unavailable_reason = f"Couldn't connect to Spotify: {e}"
            return None
        return _client


def _active_device_id(sp):
    """Finds a device to target if nothing is currently active, so playback
    commands don't just fail the moment nothing happens to already be
    playing somewhere."""
    try:
        response = sp.devices() or {}
        devices = response.get("devices") or []
    except Exception:
        return None
    if not devices:
        return None
    for d in devices:
        if d.get("is_active") and d.get("id"):
            return d["id"]
    for d in devices:
        if d.get("id"):
            return d["id"]
    return None


def _extract_track_info(track, fallback_name=""):
    """Safely extract (track_name, primary_artist) from a Spotify track payload."""
    if not isinstance(track, dict):
        return fallback_name, ""
    raw_name = track.get("name")
    name = (raw_name.strip() if isinstance(raw_name, str) else "") or fallback_name
    artists = track.get("artists") or []
    artist = ""
    if isinstance(artists, list) and artists and isinstance(artists[0], dict):
        raw_artist = artists[0].get("name")
        if isinstance(raw_artist, str):
            artist = raw_artist.strip()
    return name, artist


def _friendly_error(e):
    global _client, _unavailable_reason
    msg = str(e)
    lower = msg.lower()
    if isinstance(e, TimeoutError) or "timeout" in lower or "timed out" in lower:
        return "Spotify request timed out - check your internet connection and try again."
    if (
        isinstance(e, ConnectionError)
        or "connectionerror" in lower
        or "failed to establish a new connection" in lower
        or "nameresolutionerror" in lower
    ):
        return "Couldn't reach Spotify - check your internet connection."
    if "401" in msg or "invalid_grant" in lower or ("token" in lower and "expired" in lower):
        with _lock:
            _client = None
            _unavailable_reason = None
        return "Spotify authorization expired or failed - run spotify_setup.py to re-authorize."
    if "premium" in lower or "403" in msg:
        return "Spotify playback control needs a Premium account - this account might not have one."
    if "no_active_device" in lower or "no active device" in lower or "404" in msg:
        return "No active Spotify device found - open Spotify on a phone, computer, or web player first."
    if "429" in msg or "rate limit" in lower:
        return "Spotify rate limit reached - wait a moment and try again."
    return f"Spotify error: {msg}"


def play(query=""):
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    if query is None or isinstance(query, bool):
        query = ""
    elif not isinstance(query, str):
        query = str(query)
    query = query.strip()
    try:
        if query:
            results = sp.search(q=query, limit=1, type="track") or {}
            items = (results.get("tracks") or {}).get("items") or []
            if not items:
                return f"Couldn't find '{query}' on Spotify."
            track = items[0]
            name, artist = _extract_track_info(track, fallback_name=query)
            uri = track.get("uri") if isinstance(track, dict) else None
            if not uri:
                return f"Couldn't play '{query}' - missing track URI."
            device_id = _active_device_id(sp)
            sp.start_playback(device_id=device_id, uris=[uri])
            return f"Playing '{name}' by {artist}." if artist else f"Playing '{name}'."
        device_id = _active_device_id(sp)
        sp.start_playback(device_id=device_id)
        return "Resumed playback."
    except Exception as e:
        return _friendly_error(e)


def pause():
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    try:
        sp.pause_playback()
        return "Paused."
    except Exception as e:
        return _friendly_error(e)


def next_track():
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    try:
        sp.next_track()
        return "Skipped to the next track."
    except Exception as e:
        return _friendly_error(e)


def previous_track():
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    try:
        sp.previous_track()
        return "Went back to the previous track."
    except Exception as e:
        return _friendly_error(e)


def set_volume(percent):
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    if isinstance(percent, bool):
        return "Volume must be a number between 0 and 100."
    try:
        percent = max(0, min(100, int(percent)))
    except (ValueError, TypeError, OverflowError):
        return "Volume must be a number between 0 and 100."
    try:
        sp.volume(percent)
        return f"Volume set to {percent}%."
    except Exception as e:
        return _friendly_error(e)


def current_track():
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    try:
        current = sp.current_playback()
        if not current or not current.get("item"):
            return "Nothing is currently playing."
        item = current["item"]
        name, artist = _extract_track_info(item)
        state = "playing" if current.get("is_playing") else "paused"
        return f"Currently {state}: '{name}' by {artist}." if artist else f"Currently {state}: '{name}'."
    except Exception as e:
        return _friendly_error(e)


def add_to_queue(query):
    sp = _get_client()
    if sp is None:
        return _get_unavailable_reason()
    if query is None or isinstance(query, bool):
        query = ""
    elif not isinstance(query, str):
        query = str(query)
    query = query.strip()
    if not query:
        return "No song given to queue."
    try:
        results = sp.search(q=query, limit=1, type="track") or {}
        items = (results.get("tracks") or {}).get("items") or []
        if not items:
            return f"Couldn't find '{query}' on Spotify."
        track = items[0]
        uri = track.get("uri") if isinstance(track, dict) else None
        if not uri:
            return f"Couldn't queue '{query}' - missing track URI."
        sp.add_to_queue(uri)
        name, artist = _extract_track_info(track, fallback_name=query)
        return f"Added '{name}' by {artist} to the queue." if artist else f"Added '{name}' to the queue."
    except Exception as e:
        return _friendly_error(e)
