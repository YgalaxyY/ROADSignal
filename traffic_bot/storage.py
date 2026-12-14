"""Persistent recipients and a delivery record for each event and recipient."""

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from experiments.traffic_canvas.core import MAX_MAP_PREVIEW_BYTES
from traffic_parser.history import utc_now
from traffic_parser.osm_roads import OsmRoads

from .map_recovery import STABLE_SECONDS, auto_recovery_at, retry_delay
from .ui import local_place_hint, message_place_key, parse_time, retained_message_location


MAX_PUBLICATION_SEND_ATTEMPTS = 8
PRE_SEND_PAUSE_SECONDS = 5
LIVE_CONNECT_RETRY_SECONDS = 1
# Only for failures known to precede transmission. Five failed handshakes
# used to incur another 31 s of sleeping before the sixth attempt.
LIVE_CONNECT_RETRY_DELAYS = (1, 1, 1, 2, 2, 4, 8, 16, 32, 60, 120)
MAX_EDIT_RETRY_SECONDS = 30


@dataclass(frozen=True)
class Recipient:
    chat_id: int
    status: str
    display_name: str | None
    requested_at: str | None
    request_notified_at: str | None
    revision: str


@dataclass(frozen=True)
class MessageEdit:
    event_key: str
    chat_id: int
    message_id: int
    message_kind: str
    previous_status: str
    event_status: str
    event: dict
    details_pending: bool = False
    previous_place_key: str | None = None
    place_key: str | None = None


RECIPIENT_FIELDS = """
    chat_id, CASE WHEN active = 1 THEN 'active' ELSE COALESCE(request_status, 'disabled') END AS status,
    display_name, requested_at, request_notified_at, revision
"""


def _observation_cutoff(value: str) -> str | None:
    # Match the UTC ISO format of utc_now(). SQLite julianday rounds timestamps to milliseconds.
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def is_live_alert(event_key: str, event: dict) -> bool:
    if not isinstance(event, dict):
        return False
    identifier = event.get("trfev")
    return (isinstance(identifier, str) and bool(identifier.strip()) and event_key == f"live:{identifier}"
            and event.get("source") == "yandex_live" and event.get("origin") == "live"
            and event.get("confirmed") is True)


