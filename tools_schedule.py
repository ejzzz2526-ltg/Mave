from datetime import datetime, timedelta
import json
import os
import sys
import tempfile
import threading
import time
import uuid

from config import SCHEDULE_FILE

_lock = threading.RLock()

# Keep already-notified reminders for 7 days so schedule.json stays bounded.
DEFAULT_RETENTION_DAYS = 7


def _load():
    if not os.path.exists(SCHEDULE_FILE):
        return []
    try:
        with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError):
        return []


def _save(items):
    abs_path = os.path.abspath(SCHEDULE_FILE)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    fd_owned = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd_owned = True
            json.dump(items, f, indent=2, ensure_ascii=False)
        for attempt in range(5):
            try:
                os.replace(tmp_path, abs_path)
                break
            except PermissionError:
                if sys.platform != "win32" or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        if not fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _parse_iso(value):
    """Parse an ISO 8601 timestamp safely, returning None on malformed values."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # Python 3.10 fromisoformat() does not accept a trailing 'Z' UTC designator.
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is not None:
        try:
            dt = dt.astimezone().replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    return dt


def _prune_expired_notified(items, now, retention_days):
    """Remove notified reminders older than retention_days."""
    if retention_days is None or isinstance(retention_days, bool) or retention_days < 0:
        return items, False
    cutoff = now - timedelta(days=retention_days)
    kept = []
    pruned = False
    for item in items:
        if isinstance(item, dict) and item.get("notified"):
            ref_dt = _parse_iso(item.get("notified_at")) or _parse_iso(item.get("when"))
            if ref_dt is not None and ref_dt < cutoff:
                pruned = True
                continue
        kept.append(item)
    return kept, pruned


def add_reminder(description, when_iso):
    """when_iso should be an ISO 8601 datetime string, e.g. 2026-08-29T14:30:00."""
    if description is None or isinstance(description, bool):
        description = ""
    elif not isinstance(description, str):
        description = str(description)
    description = description.strip()
    if not description:
        return "No reminder description given."
    when = _parse_iso(when_iso)
    if when is None:
        return f"'{when_iso}' isn't a datetime I can understand - expected ISO format like 2026-08-29T14:30:00."
    with _lock:
        items = _load()
        items, _ = _prune_expired_notified(items, datetime.now(), DEFAULT_RETENTION_DAYS)
        existing_ids = {
            str(item.get("id")).strip()
            for item in items
            if isinstance(item, dict) and item.get("id") is not None
        }
        reminder_id = uuid.uuid4().hex[:8]
        while reminder_id in existing_ids:
            reminder_id = uuid.uuid4().hex[:8]
        items.append({
            "id": reminder_id,
            "description": description,
            "when": when.isoformat(),
            "notified": False,
        })
        _save(items)
    return f"Reminder set: \"{description}\" for {when.strftime('%A, %B %d at %I:%M %p')}."


def list_reminders():
    with _lock:
        raw_items = _load()
    upcoming = []
    for item in raw_items:
        if not isinstance(item, dict) or item.get("notified"):
            continue
        when = _parse_iso(item.get("when"))
        if when is None:
            continue
        upcoming.append((when, item))
    if not upcoming:
        return "No upcoming reminders."
    upcoming.sort(key=lambda pair: pair[0])
    lines = []
    for when, item in upcoming:
        raw_id = item.get("id")
        rid = str(raw_id).strip() if raw_id is not None else ""
        rid = rid or "?"
        raw_desc = item.get("description")
        desc = str(raw_desc).strip() if raw_desc is not None else ""
        desc = desc or "(no description)"
        lines.append(f"[{rid}] {desc} - {when.strftime('%A, %B %d at %I:%M %p')}")
    return "\n".join(lines)


def remove_reminder(reminder_id):
    if reminder_id is None or isinstance(reminder_id, bool):
        reminder_id = ""
    elif not isinstance(reminder_id, str):
        reminder_id = str(reminder_id)
    reminder_id = reminder_id.strip()
    if not reminder_id:
        return "No reminder id given."
    with _lock:
        items = _load()
        remaining = [
            i for i in items
            if not (isinstance(i, dict) and str(i.get("id") or "").strip() == reminder_id)
        ]
        if len(remaining) == len(items):
            return f"No reminder found with id '{reminder_id}'. Use list_reminders to see valid ids."
        _save(remaining)
    return "Reminder cancelled."


def get_due_reminders(retention_days=DEFAULT_RETENTION_DAYS):
    """Returns reminders whose time has passed and haven't been surfaced
    yet, marks them as notified so they're only reported once, and prunes
    old notified reminders past the retention window."""
    now = datetime.now()
    due_pairs = []
    with _lock:
        items = _load()
        changed = False
        for item in items:
            if not isinstance(item, dict) or item.get("notified"):
                continue
            when = _parse_iso(item.get("when"))
            if when is None:
                continue
            if when <= now:
                item["notified"] = True
                item["notified_at"] = now.isoformat(timespec="seconds")
                due_pairs.append((when, item))
                changed = True
        items, pruned = _prune_expired_notified(items, now, retention_days)
        if changed or pruned:
            _save(items)
    due_pairs.sort(key=lambda pair: pair[0])
    return [item for _, item in due_pairs]
