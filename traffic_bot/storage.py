"""Persistent recipients and a delivery record for each event and recipient."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


class TelegramStore:
    def __init__(self, path: Path):
        self.path = path
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS telegram_recipients (
                    chat_id INTEGER PRIMARY KEY,
                    active INTEGER NOT NULL CHECK (active IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS telegram_events (
                    event_key TEXT PRIMARY KEY NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_deliveries (
                    event_key TEXT NOT NULL REFERENCES telegram_events(event_key),
                    chat_id INTEGER NOT NULL REFERENCES telegram_recipients(chat_id),
                    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'cancelled')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    PRIMARY KEY (event_key, chat_id)
                );
                CREATE TABLE IF NOT EXISTS telegram_settings (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    sending_enabled INTEGER NOT NULL DEFAULT 1 CHECK (sending_enabled IN (0, 1)),
                    last_replay TEXT
                );
                INSERT OR IGNORE INTO telegram_settings (slot) VALUES (1);
            """)
            db.execute("""
                UPDATE telegram_deliveries SET status = 'cancelled', last_error = 'engineering_replay'
                WHERE event_key GLOB 'replay:*' AND status IN ('pending', 'failed')
            """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def add(self, chat_id: int):
        with self.connection() as db:
            db.execute("""
                INSERT INTO telegram_recipients (chat_id, active) VALUES (?, 1)
                ON CONFLICT (chat_id) DO UPDATE SET active = 1
            """, (chat_id,))

    def disable(self, chat_id: int) -> bool:
        with self.connection() as db:
            changed = db.execute("""
                UPDATE telegram_recipients SET active = 0 WHERE chat_id = ? AND active = 1
            """, (chat_id,)).rowcount
            db.execute("""
                UPDATE telegram_deliveries SET status = 'cancelled'
                WHERE chat_id = ? AND status IN ('pending', 'failed')
            """, (chat_id,))
        return changed == 1

    def is_active(self, chat_id: int) -> bool:
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_recipients WHERE chat_id = ? AND active = 1
            """, (chat_id,)).fetchone() is not None

    def active_count(self) -> int:
        with self.connection() as db:
            return db.execute("SELECT count(*) FROM telegram_recipients WHERE active = 1").fetchone()[0]

    def counts(self) -> dict[str, int]:
        with self.connection() as db:
            return dict(db.execute("SELECT status, count(*) FROM telegram_deliveries GROUP BY status"))

    def sending_enabled(self) -> bool:
        with self.connection() as db:
            return bool(db.execute("SELECT sending_enabled FROM telegram_settings WHERE slot = 1").fetchone()[0])

    def set_sending(self, enabled: bool):
        with self.connection() as db:
            db.execute("UPDATE telegram_settings SET sending_enabled = ? WHERE slot = 1", (enabled,))

    def save_replay_summary(self, summary: dict):
        with self.connection() as db:
            db.execute("UPDATE telegram_settings SET last_replay = ? WHERE slot = 1", (json.dumps(summary),))

    def last_replay(self) -> dict | None:
        with self.connection() as db:
            summary, = db.execute("SELECT last_replay FROM telegram_settings WHERE slot = 1").fetchone()
        return json.loads(summary) if summary is not None else None

    def enqueue(self, event_key: str, event: dict) -> bool:
        payload = json.dumps(event, ensure_ascii=False)
        with self.connection() as db:
            inserted = db.execute("""
                INSERT INTO telegram_events (event_key, payload) VALUES (?, ?)
                ON CONFLICT (event_key) DO NOTHING
            """, (event_key, payload)).rowcount
            if inserted:
                db.execute("""
                    INSERT INTO telegram_deliveries (event_key, chat_id, status)
                    SELECT ?, chat_id, 'pending' FROM telegram_recipients WHERE active = 1
                """, (event_key,))
        return bool(inserted)

    def outstanding(self, include_failed: bool):
        with self.connection() as db:
            return db.execute("""
                SELECT d.event_key, d.chat_id, e.payload
                FROM telegram_deliveries AS d JOIN telegram_events AS e USING (event_key)
                WHERE d.status = 'pending' OR (? AND d.status = 'failed')
                ORDER BY e.rowid, d.chat_id
            """, (include_failed,)).fetchall()

    def begin_attempt(self, event_key: str, chat_id: int) -> bool:
        with self.connection() as db:
            changed = db.execute("""
                UPDATE telegram_deliveries SET attempts = attempts + 1
                WHERE event_key = ? AND chat_id = ? AND status IN ('pending', 'failed')
                AND EXISTS (
                    SELECT 1 FROM telegram_recipients WHERE chat_id = ? AND active = 1
                )
                AND (SELECT sending_enabled FROM telegram_settings WHERE slot = 1) = 1
            """, (event_key, chat_id, chat_id)).rowcount
        return changed == 1

    def finish_attempt(self, event_key: str, chat_id: int, error: str | None, *, cancelled=False):
        status = "cancelled" if cancelled else "failed" if error else "sent"
        with self.connection() as db:
            db.execute("""
                UPDATE telegram_deliveries SET status = ?, last_error = ?
                WHERE event_key = ? AND chat_id = ? AND status IN ('pending', 'failed')
            """, (status, error, event_key, chat_id))