def _fresh_owner_alert(event: dict | None) -> bool:
    if not event or event.get("event_status") != "ACTIVE" or event.get("removed_at"):
        return False
    generation = parse_time(event.get("road_event_generation"), require_offset=True)
    return (generation is not None and event.get("data_freshness") == "confirmed"
            and event.get("observation_valid") is True
            and timedelta() <= datetime.now(timezone.utc) - generation <= timedelta(minutes=10))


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
    def __init__(self, path: Path, *, roads: OsmRoads | None = None, route_refs: OsmRoads | None = None):
        self.path = path
        self.roads = roads
        self.route_refs = route_refs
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
                CREATE TABLE IF NOT EXISTS telegram_monitor_notice (
                    admin_id INTEGER PRIMARY KEY,
                    message_id INTEGER NOT NULL,
                    revision TEXT NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            for table, fields in (
                ("telegram_recipients", (
                    ("display_name", "TEXT"), ("requested_at", "TEXT"), ("request_notified_at", "TEXT"),
                    ("request_status", "TEXT CHECK (request_status IN ('pending', 'declined'))"),
                    ("catchup_requested_at", "TEXT"), ("subscription_message_id", "INTEGER"),
                    ("revision", "TEXT"),
                )),
                ("telegram_deliveries", (
                    ("sent_at", "TEXT"),
                    ("telegram_message_at", "TEXT"),
                    ("observed_only", "INTEGER NOT NULL DEFAULT 0 CHECK (observed_only IN (0, 1))"),
                    ("initial_text", "INTEGER NOT NULL DEFAULT 0 CHECK (initial_text IN (0, 1))"),
                    ("queued_at", "TEXT"),
                    ("first_attempt_at", "TEXT"),
                    ("last_attempt_at", "TEXT"),
                    ("message_id", "INTEGER"),
                    ("message_kind", "TEXT CHECK (message_kind IN ('photo', 'text'))"),
                    ("message_event_status", "TEXT CHECK (message_event_status IN ('ACTIVE', 'REMOVED'))"),
                    ("message_edit_abandoned", "INTEGER NOT NULL DEFAULT 0 CHECK (message_edit_abandoned IN (0, 1))"),
                    ("message_edit_failures", "INTEGER NOT NULL DEFAULT 0"),
                    ("message_details_pending", "INTEGER NOT NULL DEFAULT 0 CHECK (message_details_pending IN (0, 1))"),
                    ("message_details_at", "TEXT"),
                    ("message_place_key", "TEXT"),
                    ("retry_not_before", "REAL"),
                )),
                ("telegram_settings", (("live_restriction", "TEXT"), ("flood_not_before", "REAL"),
                                       ("last_map_probe", "REAL"), ("map_probe_attempts", "INTEGER DEFAULT 0"))),
            ):
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if table == "telegram_recipients":
                    self._legacy_invites = "awaiting_start" in columns
                for name, definition in fields:
                    if name not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                        if name == "catchup_requested_at":
                            # Existing subscribers with an approved /start get one current overview.
                            db.execute("""
                                UPDATE telegram_recipients SET catchup_requested_at = ?
                                WHERE active = 1 AND requested_at IS NOT NULL
                            """, (utc_now(),))
            # A button belongs to one subscription state, even across a restart or re-registration.
            db.execute("UPDATE telegram_recipients SET revision = lower(hex(randomblob(6))) WHERE revision IS NULL")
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
            db.execute("""
                UPDATE telegram_deliveries SET status = 'pending'
                WHERE event_key GLOB 'live:*' AND status = 'failed' AND retry_not_before IS NOT NULL
                    AND last_error IN ('RetryAfter', 'ConnectError', 'ConnectTimeout', 'PoolTimeout')
                    AND chat_id IN (SELECT chat_id FROM telegram_recipients WHERE active = 1)
            """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def add(self, chat_id: int, *, only_new=False) -> bool:
        with self.connection() as db:
            changed = db.execute("""
                INSERT INTO telegram_recipients (chat_id, active, catchup_requested_at, revision)
                VALUES (?, 1, ?, lower(hex(randomblob(6))))
                ON CONFLICT (chat_id) DO UPDATE SET active = 1, request_status = NULL,
                    revision = CASE WHEN active = 0 THEN excluded.revision ELSE revision END,
                    catchup_requested_at = CASE WHEN active = 0 THEN excluded.catchup_requested_at
                                                ELSE catchup_requested_at END
                WHERE NOT ?
            """, (chat_id, utc_now(), only_new)).rowcount
            if changed and self._legacy_invites:
                db.execute("UPDATE telegram_recipients SET awaiting_start = 0 WHERE chat_id = ?", (chat_id,))
        return changed == 1

    def register_start(self, chat_id: int, display_name: str | None) -> Recipient:
        with self.connection() as db:
            requested_at = utc_now()
            db.execute("""
                INSERT INTO telegram_recipients (chat_id, active, display_name, requested_at, request_status, revision)
                VALUES (?, 0, ?, ?, 'pending', lower(hex(randomblob(6))))
                ON CONFLICT (chat_id) DO UPDATE SET display_name = COALESCE(excluded.display_name, display_name)
            """, (chat_id, display_name, requested_at))
            if self._legacy_invites:
                db.execute("""
                    UPDATE telegram_recipients SET awaiting_start = 0, request_status = 'pending',
                        requested_at = COALESCE(requested_at, ?), revision = lower(hex(randomblob(6)))
                    WHERE chat_id = ? AND active = 0 AND awaiting_start = 1
                """, (requested_at, chat_id))
            row = db.execute(f"SELECT {RECIPIENT_FIELDS} FROM telegram_recipients WHERE chat_id = ?",
                             (chat_id,)).fetchone()
        return Recipient(*row)

    def mark_request_notified(self, chat_id: int):
        with self.connection() as db:
            db.execute("""
                UPDATE telegram_recipients SET request_notified_at = ?
                WHERE chat_id = ? AND request_status = 'pending'
            """, (utc_now(), chat_id))

    def decide_request(self, chat_id: int, *, approve: bool, revision: str | None = None) -> bool:
        with self.connection() as db:
            return db.execute("""
                UPDATE telegram_recipients SET active = ?, request_status = ?, catchup_requested_at = ?,
                    revision = lower(hex(randomblob(6)))
                WHERE chat_id = ? AND active = 0 AND request_status = 'pending' AND (? IS NULL OR revision = ?)
            """, (int(approve), None if approve else "declined", utc_now() if approve else None,
                  chat_id, revision, revision)).rowcount == 1

    def enable(self, chat_id: int, *, revision: str | None = None) -> bool:
        with self.connection() as db:
            return db.execute("""
                UPDATE telegram_recipients SET active = 1, catchup_requested_at = ?, request_status = NULL,
                    revision = lower(hex(randomblob(6)))
                WHERE chat_id = ? AND active = 0 AND request_status IS NOT 'pending' AND (? IS NULL OR revision = ?)
            """, (utc_now(), chat_id, revision, revision)).rowcount == 1

    def subscription_message_id(self, chat_id: int) -> int | None:
        with self.connection() as db:
            row = db.execute("SELECT subscription_message_id FROM telegram_recipients WHERE chat_id = ?",
                             (chat_id,)).fetchone()
        return row[0] if row is not None else None

    def set_subscription_message_id(self, chat_id: int, message_id: int) -> bool:
        if type(message_id) is not int or message_id <= 0:
            return False
        with self.connection() as db:
            return db.execute("""
                UPDATE telegram_recipients SET subscription_message_id = ? WHERE chat_id = ?
            """, (message_id, chat_id)).rowcount == 1

    def recipient(self, chat_id: int) -> Recipient | None:
        with self.connection() as db:
            row = db.execute(f"SELECT {RECIPIENT_FIELDS} FROM telegram_recipients WHERE chat_id = ?",
                             (chat_id,)).fetchone()
        return Recipient(*row) if row else None

    def recipient_counts(self, owner_id: int) -> dict[str, int]:
        with self.connection() as db:
            return dict(db.execute(f"""
                SELECT status, count(*) FROM (SELECT {RECIPIENT_FIELDS} FROM telegram_recipients
                                              WHERE chat_id <> ?) GROUP BY status
            """, (owner_id,)))

    def recipients(self, status: str, offset: int, limit: int, *, exclude_id: int | None = None) -> list[Recipient]:
        with self.connection() as db:
            rows = db.execute(f"""
                SELECT {RECIPIENT_FIELDS} FROM telegram_recipients WHERE status = ? AND chat_id IS NOT ?
                ORDER BY requested_at DESC, chat_id DESC LIMIT ? OFFSET ?
            """, (status, exclude_id, limit, offset)).fetchall()
        return [Recipient(*row) for row in rows]

    def disable(self, chat_id: int, *, revision: str | None = None) -> bool:
        with self.connection() as db:
            changed = db.execute("""
                UPDATE telegram_recipients SET active = 0, catchup_requested_at = NULL,
                    revision = lower(hex(randomblob(6)))
                WHERE chat_id = ? AND active = 1 AND (? IS NULL OR revision = ?)
            """, (chat_id, revision, revision)).rowcount
            if not changed:
                return False
            db.execute("""
                UPDATE telegram_deliveries SET status = 'cancelled'
                WHERE chat_id = ? AND status IN ('pending', 'failed')
            """, (chat_id,))
        return True

    def delete_recipient(self, chat_id: int, *, owner_id: int, revision: str) -> bool:
        if chat_id == owner_id:
            return False
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM telegram_recipients WHERE chat_id = ? AND revision = ?",
                              (chat_id, revision)).fetchone():
                return False
            db.execute("DELETE FROM telegram_deliveries WHERE chat_id = ?", (chat_id,))
            db.execute("DELETE FROM telegram_recipients WHERE chat_id = ?", (chat_id,))
        return True

    def is_active(self, chat_id: int) -> bool:
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_recipients WHERE chat_id = ? AND active = 1
            """, (chat_id,)).fetchone() is not None

    def active_count(self) -> int:
        with self.connection() as db:
            return db.execute("SELECT count(*) FROM telegram_recipients WHERE active = 1").fetchone()[0]

    def counts(self, *, separate_unconfirmed=False) -> dict[str, int]:
        with self.connection() as db:
            return dict(db.execute("""
                SELECT CASE WHEN ? AND status = 'failed' AND last_error = 'delivery_unconfirmed'
                            THEN 'unconfirmed' ELSE status END AS outcome, count(*)
                FROM telegram_deliveries GROUP BY outcome
            """, (separate_unconfirmed,)))

    def unconfirmed_deliveries(self, limit=3):
        with self.connection() as db:
            return db.execute("""
                SELECT d.event_key, d.chat_id,
                       CASE WHEN json_valid(e.payload) THEN json_extract(e.payload, '$.card.shown_time') END
                FROM telegram_deliveries d JOIN telegram_events e USING (event_key)
                WHERE d.status = 'failed' AND d.last_error = 'delivery_unconfirmed'
                ORDER BY d.rowid DESC LIMIT ?
            """, (limit,)).fetchall()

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

    def delivery_ready(self) -> bool:
        with self.connection() as db:
            return bool(db.execute("""
                SELECT sending_enabled AND coalesce(flood_not_before, 0) <= ? FROM telegram_settings WHERE slot = 1
            """, (time.time(),)).fetchone()[0])

    def next_live_retry_at(self, after: float, recipient_id: int | None) -> float | None:
        """Find a persisted wake-up the queue has not already handled."""
        with self.connection() as db:
            row = db.execute("""
                SELECT s.flood_not_before, (
                    SELECT min(d.retry_not_before) FROM telegram_deliveries d
                    JOIN telegram_recipients r USING (chat_id)
                    WHERE (d.status = 'pending' OR (d.status = 'sent' AND d.message_edit_failures > 0
                        AND d.message_id > 0 AND d.message_edit_abandoned = 0))
                        AND d.event_key GLOB 'live:*' AND d.retry_not_before > ?
                        AND r.active = 1 AND (? IS NULL OR d.chat_id = ?)
                ) FROM telegram_settings s WHERE s.slot = 1 AND s.sending_enabled = 1 AND s.live_restriction IS NULL
            """, (after, recipient_id, recipient_id)).fetchone()
        if row is None:
            return None
        shared_pause, delivery_due = row
        return shared_pause if shared_pause is not None and shared_pause > after else delivery_due

    def set_sending(self, enabled: bool):
        with self.connection() as db:
            db.execute("UPDATE telegram_settings SET sending_enabled = ? WHERE slot = 1", (enabled,))

    def monitor_notice(self, admin_id):
        with self.connection() as db:
            return db.execute("SELECT message_id, revision FROM telegram_monitor_notice WHERE admin_id = ?",
                              (admin_id,)).fetchone()

    def save_monitor_notice(self, admin_id, message_id, revision):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO telegram_monitor_notice VALUES (?, ?, ?)",
                       (admin_id, message_id, revision))

    def clear_monitor_notice(self, admin_id, message_id):
        with self.connection() as db:
            db.execute("DELETE FROM telegram_monitor_notice WHERE admin_id = ? AND message_id = ?",
                       (admin_id, message_id))

    def live_restriction(self) -> dict | None:
        with self.connection() as db:
            value, = db.execute("SELECT live_restriction FROM telegram_settings WHERE slot = 1").fetchone()
        return json.loads(value) if value is not None else None

    def set_live_restriction(self, reason: str | None, *, retry_after: str | None = None, context=None):
        record = {"reason": reason, "observed_at": utc_now()}
        if context:
            record.update({key: context[key] for key in ("view", "trigger") if key in context})
        if retry_after:
            # YandexMapAdapter normalizes Retry-After to seconds or an ISO HTTP date.
            if retry_after.isdecimal():
                record["retry_not_before"] = time.time() + int(retry_after)
            else:
                date = datetime.fromisoformat(retry_after)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                record["retry_not_before"] = date.timestamp()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if auto_recovery_at(record) is not None:
                # If only the city frame recovered and a sector immediately
                # hits the limit again, do not go back to the shortest delay.
                last, attempts, prior = db.execute("""
                    SELECT last_map_probe, map_probe_attempts, live_restriction FROM telegram_settings WHERE slot=1
                """).fetchone()
                now = time.time()
                if last is not None and now - last < STABLE_SECONDS:
                    record["recovery_attempt"] = attempts
                    record["auto_retry_at"] = now + retry_delay(reason, attempts)
                if prior:
                    deadline = json.loads(prior).get("retry_not_before", 0)
                    if deadline > record.get("retry_not_before", 0):
                        record["retry_not_before"] = deadline
            value = json.dumps(record, ensure_ascii=False) if reason else None
            db.execute("UPDATE telegram_settings SET live_restriction = ? WHERE slot = 1", (value,))

    def reserve_map_probe(self, expected: dict) -> dict | None:
        """Claim just this outage. Persist backoff before any browser work."""
        due = auto_recovery_at(expected)
        if due is None or time.time() < due:
            return None
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            raw, = db.execute("SELECT live_restriction FROM telegram_settings WHERE slot=1").fetchone()
            now = time.time()
            if not raw or json.loads(raw) != expected or now < due:
                return None
            attempt = expected.get("recovery_attempt", 0) + 1
            claimed = dict(expected, recovery_attempt=attempt,
                           auto_retry_at=now + retry_delay(expected["reason"], attempt))
            db.execute("""
                UPDATE telegram_settings SET live_restriction=?, last_map_probe=?, map_probe_attempts=?
                WHERE slot=1
            """, (json.dumps(claimed, ensure_ascii=False), now, attempt))
            return claimed

    def clear_live_restriction(self, restriction: dict) -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            raw, = db.execute("SELECT live_restriction FROM telegram_settings WHERE slot=1").fetchone()
            if not raw or json.loads(raw) != restriction:
                return False
            db.execute("UPDATE telegram_settings SET live_restriction=NULL WHERE slot=1")
            return True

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

    def _with_place_hint(self, event):
        event.pop("place_hint", None)
        if self.roads is not None and (place := local_place_hint(event, self.roads, self.route_refs)):
            event["place_hint"] = place
        return event

    def _live_events(self, event_keys):
        identifiers = list(dict.fromkeys(key[5:] for key in event_keys if key.startswith("live:")))
        if not identifiers:
            return {}
        events = {}
        with self._live_history() as db:
            if db is None:
                return events
            columns = {row[1] for row in db.execute("PRAGMA table_info(parser_events)")}
            removed_column = "removed_at" if "removed_at" in columns else "NULL"
            for start in range(0, len(identifiers), 500):
                chunk = identifiers[start:start + 500]
                variables = ",".join("?" for _ in chunk)
                rows = db.execute(f"""
                    SELECT trfev, payload, status, {removed_column} FROM parser_events
                    WHERE trfev IN ({variables})
                """, chunk)
                for identifier, payload, status, removed_at in rows:
                    event_key = f"live:{identifier}"
                    event = json.loads(payload)
                    if is_live_alert(event_key, event):
                        events[event_key] = self._with_place_hint(dict(event, event_status=status, removed_at=removed_at))
        return events

    def map_preview(self, identifier: str, *, kind: str = "detail") -> bytes | None:
        try:
            with self._live_history() as db:
                if db is None:
                    return None
                columns = {column[1] for column in db.execute("PRAGMA table_info(parser_map_previews)")}
                preview_kind = "kind" if "kind" in columns else "'detail'"
                row = db.execute(f"""
                    SELECT image FROM parser_map_previews
                    WHERE trfev = ? AND typeof(image) = 'blob' AND length(image) BETWEEN 4 AND ?
                        AND {preview_kind} = ?
                """, (identifier, MAX_MAP_PREVIEW_BYTES, kind)).fetchone()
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
        return [self._with_place_hint(dict(json.loads(payload), first_seen_at=first, last_seen_at=last, status=status))
                for payload, first, last, status in rows]

    def enqueue(self, event_key: str, event: dict, *, recipient_id: int | None = None, initial_text=False) -> bool:
        """Store a new alert or promote a previously queued first delivery."""
        live = is_live_alert(event_key, event)
        if not live and not (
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
                    INSERT INTO telegram_deliveries (event_key, chat_id, status, initial_text, queued_at)
                    SELECT ?, chat_id, 'pending', ?, ? FROM telegram_recipients
                    WHERE active = 1 AND (? IS NULL OR chat_id = ?)
                """, (event_key, int(initial_text and live), utc_now(), recipient_id, recipient_id))
            elif initial_text and live:
                # Catch-up remains gated by the current scan, including after a restart.
                return bool(db.execute("""
                    UPDATE telegram_deliveries SET initial_text = 1
                    WHERE event_key = ? AND status = 'pending'
                        AND (attempts = 0 OR retry_not_before IS NOT NULL) AND observed_only = 0 AND initial_text = 0
                        AND (? IS NULL OR chat_id = ?)
                """, (event_key, recipient_id, recipient_id)).rowcount)
        return bool(inserted)

    def has_pending_observed_catchup(self, *, exclude_recipient_id: int | None = None) -> bool:
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_recipients
                WHERE active = 1 AND catchup_requested_at IS NOT NULL
                    AND (? IS NULL OR chat_id <> ?)
                LIMIT 1
            """, (exclude_recipient_id, exclude_recipient_id)).fetchone() is not None

    def enqueue_observed(self, identifiers, *, observed_at: str, exclude_recipient_id: int | None = None) -> int:
        """Add current cards to chats awaiting catch-up, without replacing existing delivery records."""
        identifiers = tuple(identifiers)
        if not identifiers or not self.has_pending_observed_catchup(exclude_recipient_id=exclude_recipient_id):
            return 0
        cutoff = _observation_cutoff(observed_at)
        events = self._live_events(f"live:{identifier}" for identifier in identifiers)
        inserted = 0
        with self.connection() as db:
            for event_key, event in events.items():
                if event.get("observed_at") != observed_at or event["event_status"] != "ACTIVE":
                    continue
                db.execute("""
                    INSERT INTO telegram_events (event_key, payload) VALUES (?, ?)
                    ON CONFLICT (event_key) DO NOTHING
                """, (event_key, json.dumps(event, ensure_ascii=False)))
                inserted += db.execute("""
                    INSERT INTO telegram_deliveries (event_key, chat_id, status, observed_only)
                    SELECT ?, chat_id, 'pending', 1 FROM telegram_recipients
                    WHERE active = 1 AND catchup_requested_at <= ?
                        AND (? IS NULL OR chat_id <> ?)
                    ON CONFLICT (event_key, chat_id) DO UPDATE SET status = 'pending', observed_only = 1
                    WHERE telegram_deliveries.status = 'cancelled' AND (
                        (telegram_deliveries.attempts = 0 AND telegram_deliveries.last_error IS NULL)
                        OR (telegram_deliveries.retry_not_before IS NOT NULL AND telegram_deliveries.last_error IS NOT 'delivery_unconfirmed')
                    )
                """, (event_key, cutoff, exclude_recipient_id, exclude_recipient_id)).rowcount
        return inserted

    def finish_observed_catchup(self, observed_at: str, *, exclude_recipient_id: int | None = None):
        with self.connection() as db:
            db.execute("""
                UPDATE telegram_recipients SET catchup_requested_at = NULL
                WHERE active = 1 AND catchup_requested_at <= ?
                    AND (? IS NULL OR chat_id <> ?)
            """, (_observation_cutoff(observed_at), exclude_recipient_id, exclude_recipient_id))

    def requeue_owner_chat(self, owner_id: int) -> int:
        """A successful private /start resolves only a previous explicit chat-not-found error."""
        with self.connection() as db:
            keys = [row[0] for row in db.execute("""
                SELECT event_key FROM telegram_deliveries
                WHERE chat_id = ? AND event_key GLOB 'live:?*'
                    AND status = 'failed' AND last_error = 'ChatNotFound'
            """, (owner_id,))]
            events = self._live_events(keys)
            return db.executemany("""
                UPDATE telegram_deliveries SET status = 'pending', retry_not_before = ?, initial_text = 1
                WHERE event_key = ? AND chat_id = ? AND status = 'failed' AND last_error = 'ChatNotFound'
                    AND message_id IS NULL AND sent_at IS NULL AND telegram_message_at IS NULL
                    AND observed_only = 0 AND chat_id IN (SELECT chat_id FROM telegram_recipients WHERE active = 1)
            """, ((time.time(), key, owner_id) for key, event in events.items() if _fresh_owner_alert(event))).rowcount

    def outstanding(self, include_failed: bool, *, observed_ids=(), only_event_key: str | None = None,
                    initial_text_only=False, allow_observed_initial=False):
        observed_keys = {f"live:{identifier}" for identifier in observed_ids}
        with self.connection() as db:
            rows = db.execute("""
                SELECT d.event_key, d.chat_id, e.payload, d.observed_only, d.initial_text, d.retry_not_before, d.last_error,
                       d.queued_at, d.attempts
                FROM telegram_deliveries AS d JOIN telegram_events AS e USING (event_key)
                WHERE (d.status = 'pending' OR (? AND d.status = 'failed' AND d.last_error IS NOT 'delivery_unconfirmed'))
                    AND coalesce(d.retry_not_before, 0) <= ?
                    AND (d.observed_only = 0 OR ?)
                    AND (? IS NULL OR d.event_key = ?)
                    AND (NOT ? OR d.attempts = 0 OR d.retry_not_before IS NOT NULL)
                ORDER BY CASE WHEN ? THEN d.initial_text ELSE 0 END DESC, e.rowid, d.chat_id
            """, (include_failed, time.time(), bool(observed_keys), only_event_key, only_event_key,
                  initial_text_only, initial_text_only)).fetchall()
        rows = [row for row in rows if not row[3] or row[0] in observed_keys]
        if initial_text_only:
            rows = [row for row in rows
                    if (row[4] and not row[3]) or (allow_observed_initial and row[0] in observed_keys)]
        queued = {key: json.loads(payload) for key, _, payload, *_ in rows}
        latest = self._live_events(key for key, event in queued.items() if is_live_alert(key, event))
        result = []
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
        for key, chat_id, payload, observed_only, initial_text, retry_at, last_error, queued_at, attempts in rows:
            event = latest.get(key)
            # A change in the geographic filter must not release yesterday's
            # unverified queue. A new matching observation can still revive it.
            if (not attempts and not observed_only and key.startswith("live:")
                    and (parse_time(queued_at, require_offset=True) or cutoff) <= cutoff
                    and not _fresh_owner_alert(event) and not (event and event.get("event_status") == "REMOVED")):
                continue
            if last_error == "ChatNotFound" and not _fresh_owner_alert(event):
                continue
            if (initial_text_only or (retry_at is not None and key.startswith("live:"))) and event is None:
                continue
            if observed_only:
                # Catch-up requires a current parser record even when a chat has an outbox row.
                if event is None:
                    continue
                event = dict(event, current_delivery=True)
            if event is not None:
                payload = json.dumps(event, ensure_ascii=False)
            elif key.startswith("live:") and self.roads is not None:
                payload = json.dumps(self._with_place_hint(queued[key]), ensure_ascii=False)
            retry_mode = None
            if retry_at is not None:
                retry_mode = "text" if initial_text and not observed_only else "normal"
            result.append((key, chat_id, payload, retry_mode))
        return result

    def current_live_event(self, event_key: str) -> dict | None:
        return self._live_events((event_key,)).get(event_key)

    def has_unattempted_delivery(self, event_key: str, recipient_id: int | None, *, ordinary_only=False) -> bool:
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_deliveries AS d JOIN telegram_recipients AS r USING (chat_id)
                WHERE d.event_key = ? AND d.status = 'pending' AND (d.attempts = 0 OR d.retry_not_before IS NOT NULL)
                AND (NOT ? OR (d.observed_only = 0 AND d.message_id IS NULL AND d.last_error IS NOT 'delivery_unconfirmed'))
                AND r.active = 1 AND (? IS NULL OR d.chat_id = ?) LIMIT 1
            """, (event_key, ordinary_only, recipient_id, recipient_id)).fetchone() is not None

    def has_waiting_details(self, event_key: str, recipient_id: int | None) -> bool:
        with self.connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_deliveries AS d JOIN telegram_recipients AS r USING (chat_id)
                WHERE d.event_key = ? AND d.status = 'sent' AND d.message_kind = 'text'
                    AND d.message_id > 0 AND d.message_details_pending = 1
                    AND d.message_edit_abandoned = 0 AND r.active = 1
                    AND (? IS NULL OR d.chat_id = ?)
                LIMIT 1
            """, (event_key, recipient_id, recipient_id)).fetchone() is not None

    def waiting_detail_identifiers(self, recipient_id: int | None) -> set[str]:
        """Only ordinary first texts that Telegram accepted and we can still edit."""
        with self.connection() as db:
            return {row[0][5:] for row in db.execute("""
                SELECT DISTINCT d.event_key
                FROM telegram_deliveries AS d JOIN telegram_recipients AS r USING (chat_id)
                WHERE d.event_key GLOB 'live:?*' AND d.status = 'sent' AND d.observed_only = 0
                    AND d.message_kind = 'text' AND d.message_id > 0 AND d.message_event_status = 'ACTIVE'
                    AND d.message_details_pending = 1 AND d.message_edit_abandoned = 0 AND r.active = 1
                    AND (? IS NULL OR d.chat_id = ?)
            """, (recipient_id, recipient_id))}

    def begin_attempt(self, event_key: str, chat_id: int, *, single_attempt=False, include_failed=False) -> bool:
        with self.connection() as db:
            # A crash while any send is in flight leaves its outcome unknown.
            changed = db.execute("""
                UPDATE telegram_deliveries SET attempts = attempts + 1, status = 'failed', last_error = 'delivery_unconfirmed',
                    first_attempt_at = CASE WHEN attempts = 0 THEN :stamp ELSE first_attempt_at END,
                    last_attempt_at = :stamp
                WHERE event_key = :event_key AND chat_id = :chat_id AND (status = 'pending' OR (:include_failed AND status = 'failed'))
                AND last_error IS NOT 'delivery_unconfirmed' AND (NOT :single_attempt OR attempts = 0 OR retry_not_before IS NOT NULL)
                AND coalesce(retry_not_before, 0) <= :now
                AND EXISTS (
                    SELECT 1 FROM telegram_recipients WHERE chat_id = :chat_id AND active = 1
                )
                AND EXISTS (
                    SELECT 1 FROM telegram_settings WHERE slot = 1 AND sending_enabled = 1 AND coalesce(flood_not_before, 0) <= :now
                    AND (:event_key NOT GLOB 'live:*' OR live_restriction IS NULL)
                )
            """, {"event_key": event_key, "chat_id": chat_id, "single_attempt": single_attempt,
                  "include_failed": include_failed, "now": time.time(), "stamp": utc_now()}).rowcount
        return changed == 1

    def defer_delivery(self, reason: str, *, retry_after: int | None = None,
                       event_key: str | None = None, chat_id: int | None = None, manual_only=False) -> tuple[str, int] | None:
        """Record an explicit Telegram cooldown and requeue only a provably undelivered send."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            # Only a failure before transmission can safely retry an initial alert.
            live_connect_failure = (event_key is not None and event_key.startswith("live:")
                                    and reason in ("ConnectError", "ConnectTimeout", "PoolTimeout"))
            base_delay = LIVE_CONNECT_RETRY_SECONDS if live_connect_failure else PRE_SEND_PAUSE_SECONDS
            if not manual_only and (not live_connect_failure or retry_after is not None):
                shared_pause = retry_after if retry_after is not None else base_delay
                db.execute("""
                    UPDATE telegram_settings SET flood_not_before = max(coalesce(flood_not_before, 0), ?) WHERE slot = 1
                """, (now + shared_pause,))
            if event_key is None:
                return None  # Explicit Telegram RetryAfter also applies to edits.
            row = db.execute("""
                SELECT attempts, status FROM telegram_deliveries WHERE event_key = ? AND chat_id = ?
                AND status IN ('failed', 'cancelled') AND last_error = 'delivery_unconfirmed'
            """, (event_key, chat_id)).fetchone()
            if row is None:
                return None
            attempts, previous_status = row
            if manual_only:
                status, delay = "failed", 0
            else:
                if retry_after is not None:
                    delay = retry_after
                elif live_connect_failure:
                    delay = LIVE_CONNECT_RETRY_DELAYS[min(attempts, len(LIVE_CONNECT_RETRY_DELAYS)) - 1]
                else:
                    delay = min(120, base_delay * 2 ** min(attempts - 1, 7))
                status = "pending" if event_key.startswith("live:") or attempts < MAX_PUBLICATION_SEND_ATTEMPTS else "failed"
            if previous_status == "cancelled":
                status = "cancelled"
                # If the user already subscribed again, require a new observation before any catch-up.
                db.execute("""
                    UPDATE telegram_recipients SET catchup_requested_at = ?
                    WHERE chat_id = ? AND active = 1
                """, (utc_now(), chat_id))
            db.execute("""
                UPDATE telegram_deliveries SET status = ?, last_error = ?, retry_not_before = ?
                WHERE event_key = ? AND chat_id = ?
            """, (status, reason, now + delay, event_key, chat_id))
            return status, delay

    def finish_attempt(self, event_key: str, chat_id: int, error: str | None, *, cancelled=False,
                       message_id: int | None = None, message_kind: str | None = None,
                       event_status: str | None = None, details_pending: bool = False,
                       telegram_message_at: str | None = None, place_key: str | None = None) -> str | None:
        """Record the result and return the receipt time for the first new LIVE alert across chats."""
        has_receipt = (type(message_id) is int and message_id > 0 and message_kind in ("photo", "text")
                       and event_status in ("ACTIVE", "REMOVED"))
        if not cancelled and error is None and event_key.startswith("live:") and not has_receipt:
            error = "delivery_unconfirmed"
        status = "cancelled" if cancelled else "failed" if error else "sent"
        if status != "sent" or not has_receipt:
            message_id = message_kind = event_status = place_key = None
        if event_status != "ACTIVE" or not event_key.startswith("live:"):
            telegram_message_at = None
        details_pending = (details_pending and message_kind == "text" and event_status == "ACTIVE"
                           and event_key.startswith("live:") and bool(event_key[5:].strip()))
        sent_at = utc_now() if status == "sent" else None
        with self.connection() as db:
            # Only pre-send validation can cancel without a reservation. A removed chat
            # can re-subscribe while Telegram is answering and get a new pending row.
            changed = db.execute("""
                UPDATE telegram_deliveries SET status = ?, last_error = ?, sent_at = ?,
                    message_id = ?, message_kind = ?, message_event_status = ?, message_place_key = ?,
                    telegram_message_at = CASE WHEN observed_only = 0 THEN ? ELSE NULL END,
                    message_details_pending = CASE WHEN attempts = 1 OR retry_not_before IS NOT NULL THEN ? ELSE 0 END,
                    retry_not_before = NULL
                WHERE event_key = ? AND chat_id = ?
                    AND ((? AND status IN ('pending', 'failed') AND last_error IS NOT 'delivery_unconfirmed')
                         OR (last_error = 'delivery_unconfirmed' AND
                             (status = 'failed' OR (status = 'cancelled' AND ? IS NOT NULL))))
            """, (status, error, sent_at, message_id, message_kind, event_status, place_key,
                  telegram_message_at, int(details_pending), event_key, chat_id, cancelled, message_id)).rowcount
            if changed and message_id is not None and event_status == "ACTIVE" and event_key.startswith("live:"):
                # The write transaction identifies the first regular alert, including across restarts.
                first = db.execute("""
                    SELECT chat_id FROM telegram_deliveries
                    WHERE event_key = ? AND status = 'sent' AND observed_only = 0
                    LIMIT 2
                """, (event_key,)).fetchall()
                if first == [(chat_id,)]:
                    return sent_at
        return None

    def _for_message_edit(self, event, previous_place):
        # Only for a message that already has this pin. Never change the
        # parser's location, another recipient's copy or first delivery.
        if location := retained_message_location(event, previous_place):
            return self._with_place_hint(dict(event, location=location))
        return event

    def pending_message_edits(self, *, recipient_id: int | None = None) -> list[MessageEdit]:
        with self.connection() as db:
            rows = db.execute("""
                SELECT d.event_key, d.chat_id, d.message_id, d.message_kind, d.message_event_status,
                    d.observed_only, d.message_details_pending, d.message_place_key
                FROM telegram_deliveries AS d JOIN telegram_recipients AS r USING (chat_id)
                WHERE d.status = 'sent' AND d.event_key GLOB 'live:*' AND d.message_id > 0
                    AND d.message_kind IS NOT NULL AND d.message_event_status IS NOT NULL
                    AND d.message_edit_abandoned = 0 AND r.active = 1
                    AND coalesce(d.retry_not_before, 0) <= ?
                    AND (? IS NULL OR d.chat_id = ?)
                ORDER BY d.sent_at, d.chat_id
            """, (time.time(), recipient_id, recipient_id)).fetchall()
        latest = self._live_events(row[0] for row in rows)
        edits = []
        for key, chat_id, message_id, message_kind, previous_status, observed_only, details_pending, previous_place in rows:
            event = latest.get(key)
            if event is None:
                continue
            event_status = event["event_status"]
            if event_status == previous_status == "REMOVED":
                continue
            event = self._for_message_edit(event, previous_place)
            place = message_place_key(event)
            place_changed = place is not None and place != previous_place
            if event_status == previous_status and not (event_status == "ACTIVE" and (details_pending or place_changed)):
                continue
            edits.append(MessageEdit(key, chat_id, message_id, message_kind, previous_status,
                                     event_status, dict(event, current_delivery=bool(observed_only)),
                                     details_pending=bool(details_pending), previous_place_key=previous_place,
                                     place_key=place))
        return edits

    def can_edit_message(self, edit: MessageEdit) -> bool:
        event = self._live_events((edit.event_key,)).get(edit.event_key)
        if event is None or event["event_status"] != edit.event_status:
            return False
        if message_place_key(self._for_message_edit(event, edit.previous_place_key)) != edit.place_key:
            return False
        with self.connection() as db:
            now = time.time()
            return db.execute("""
                SELECT 1 FROM telegram_deliveries AS d JOIN telegram_recipients AS r USING (chat_id)
                WHERE d.event_key = ? AND d.chat_id = ? AND d.message_id = ? AND d.message_kind = ?
                    AND d.message_event_status = ? AND d.message_details_pending = ? AND d.status = 'sent'
                    AND d.message_place_key IS ? AND d.message_edit_abandoned = 0 AND r.active = 1
                    AND coalesce(d.retry_not_before, 0) <= ?
                    AND EXISTS (SELECT 1 FROM telegram_settings WHERE slot = 1 AND sending_enabled = 1
                        AND live_restriction IS NULL AND coalesce(flood_not_before, 0) <= ?)
            """, (edit.event_key, edit.chat_id, edit.message_id,
                  edit.message_kind, edit.previous_status, int(edit.details_pending), edit.previous_place_key,
                  now, now)).fetchone() is not None

    def defer_message_edit(self, edit: MessageEdit) -> int | None:
        """Retry only this edit after a connection failure. The original delivery stays sent."""
        with self.connection() as db:
            now = time.time()
            row = db.execute("""
                UPDATE telegram_deliveries SET
                    retry_not_before = ? + min(?, ? * (1 << min(message_edit_failures, 7))),
                    message_edit_failures = message_edit_failures + 1
                WHERE event_key = ? AND chat_id = ? AND message_id = ?
                    AND status = 'sent' AND message_edit_abandoned = 0
                    AND message_kind = ? AND message_event_status = ?
                    AND message_details_pending = ? AND message_place_key IS ?
                RETURNING retry_not_before
            """, (now, MAX_EDIT_RETRY_SECONDS, LIVE_CONNECT_RETRY_SECONDS, edit.event_key, edit.chat_id,
                  edit.message_id, edit.message_kind, edit.previous_status, int(edit.details_pending),
                  edit.previous_place_key)).fetchone()
        return round(row[0] - now) if row else None

    def finish_message_edit(self, edit: MessageEdit, *, details_completed: bool = False) -> bool:
        if details_completed and (not edit.details_pending or edit.message_kind != "text"):
            return False
        return self._record_message_edit(edit, abandoned=False, details_completed=details_completed)

    def abandon_message_edit(self, edit: MessageEdit) -> bool:
        return self._record_message_edit(edit, abandoned=True)

    def _record_message_edit(self, edit: MessageEdit, *, abandoned: bool, details_completed: bool = False) -> bool:
        with self.connection() as db:
            return db.execute("""
                UPDATE telegram_deliveries SET message_event_status = :event_status, message_edit_abandoned = :abandoned,
                    message_edit_failures = 0, retry_not_before = NULL,
                    message_kind = CASE WHEN :details_completed THEN 'photo' ELSE message_kind END,
                    message_place_key = CASE WHEN :abandoned THEN message_place_key ELSE :place_key END,
                    message_details_pending = CASE WHEN :details_completed THEN 0 ELSE message_details_pending END,
                    message_details_at = CASE WHEN :details_completed THEN :details_at ELSE message_details_at END
                WHERE event_key = :event_key AND chat_id = :chat_id AND message_id = :message_id
                    AND message_kind = :message_kind AND message_event_status = :previous_status
                    AND message_details_pending = :details_pending AND message_place_key IS :previous_place_key
                    AND status = 'sent' AND message_edit_abandoned = 0
            """, {
                "event_status": edit.previous_status if abandoned else edit.event_status,
                "abandoned": int(abandoned),
                "details_completed": int(details_completed),
                "details_at": utc_now() if details_completed else None,
                "event_key": edit.event_key,
                "chat_id": edit.chat_id,
                "message_id": edit.message_id,
                "message_kind": edit.message_kind,
                "previous_status": edit.previous_status,
                "details_pending": int(edit.details_pending),
                "previous_place_key": edit.previous_place_key, "place_key": edit.place_key,
            }).rowcount == 1
