"""Tests for memory.py and tools_schedule.py using isolated temp files."""

from datetime import datetime, timedelta
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import memory
import tools_schedule


class TestMemoryAndSchedule(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.mem_file = os.path.join(self._tmp.name, "memory.json")
        self.conv_file = os.path.join(self._tmp.name, "conversations.jsonl")
        self.sched_file = os.path.join(self._tmp.name, "schedule.json")

        self.p_mem = patch.object(memory, "MEMORY_FILE", self.mem_file)
        self.p_conv = patch.object(memory, "CONVERSATION_LOG_FILE", self.conv_file)
        self.p_sched = patch.object(tools_schedule, "SCHEDULE_FILE", self.sched_file)
        self.p_mem.start()
        self.p_conv.start()
        self.p_sched.start()

    def tearDown(self):
        self.p_mem.stop()
        self.p_conv.stop()
        self.p_sched.stop()
        self._tmp.cleanup()

    def test_facts_crud_and_thread_safety(self):
        self.assertEqual(memory.list_facts(), [])
        self.assertTrue(memory.add_fact("User lives in Seattle"))
        self.assertFalse(memory.add_fact("user lives in seattle"))  # dedupe
        self.assertTrue(memory.add_fact("User likes dark roast coffee"))
        self.assertTrue(memory.add_fact("User prefers dark mode"))

        facts = memory.list_facts()
        self.assertEqual(len(facts), 3)

        # Ambiguous substring ("dark") prompts for clarification
        ambig = memory.forget_fact("dark")
        self.assertIn("Multiple facts match", ambig)
        self.assertEqual(len(memory.list_facts()), 3)

        # Remove by 1-based index
        res_idx = memory.forget_fact("#2")
        self.assertIn("Forgot fact #2", res_idx)
        self.assertEqual(memory.list_facts(), ["User lives in Seattle", "User prefers dark mode"])

        # Remove by unique substring
        res_sub = memory.forget_fact("seattle")
        self.assertIn("Forgot fact:", res_sub)
        self.assertEqual(memory.list_facts(), ["User prefers dark mode"])

        # Out-of-range index
        self.assertIn("out of range", memory.forget_fact("99"))

        # Concurrent fact writes do not corrupt JSON
        errors = []

        def worker(i):
            try:
                memory.add_fact(f"Concurrent fact {i}")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(memory.list_facts()), 11)

    def test_fts5_search_whole_words_dates_and_fallback(self):
        # Seed preexisting JSONL before indexing to test backward-compatible sync
        entries = [
            {"timestamp": "2026-11-01T10:00:00", "user": "I went to a birthday party", "assistant": "Sounds fun!"},
            {"timestamp": "2026-11-15T12:00:00", "user": "I love modern art galleries", "assistant": "Great hobby."},
            {"timestamp": "2026-12-02T09:00:00", "user": "Planning a trip to Japan", "assistant": "When are you going?"},
        ]
        with open(self.conv_file, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

        # Whole-word tokenization: "art" must NOT match "party"
        art_hits = memory.search_conversations("art")
        self.assertEqual(len(art_hits), 1)
        self.assertIn("modern art", art_hits[0]["user"])

        # Date filtering
        dec_hits = memory.search_conversations("", date_from="2026-12-01", date_to="2026-12-05")
        self.assertEqual(len(dec_hits), 1)
        self.assertIn("Japan", dec_hits[0]["user"])

        # Incremental append via log_exchange
        memory.log_exchange("Remind me about Kyoto temples", "I'll remember Kyoto.")
        kyoto_hits = memory.search_conversations("Kyoto")
        self.assertEqual(len(kyoto_hits), 1)
        self.assertEqual(kyoto_hits[0]["user"], "Remind me about Kyoto temples")

        # Fallback path when SQLite errors
        with patch.object(memory, "_sync_index_locked", side_effect=sqlite3.OperationalError("locked")):
            fb_hits = memory.search_conversations("Japan")
            self.assertEqual(len(fb_hits), 1)
            self.assertIn("Japan", fb_hits[0]["user"])

    def test_schedule_malformed_entries_and_pruning(self):
        now = datetime.now()
        old_notified = (now - timedelta(days=10)).isoformat(timespec="seconds")
        recent_notified = (now - timedelta(days=1)).isoformat(timespec="seconds")
        past_due = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
        future_due = (now + timedelta(hours=3)).isoformat(timespec="seconds")

        # Write mixed valid + corrupted entries directly
        with open(self.sched_file, "w", encoding="utf-8") as f:
            json.dump([
                "corrupt_non_dict",
                {"id": "bad_iso", "description": "Broken", "when": "not-a-date", "notified": False},
                {"id": "old_one", "description": "Old", "when": old_notified, "notified": True, "notified_at": old_notified},
                {"id": "recent_one", "description": "Recent", "when": recent_notified, "notified": True, "notified_at": recent_notified},
                {"id": "due_one", "description": "Pay bills", "when": past_due, "notified": False},
                {"id": "future_one", "description": "Call mom", "when": future_due, "notified": False},
            ], f)

        # list_reminders must skip corrupt/bad entries without crashing
        listed = tools_schedule.list_reminders()
        self.assertIn("Pay bills", listed)
        self.assertIn("Call mom", listed)
        self.assertNotIn("Broken", listed)

        # get_due_reminders surfaces due_one once and prunes old_one
        due = tools_schedule.get_due_reminders(retention_days=7)
        self.assertEqual([d["id"] for d in due], ["due_one"])
        self.assertEqual(tools_schedule.get_due_reminders(retention_days=7), [])

        with open(self.sched_file, "r", encoding="utf-8") as f:
            saved_ids = [item.get("id") for item in json.load(f) if isinstance(item, dict)]
        self.assertNotIn("old_one", saved_ids)
        self.assertIn("recent_one", saved_ids)
        self.assertIn("due_one", saved_ids)
        self.assertIn("future_one", saved_ids)

        # Adding and removing a reminder works cleanly
        add_msg = tools_schedule.add_reminder("Drink water", (now + timedelta(hours=1)).isoformat(timespec="seconds"))
        self.assertIn("Reminder set", add_msg)
        self.assertIn("Drink water", tools_schedule.list_reminders())

    def test_memory_sqlite_cleanup_unicode_and_schedule_edge_cases(self):
        # Corrupt .fts.db self-heals cleanly without leaking open SQLite handles
        db_path = memory._index_db_path()
        with open(db_path, "wb") as f:
            f.write(b"not a valid sqlite database")

        memory.log_exchange("Let's visit a café in Paris", "Sounds lovely!")
        hits = memory.search_conversations("café")
        self.assertEqual(len(hits), 1)
        self.assertIn("café", hits[0]["user"])

        # Track that SQLite connection is closed on both normal and error paths
        closed_flags = []
        real_connect = sqlite3.connect

        class TrackedConn:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def close(self):
                closed_flags.append(True)
                return self._inner.close()

        with patch("memory.sqlite3.connect", side_effect=lambda *a, **kw: TrackedConn(real_connect(*a, **kw))):
            self.assertEqual(len(memory.search_conversations("Paris")), 1)
            with patch.object(memory, "_insert_exchange_row", side_effect=sqlite3.OperationalError("write err")):
                memory.log_exchange("trigger rollback", "still logs to jsonl")
        self.assertEqual(len(closed_flags), 2)

        # Bool / non-ASCII-digit validation in memory
        self.assertFalse(memory.add_fact(True))
        memory.add_fact("Fact one")
        self.assertIn("Invalid", memory.forget_fact(True))
        self.assertIn("No saved fact", memory.forget_fact("²"))

        # Schedule edge cases: UTC 'Z' suffix, bool rejection, bool retention_days
        self.assertIsNotNone(tools_schedule._parse_iso("2026-12-05T10:30:00Z"))
        self.assertIsNotNone(tools_schedule._parse_iso("2026-12-05T10:30:00z"))
        self.assertEqual(tools_schedule.add_reminder(True, "2026-12-05T10:30:00Z"), "No reminder description given.")
        past_utc = (datetime.utcnow() - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        tools_schedule.add_reminder("UTC reminder", past_utc)
        due = tools_schedule.get_due_reminders(retention_days=True)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["description"], "UTC reminder")


if __name__ == "__main__":
    unittest.main()
