"""Persistent recipients and a delivery record for each event and recipient."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from experiments.traffic_canvas.core import MAX_MAP_PREVIEW_BYTES
from traffic_parser.history import utc_now


@dataclass(frozen=True)
class Recipient:
    chat_id: int
    status: str
    display_name: str | None
    requested_at: str | None
    request_notified_at: str | None


RECIPIENT_FIELDS = """
    chat_id, CASE WHEN active = 1 THEN 'active' ELSE COALESCE(request_status, 'disabled') END AS status,
    display_name, requested_at, request_notified_at
"""


def is_live_alert(event_key: str, event: dict) -> bool:
    if not isinstance(event, dict):
        return False
    identifier = event.get("trfev")
    return (isinstance(identifier, str) and bool(identifier.strip()) and event_key == f"live:{identifier}"
            and event.get("source") == "yandex_live" and event.get("origin") == "live"
            and event.get("confirmed") is True)


def is_publication_alert(event_key: str, event: dict) -> bool:
    if (not isinstance(event_key, str) or not isinstance(event, dict) or event.get("origin") != "supplemental"
            or event.get("source") not in ("regional_news", "telegram_channel")
            or event.get("publication_key") != event_key or not event_key.startswith("publication:")
            or event.get("reported_city") != "Краснодар" or not event.get("source_name")):
        return False
    url = event.get("event_url")
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and bool(parts.hostname) and parts.username is None
                and (event["source"] != "telegram_channel" or parts.netloc == "t.me"))
    except ValueError:
        return False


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
            db.execute("BEGIN IMMEDIATE")
            for table, fields in (
                ("telegram_recipients", (
                    ("display_name", "TEXT"), ("requested_at", "TEXT"), ("request_notified_at", "TEXT"),
                    ("request_status", "TEXT CHECK (request_status IN ('pending', 'declined'))"),
                )),
                ("telegram_deliveries", (("sent_at", "TEXT"),)),
                ("telegram_settings", (("live_restriction", "TEXT"),)),
            ):
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, definition in fields:
                    if name not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            db.execute("""
                UPDATE telegram_deliveries SET status = 'cancelled', last_error = 'non_live_event'
                WHERE event_key NOT GLOB 'live:*' AND event_key NOT GLOB 'publication:*'
                AND status IN ('pending', 'failed')
            """)
            db.execute("""
                UPDATE telegram_deliveries SET status = 'pending', last_error = NULL
                WHERE status = 'cancelled' AND last_error IN ('live_coordinates_missing', 'live_bounds_missing')
                AND event_key GLOB 'live:*'
                AND chat_id IN (SELECT chat_id FROM telegram_recipients WHERE active = 1)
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
                ON CONFLICT (chat_id) DO UPDATE SET active = 1, request_status = NULL
            """, (chat_id,))

    def register_start(self, chat_id: int, display_name: str | None) -> Recipient:
        with self.connection() as db:
            db.execute("""
                INSERT INTO telegram_recipients (chat_id, active, display_name, requested_at, request_status)
                VALUES (?, 0, ?, ?, 'pending')
                ON CONFLICT (chat_id) DO UPDATE SET display_name = COALESCE(excluded.display_name, display_name)
            """, (chat_id, display_name, utc_now()))
            row = db.execute(f"SELECT {RECIPIENT_FIELDS} FROM telegram_recipients WHERE chat_id = ?",
                             (chat_id,)).fetchone()
        return Recipient(*row)

    def mark_request_notified(self, chat_id: int):
        with self.connection() as db:
            db.execute("""
                UPDATE telegram_recipients SET request_notified_at = ?
                WHERE chat_id = ? AND request_status = 'pending'
            """, (utc_now(), chat_id))

    def decide_request(self, chat_id: int, *, approve: bool) -> bool:
        with self.connection() as db:
            return db.execute("""
                UPDATE telegram_recipients SET active = ?, request_status = ?
                WHERE chat_id = ? AND active = 0 AND request_status = 'pending'
            """, (int(approve), None if approve else "declined", chat_id)).rowcount == 1

    def enable(self, chat_id: int) -> bool:
        with self.connection() as db:
            return db.execute("""
                UPDATE telegram_recipients SET active = 1
                WHERE chat_id = ? AND active = 0 AND request_status IS NULL
            """, (chat_id,)).rowcount == 1

    def recipient(self, chat_id: int) -> Recipient | None:
        with self.connection() as db:
            row = db.execute(f"SELECT {RECIPIENT_FIELDS} FROM telegram_recipients WHERE chat_id = ?",
                             (chat_id,)).fetchone()
        return Recipient(*row) if row else None

    def recipients(self, status: str, offset: int, limit: int) -> list[Recipient]:
        with self.connection() as db:
            rows = db.execute(f"""
                SELECT {RECIPIENT_FIELDS} FROM telegram_recipients WHERE status = ?
                ORDER BY requested_at DESC, chat_id DESC LIMIT ? OFFSET ?
            """, (status, limit, offset)).fetchall()
        return [Recipient(*row) for row in rows]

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

    def sent_dates(self, day_start: str, day_end: str) -> tuple[int, int]:
        with self.connection() as db:
            return db.execute("""
                SELECT count(CASE WHEN sent_at >= ? AND sent_at < ? THEN 1 END),
                       count(CASE WHEN sent_at IS NULL THEN 1 END)
                FROM telegram_deliveries WHERE status = 'sent'
            """, (day_start, day_end)).fetchone()

    def sending_enabled(self) -> bool:
        with self.connection() as db:
            return bool(db.execute("SELECT sending_enabled FROM telegram_settings WHERE slot = 1").fetchone()[0])

    def set_sending(self, enabled: bool):
        with self.connection() as db:
            db.execute("UPDATE telegram_settings SET sending_enabled = ? WHERE slot = 1", (enabled,))

    def live_restriction(self) -> dict | None:
        with self.connection() as db:
            value, = db.execute("SELECT live_restriction FROM telegram_settings WHERE slot = 1").fetchone()
        return json.loads(value) if value is not None else None

    def set_live_restriction(self, reason: str | None):
        value = json.dumps({"reason": reason, "observed_at": utc_now()}, ensure_ascii=False) if reason else None
        with self.connection() as db:
            db.execute("UPDATE telegram_settings SET live_restriction = ? WHERE slot = 1", (value,))

    def save_replay_summary(self, summary: dict):
        with self.connection() as db:
            db.execute("UPDATE telegram_settings SET last_replay = ? WHERE slot = 1", (json.dumps(summary),))

    def last_replay(self) -> dict | None:
        with self.connection() as db:
            summary, = db.execute("SELECT last_replay FROM telegram_settings WHERE slot = 1").fetchone()
        return json.loads(summary) if summary is not None else None

    @property
    def live_parser_path(self) -> Path:
        return self.path.with_name(f"{self.path.stem}-live-parser.db")

    @contextmanager
    def _live_history(self):
        path = self.live_parser_path
        if not path.is_file():
            yield None
            return
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            metadata = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'parser_source'")
            is_live = metadata.fetchone() and db.execute("SELECT name FROM parser_source").fetchone() == ("yandex_live",)
            yield db if is_live else None

    def map_preview(self, identifier: str) -> bytes | None:
        try:
            with self._live_history() as db:
                if db is None:
                    return None
                row = db.execute("""
                    SELECT image FROM parser_map_previews
                    WHERE trfev = ? AND typeof(image) = 'blob' AND length(image) BETWEEN 4 AND ?
                """, (identifier, MAX_MAP_PREVIEW_BYTES)).fetchone()
        except (OSError, sqlite3.Error):
            return None
        if row is not None:
            image = row[0]
            if image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9"):
                return image
        return None

    def last_live_success(self) -> str | None:
        with self._live_history() as db:
            if db is not None:
                return db.execute("SELECT max(last_success_at) FROM parser_areas").fetchone()[0]
        return None

    def incidents(self, offset: int, limit: int, day: tuple[str, str] | None = None):
        with self._live_history() as db:
            if db is None:
                return None
            start, end = day or (None, None)
            rows = db.execute("""
                SELECT payload, COALESCE(first_seen_at, registered_at) AS first_seen, last_seen_at, status
                FROM parser_events
                WHERE ? IS NULL OR (julianday(first_seen) >= julianday(?) AND julianday(first_seen) < julianday(?))
                ORDER BY julianday(first_seen) DESC, rowid DESC LIMIT ? OFFSET ?
            """, (start, start, end, limit, offset)).fetchall()
        return [dict(json.loads(payload), first_seen_at=first, last_seen_at=last, status=status)
                for payload, first, last, status in rows]

    def enqueue(self, event_key: str, event: dict, *, recipient_id: int | None = None) -> bool:
        if not is_live_alert(event_key, event) and not (
                recipient_id is not None and is_publication_alert(event_key, event)):
            return False
        payload = json.dumps(event, ensure_ascii=False)
        with self.connection() as db:
            inserted = db.execute("""
                INSERT INTO telegram_events (event_key, payload) VALUES (?, ?)
                ON CONFLICT (event_key) DO NOTHING
            """, (event_key, payload)).rowcount
            if inserted:
                db.execute("""
                    INSERT INTO telegram_deliveries (event_key, chat_id, status)
                    SELECT ?, chat_id, 'pending' FROM telegram_recipients
                    WHERE active = 1 AND (? IS NULL OR chat_id = ?)
                """, (event_key, recipient_id, recipient_id))
        return bool(inserted)

    def outstanding(self, include_failed: bool):
        with self.connection() as db:
            rows = db.execute("""
                SELECT d.event_key, d.chat_id, e.payload
                FROM telegram_deliveries AS d JOIN telegram_events AS e USING (event_key)
                WHERE d.status = 'pending' OR (? AND d.status = 'failed' AND d.last_error IS NOT 'delivery_unconfirmed')
                ORDER BY e.rowid, d.chat_id
            """, (include_failed,)).fetchall()
        if not rows:
            return rows
        with self._live_history() as history:
            if history is None:
                return rows
            latest = {}
            queued = {key: payload for key, _, payload in rows}
            for key, payload in queued.items():
                if not is_live_alert(key, json.loads(payload)):
                    continue
                row = history.execute("SELECT payload FROM parser_events WHERE trfev = ?", (key[5:],)).fetchone()
                if row is not None:
                    latest[key] = row[0]
        return [(key, chat_id, latest.get(key, payload)) for key, chat_id, payload in rows]

    def has_unattempted_delivery(self, event_key: str, recipient_id: int | None) -> bool:
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_deliveries AS d JOIN telegram_recipients AS r USING (chat_id)
                WHERE d.event_key = ? AND d.status = 'pending' AND d.attempts = 0
                AND r.active = 1 AND (? IS NULL OR d.chat_id = ?) LIMIT 1
            """, (event_key, recipient_id, recipient_id)).fetchone() is not None

    def begin_attempt(self, event_key: str, chat_id: int, *, single_attempt=False) -> bool:
        with self.connection() as db:
            # If the process stops after Telegram accepts the photo, its outcome stays uncertain.
            # Reserve the sole attempt before moving any bytes over the network.
            changed = db.execute("""
                UPDATE telegram_deliveries SET attempts = attempts + 1,
                    status = CASE WHEN :single_attempt THEN 'failed' ELSE status END,
                    last_error = CASE WHEN :single_attempt THEN 'delivery_unconfirmed' ELSE last_error END
                WHERE event_key = :event_key AND chat_id = :chat_id AND status IN ('pending', 'failed')
                AND last_error IS NOT 'delivery_unconfirmed' AND (NOT :single_attempt OR attempts = 0)
                AND EXISTS (
                    SELECT 1 FROM telegram_recipients WHERE chat_id = :chat_id AND active = 1
                )
                AND (SELECT sending_enabled FROM telegram_settings WHERE slot = 1) = 1
            """, {"event_key": event_key, "chat_id": chat_id, "single_attempt": single_attempt}).rowcount
        return changed == 1

    def finish_attempt(self, event_key: str, chat_id: int, error: str | None, *, cancelled=False):
        status = "cancelled" if cancelled else "failed" if error else "sent"
        with self.connection() as db:
            db.execute("""
                UPDATE telegram_deliveries SET status = ?, last_error = ?, sent_at = ?
                WHERE event_key = ? AND chat_id = ? AND status IN ('pending', 'failed')
            """, (status, error, utc_now() if status == "sent" else None, event_key, chat_id))
