from datetime import datetime
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time

from config import CONVERSATION_LOG_FILE, MEMORY_FILE

_lock = threading.RLock()

_STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "did", "do",
    "does", "for", "from", "had", "has", "have", "he", "her", "his", "how",
    "i", "in", "is", "it", "its", "me", "my", "of", "on", "or", "our", "she",
    "so", "that", "the", "their", "them", "there", "they", "this", "to", "us",
    "was", "we", "were", "what", "when", "where", "which", "who", "why",
    "will", "with", "would", "you", "your",
})


def _atomic_write_json(path, payload):
    """Write JSON atomically via a temp file in the same directory."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    fd_owned = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd_owned = True
            json.dump(payload, f, indent=2, ensure_ascii=False)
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


def load_facts():
    """Return the list of saved facts, or [] if none exist yet."""
    with _lock:
        if not os.path.exists(MEMORY_FILE):
            return []
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        raw_facts = data.get("facts", [])
        if not isinstance(raw_facts, list):
            return []
        return [
            str(item).strip()
            for item in raw_facts
            if item is not None and str(item).strip()
        ]


def list_facts():
    """Return the list of saved facts in storage order."""
    return load_facts()


def add_fact(fact):
    """Persist a new fact to disk, skipping empty or near-duplicate entries.

    Returns True if a new fact was saved, False otherwise.
    """
    if fact is None or isinstance(fact, bool):
        return False
    fact = (fact if isinstance(fact, str) else str(fact)).strip()
    if not fact:
        return False
    with _lock:
        facts = load_facts()
        if fact.lower() in (f.lower() for f in facts):
            return False
        facts.append(fact)
        _atomic_write_json(MEMORY_FILE, {"facts": facts})
        return True


def forget_fact(fact_or_index):
    """Remove a saved fact by 1-based index or text match.

    Accepts a 1-based integer index (or numeric string like '2' or '#2'),
    an exact case-insensitive match, or a unique case-insensitive substring
    match. Returns a human-readable status message.
    """
    with _lock:
        facts = load_facts()
        if not facts:
            return "No saved facts to forget."

        if isinstance(fact_or_index, bool):
            return "Invalid fact identifier."

        idx = None
        if isinstance(fact_or_index, int):
            idx = fact_or_index
        elif isinstance(fact_or_index, str):
            stripped = fact_or_index.strip()
            if not stripped:
                return "No fact or index specified."
            idx_candidate = stripped.lstrip("#").strip()
            if idx_candidate.isascii() and idx_candidate.isdigit():
                idx = int(idx_candidate)
        else:
            return "Invalid fact identifier."

        if idx is not None:
            if 1 <= idx <= len(facts):
                removed = facts.pop(idx - 1)
                _atomic_write_json(MEMORY_FILE, {"facts": facts})
                return f"Forgot fact #{idx}: \"{removed}\""
            return f"Fact index {idx} is out of range (1-{len(facts)})."

        needle = fact_or_index.strip().lower()
        for i, existing in enumerate(facts):
            if existing.lower() == needle:
                removed = facts.pop(i)
                _atomic_write_json(MEMORY_FILE, {"facts": facts})
                return f"Forgot fact: \"{removed}\""

        matches = [(i, existing) for i, existing in enumerate(facts) if needle in existing.lower()]
        if len(matches) == 1:
            match_idx, removed = matches[0]
            facts.pop(match_idx)
            _atomic_write_json(MEMORY_FILE, {"facts": facts})
            return f"Forgot fact: \"{removed}\""
        if len(matches) > 1:
            preview = "; ".join(f"[{i + 1}] {text}" for i, text in matches[:5])
            return f"Multiple facts match '{fact_or_index}': {preview}. Please specify the number or exact text."

        return f"No saved fact matching '{fact_or_index}'."


def build_system_prompt(base_prompt):
    """Append any saved facts to the base system prompt so Mave carries
    memory across separate runs of the program, not just within a session."""
    base = "" if base_prompt is None else str(base_prompt)
    facts = load_facts()
    if not facts:
        return base
    memory_block = "\n".join(f"- {fact}" for fact in facts)
    return (
        f"{base}\n\n"
        f"Here is what you remember about the user from previous conversations:\n"
        f"{memory_block}\n"
        f"Use this naturally where relevant; don't just recite it back."
    )


def _index_db_path():
    """Derive the SQLite FTS5 index path from CONVERSATION_LOG_FILE."""
    abs_log = os.path.abspath(CONVERSATION_LOG_FILE)
    stem, _ = os.path.splitext(abs_log)
    return f"{stem}.fts.db"


def _init_index_schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sync_meta ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS exchanges ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "timestamp TEXT NOT NULL, "
        "user_text TEXT NOT NULL, "
        "assistant_text TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS exchanges_fts USING fts5("
        "user_text, assistant_text, content='exchanges', content_rowid='id', "
        "tokenize='porter unicode61')"
    )


def _open_index_db():
    db_path = _index_db_path()
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    for attempt in range(2):
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            _init_index_schema(conn)
            return conn
        except sqlite3.DatabaseError as e:
            conn.close()
            msg = str(e).lower()
            if attempt == 0 and ("not a database" in msg or "malformed" in msg):
                try:
                    os.unlink(db_path)
                    continue
                except OSError:
                    raise
            raise
        except Exception:
            conn.close()
            raise


def _get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def _set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def _insert_exchange_row(conn, entry):
    ts = str(entry.get("timestamp") or "")
    user_text = str(entry.get("user") or "")
    assistant_text = str(entry.get("assistant") or "")
    cur = conn.execute(
        "INSERT INTO exchanges (timestamp, user_text, assistant_text) VALUES (?, ?, ?)",
        (ts, user_text, assistant_text),
    )
    conn.execute(
        "INSERT INTO exchanges_fts (rowid, user_text, assistant_text) VALUES (?, ?, ?)",
        (cur.lastrowid, user_text, assistant_text),
    )


def _sync_index_locked():
    """Incrementally sync new JSONL lines from CONVERSATION_LOG_FILE into SQLite FTS5."""
    conn = _open_index_db()
    try:
        abs_log = os.path.abspath(CONVERSATION_LOG_FILE)
        if not os.path.exists(abs_log):
            conn.execute("DELETE FROM exchanges")
            conn.execute("INSERT INTO exchanges_fts(exchanges_fts) VALUES('rebuild')")
            _set_meta(conn, "file_size", "0")
            _set_meta(conn, "file_mtime_ns", "0")
            _set_meta(conn, "log_path", abs_log)
            conn.commit()
            return conn

        stat = os.stat(abs_log)
        synced_path = _get_meta(conn, "log_path", "")
        try:
            synced_size = int(_get_meta(conn, "file_size", "0"))
            synced_mtime = int(_get_meta(conn, "file_mtime_ns", "0"))
        except (TypeError, ValueError):
            synced_size = -1
            synced_mtime = -1

        if (
            synced_path == abs_log
            and synced_size >= 0
            and stat.st_size == synced_size
            and stat.st_mtime_ns == synced_mtime
        ):
            return conn

        # If the log was replaced, truncated, or has invalid metadata, rebuild from byte 0.
        if synced_path != abs_log or synced_size < 0 or stat.st_size < synced_size:
            conn.execute("DELETE FROM exchanges")
            conn.execute("INSERT INTO exchanges_fts(exchanges_fts) VALUES('rebuild')")
            synced_size = 0

        with open(abs_log, "rb") as f:
            f.seek(synced_size)
            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    _insert_exchange_row(conn, entry)
            new_offset = f.tell()

        _set_meta(conn, "log_path", abs_log)
        _set_meta(conn, "file_size", str(new_offset))
        _set_meta(conn, "file_mtime_ns", str(stat.st_mtime_ns))
        conn.commit()
        return conn
    except Exception:
        conn.close()
        raise


def log_exchange(user_text, assistant_text):
    """Permanently append one exchange to the long-term conversation log.
    Unlike the in-memory recent-exchanges list, this survives restarts and
    covers every conversation ever had, not just the current session."""
    user_text = ("" if user_text is None else str(user_text)).strip()
    assistant_text = ("" if assistant_text is None else str(assistant_text)).strip()
    if not user_text and not assistant_text:
        return
    entry = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "user": user_text,
        "assistant": assistant_text,
    }
    with _lock:
        abs_log = os.path.abspath(CONVERSATION_LOG_FILE)
        os.makedirs(os.path.dirname(abs_log), exist_ok=True)
        # Sync any preexisting lines before appending so the index stays aligned.
        conn = None
        try:
            try:
                conn = _sync_index_locked()
            except (sqlite3.Error, OSError):
                conn = None

            with open(abs_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

            if conn is not None:
                try:
                    _insert_exchange_row(conn, entry)
                    stat = os.stat(abs_log)
                    _set_meta(conn, "log_path", abs_log)
                    _set_meta(conn, "file_size", str(stat.st_size))
                    _set_meta(conn, "file_mtime_ns", str(stat.st_mtime_ns))
                    conn.commit()
                except (sqlite3.Error, OSError):
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
        finally:
            if conn is not None:
                conn.close()


def _load_all_exchanges():
    if not os.path.exists(CONVERSATION_LOG_FILE):
        return []
    exchanges = []
    try:
        with open(CONVERSATION_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.lstrip("\ufeff").strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    exchanges.append(entry)
    except OSError:
        return []
    return exchanges


def _tokenize_query(query):
    text = "" if query is None else str(query)
    raw_tokens = re.findall(r"\w+", text.lower())
    meaningful = [t for t in raw_tokens if len(t) >= 2 and t not in _STOP_WORDS]
    if meaningful:
        return list(dict.fromkeys(meaningful))[:32]
    fallback = [t for t in raw_tokens if len(t) >= 2]
    if fallback:
        return list(dict.fromkeys(fallback))[:32]
    return list(dict.fromkeys(raw_tokens))[:32]


def _normalize_date_bounds(date_from, date_to):
    start = (
        str(date_from).strip()
        if date_from is not None and not isinstance(date_from, bool)
        else ""
    ) or None
    end = (
        str(date_to).strip()
        if date_to is not None and not isinstance(date_to, bool)
        else ""
    ) or None
    if end and len(end) == 10 and "T" not in end and " " not in end:
        end = f"{end}T23:59:59.999999"
    return start, end


def _fallback_search(tokens, max_results, date_from, date_to):
    exchanges = _load_all_exchanges()
    if not exchanges:
        return []
    scored = []
    total = len(exchanges)
    for idx, ex in enumerate(exchanges):
        ts = str(ex.get("timestamp") or "")
        if date_from and ts < date_from:
            continue
        if date_to and ts > date_to:
            continue
        if not tokens:
            scored.append((idx, ex))
            continue
        words = set(re.findall(r"\w+", f"{ex.get('user', '')} {ex.get('assistant', '')}".lower()))
        hits = sum(1 for tok in tokens if tok in words)
        if hits > 0:
            recency_bonus = 0.25 * ((idx + 1) / total)
            scored.append((hits + recency_bonus, ex))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [ex for _, ex in scored[:max_results]]


def search_conversations(query, max_results=5, date_from=None, date_to=None):
    """Search long-term conversation history using an incremental SQLite FTS5 index.

    Tokenizes whole words (avoiding substring false positives), ranks by
    BM25 relevance plus a mild recency bonus, and supports optional ISO
    `date_from`/`date_to` filtering while staying backed by `conversations.jsonl`.
    """
    if isinstance(max_results, bool) or not max_results:
        max_results = 5
    else:
        try:
            max_results = max(1, int(max_results))
        except (TypeError, ValueError, OverflowError):
            max_results = 5

    tokens = _tokenize_query(query)
    start_bound, end_bound = _normalize_date_bounds(date_from, date_to)
    if not tokens and not start_bound and not end_bound:
        return []

    with _lock:
        if not os.path.exists(CONVERSATION_LOG_FILE):
            return []
        conn = None
        try:
            conn = _sync_index_locked()
            where_clauses = []
            params = []
            if start_bound:
                where_clauses.append("e.timestamp >= ?")
                params.append(start_bound)
            if end_bound:
                where_clauses.append("e.timestamp <= ?")
                params.append(end_bound)

            if not tokens:
                where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
                sql = (
                    f"SELECT e.timestamp, e.user_text, e.assistant_text "
                    f"FROM exchanges e {where_sql} "
                    f"ORDER BY e.id DESC LIMIT ?"
                )
                rows = conn.execute(sql, (*params, max_results)).fetchall()
                return [
                    {"timestamp": ts, "user": u, "assistant": a}
                    for ts, u, a in rows
                ]

            fts_expr = " OR ".join(f'"{tok}"' for tok in tokens)
            candidate_limit = max(max_results * 5, 25)
            max_id_row = conn.execute("SELECT COALESCE(MAX(id), 1) FROM exchanges").fetchone()
            max_id = max(1, int(max_id_row[0]))

            where_clauses.insert(0, "exchanges_fts MATCH ?")
            params.insert(0, fts_expr)
            where_sql = " AND ".join(where_clauses)

            sql = (
                "SELECT e.id, e.timestamp, e.user_text, e.assistant_text, "
                "bm25(exchanges_fts) AS rank "
                "FROM exchanges_fts "
                "JOIN exchanges e ON e.id = exchanges_fts.rowid "
                f"WHERE {where_sql} "
                "ORDER BY rank ASC, e.id DESC "
                "LIMIT ?"
            )
            rows = conn.execute(sql, (*params, candidate_limit)).fetchall()

            # Combine BM25 relevance (-rank, higher is better) with a small recency boost.
            reranked = []
            for row_id, ts, u, a, rank in rows:
                relevance = -float(rank)
                recency_bonus = 0.25 * (row_id / max_id)
                reranked.append((relevance + recency_bonus, row_id, {
                    "timestamp": ts,
                    "user": u,
                    "assistant": a,
                }))
            reranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return [item[2] for item in reranked[:max_results]]
        except sqlite3.Error:
            return _fallback_search(tokens, max_results, start_bound, end_bound)
        finally:
            if conn is not None:
                conn.close()
