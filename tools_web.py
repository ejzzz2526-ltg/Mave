import os
import shutil
import subprocess
import sys
from urllib.parse import quote_plus
import webbrowser

SEARCH_ENGINES = {
    "google": "https://www.google.com/search?q={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://duckduckgo.com/?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
}

DEFAULT_SEARCH_TIMEOUT = 10


def _coerce_text(value):
    if value is None or isinstance(value, bool):
        return ""
    return (value if isinstance(value, str) else str(value)).strip()


def _normalize_max_results(max_results):
    if isinstance(max_results, bool) or not max_results:
        return 5
    try:
        return max(1, min(10, int(max_results)))
    except (ValueError, TypeError, OverflowError):
        return 5


def _normalize_timeout(timeout):
    if isinstance(timeout, bool) or timeout is None:
        return DEFAULT_SEARCH_TIMEOUT
    try:
        val = float(timeout)
        if not (val > 0) or val == float("inf"):
            return DEFAULT_SEARCH_TIMEOUT
        return val
    except (ValueError, TypeError, OverflowError):
        return DEFAULT_SEARCH_TIMEOUT


def search_web(query, max_results=5, timeout=DEFAULT_SEARCH_TIMEOUT):
    query = _coerce_text(query)
    if not query:
        return "No search query given."
    max_results = _normalize_max_results(max_results)
    timeout = _normalize_timeout(timeout)

    try:
        from ddgs import DDGS
    except ImportError:
        return (
            "Web search isn't set up yet - the 'ddgs' package needs to be "
            "installed (pip install ddgs)."
        )

    try:
        try:
            ddgs_client = DDGS(timeout=timeout)
        except TypeError:
            ddgs_client = DDGS()
        with ddgs_client as ddgs:
            results = list(ddgs.text(query, max_results=max_results) or [])
    except TimeoutError:
        return "Web search timed out. Please try again."
    except Exception as e:
        msg = str(e)
        if "timeout" in msg.lower() or "timed out" in msg.lower():
            return "Web search timed out. Please try again."
        return f"Web search failed: {e}"

    if not results:
        return "No results found."
    lines = []
    for r in results:
        if not isinstance(r, dict):
            continue
        title = _coerce_text(r.get("title"))
        body = _coerce_text(r.get("body"))
        url = _coerce_text(r.get("href")) or _coerce_text(r.get("url"))
        if not (title or body or url):
            continue
        lines.append(f"- {title}: {body} ({url})")
    return "\n".join(lines) if lines else "No results found."


def _open_url_fallback(url):
    """Platform-specific browser launch fallback when webbrowser.open fails."""
    if sys.platform == "win32" and hasattr(os, "startfile"):
        try:
            os.startfile(url)
            return True
        except Exception as e:
            print(f"[web] os.startfile fallback failed: {e}", flush=True)
            return False

    if sys.platform.startswith("linux"):
        xdg_open = shutil.which("xdg-open")
        if xdg_open:
            try:
                subprocess.Popen(
                    [xdg_open, url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except Exception as e:
                print(f"[web] xdg-open fallback failed: {e}", flush=True)
                return False

    if sys.platform == "darwin":
        open_bin = shutil.which("open")
        if open_bin:
            try:
                subprocess.Popen(
                    [open_bin, url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except Exception as e:
                print(f"[web] open fallback failed: {e}", flush=True)
                return False

    return False


def open_search(query, engine="google"):
    """Actually opens the user's default browser to a search results page -
    this is what lets Mave 'open Google and search X' for real, rather than
    just reading results back by voice (that's search_web above)."""
    query = _coerce_text(query)
    if not query:
        return "No search query given."
    engine = (_coerce_text(engine) or "google").lower()
    used_engine = engine if engine in SEARCH_ENGINES else "google"
    template = SEARCH_ENGINES[used_engine]
    url = template.format(q=quote_plus(query))

    opened = False
    try:
        opened = bool(webbrowser.open(url))
    except Exception as e:
        print(f"[web] webbrowser.open failed: {e}", flush=True)

    if not opened:
        opened = _open_url_fallback(url)

    if not opened:
        return f"Couldn't open a browser window, but here's the link: {url}"
    return f"Opened {used_engine} in the browser and searched for '{query}'."
