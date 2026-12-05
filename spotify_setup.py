"""
Run this once, by itself, to authorize Mave with Spotify:

    python spotify_setup.py

It'll open your browser to log in and approve access. After you approve,
the access token gets cached locally (.spotify_cache) and refreshed
automatically from then on - you won't need to do this again unless you
revoke access or delete the cache file.

Do this BEFORE running main.py the first time - if it happens instead
during a live conversation, Mave would sit blocked waiting for you to
finish in the browser.
"""
import tools_spotify

print("Opening your browser to authorize Spotify access...")
result = tools_spotify.current_track()
print(result)

if result and "isn't set up" in result:
    print("\nSpotify isn't configured yet - check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in your .env file.")
elif result and result.startswith("Couldn't connect"):
    print("\nSomething went wrong during authorization - see the error above.")
else:
    print("\nSpotify is set up. You can run main.py now.")