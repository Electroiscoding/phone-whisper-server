import json
import sqlite3
import time
from pathlib import Path

MAX_RETRIES = 5


class OutboxStore:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self):
        with self._conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS outbox_events (
                    id TEXT PRIMARY KEY,
                    event_json TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS notifier_seen (
                    key TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                )"""
            )

    def mark_seen(self, key):
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO notifier_seen (key, created_at) VALUES (?, ?)",
                (key, now),
            )
            return cur.rowcount == 1

    def enqueue(self, event, channels, now=None):
        if not event or not channels:
            return 0
        ts = now if now is not None else time.time()
        raw = json.dumps(event)
        added = 0
        with self._conn() as conn:
            for ch in channels:
                row_id = f"{event['id']}:{ch}"
                cur = conn.execute(
                    """INSERT OR IGNORE INTO outbox_events
                       (id, event_json, channel, status, attempts, next_attempt_at, last_error, created_at)
                       VALUES (?, ?, ?, 'pending', 0, ?, '', ?)""",
                    (row_id, raw, ch, ts, ts),
                )
                added += cur.rowcount
        return added

    def claim_due(self, now=None, limit=20):
        ts = now if now is not None else time.time()
        claimed = []
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT id, event_json, channel, status, attempts
                   FROM outbox_events
                   WHERE status IN ('pending', 'retry_scheduled') AND next_attempt_at <= ?
                   ORDER BY created_at ASC LIMIT ?""",
                (ts, int(limit)),
            ).fetchall()
            for r in rows:
                cur = conn.execute(
                    "UPDATE outbox_events SET status = 'processing' WHERE id = ? AND status = ?",
                    (r["id"], r["status"]),
                )
                if cur.rowcount == 1:
                    claimed.append({
                        "id": r["id"],
                        "event": json.loads(r["event_json"]),
                        "channel": r["channel"],
                        "attempts": r["attempts"],
                    })
        return claimed

    def mark_sent(self, row_id):
        with self._conn() as conn:
            conn.execute(
                "UPDATE outbox_events SET status = 'sent', last_error = '' WHERE id = ?",
                (row_id,),
            )

    def mark_failed(self, row_id, prev_attempts, error_msg, now=None):
        ts = now if now is not None else time.time()
        attempts = int(prev_attempts) + 1
        if attempts >= MAX_RETRIES:
            status = "dead_letter"
            nxt = ts
        else:
            status = "retry_scheduled"
            nxt = ts + min(3600, 5 * (2 ** (attempts - 1)))
        with self._conn() as conn:
            conn.execute(
                """UPDATE outbox_events
                   SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?
                   WHERE id = ?""",
                (status, attempts, nxt, str(error_msg)[:500], row_id),
            )
        return status, attempts
