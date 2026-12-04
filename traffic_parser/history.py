"""Parser history with SQLite transactions shared by detection and deduplication."""

import json
from datetime import datetime, timezone

from experiments.traffic_canvas.core import MAX_MAP_PREVIEW_BYTES
from experiments.traffic_canvas.state import SQLiteState


MAX_DETAIL_OBSERVATIONS = 3


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class ParserState(SQLiteState):
    def __init__(self, database, timings, source):
        super().__init__(database)
        self.timings = timings
        with database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_events (
                    trfev TEXT PRIMARY KEY NOT NULL,
                    registered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    payload TEXT NOT NULL,
                    first_seen_at TEXT,
                    last_seen_at TEXT,
                    observations INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REMOVED'))
                )
            """)
            columns = {row[1] for row in database.execute("PRAGMA table_info(parser_events)")}
            for column, definition in (("first_seen_at", "TEXT"), ("last_seen_at", "TEXT"),
                                       ("observations", "INTEGER NOT NULL DEFAULT 1"),
                                       ("status", "TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REMOVED'))")):
                if column not in columns:
                    database.execute(f"ALTER TABLE parser_events ADD COLUMN {column} {definition}")
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_source (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1), name TEXT NOT NULL
                )
            """)
            configured = database.execute("SELECT name FROM parser_source").fetchone()
            if configured is None:
                has_history = database.execute("SELECT 1 FROM parser_events LIMIT 1").fetchone()
                has_seen = database.execute("SELECT 1 FROM seen_events LIMIT 1").fetchone()
                if has_seen and (not has_history or source != "local_canvas"):
                    raise ValueError("Для этого источника укажите отдельный файл состояния.")
                database.execute("INSERT INTO parser_source VALUES (1, ?)", (source,))
            elif configured[0] != source:
                raise ValueError("Для этого источника укажите отдельный файл состояния.")
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_areas (
                    area_id TEXT PRIMARY KEY NOT NULL, status TEXT NOT NULL,
                    last_attempt_at TEXT NOT NULL, last_success_at TEXT
                )
            """)
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_map_previews (
                    trfev TEXT PRIMARY KEY NOT NULL, image BLOB NOT NULL
                )
            """)

    def register(self, event):
        return self.timings.measure("sqlite", super().register, event)

    def update_location(self, identifier, location):
        return self.timings.measure("sqlite", super().update_location, identifier, location)

    def store_map_preview(self, identifier, image):
        if (not isinstance(image, bytes) or len(image) > MAX_MAP_PREVIEW_BYTES
                or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9")):
            raise ValueError("Снимок карты должен быть JPEG размером до 1 МиБ.")
        with self.database:
            self.timings.measure("sqlite", self.database.execute, """
                INSERT INTO parser_map_previews (trfev, image)
                SELECT trfev, ? FROM parser_events WHERE trfev = ?
                ON CONFLICT (trfev) DO NOTHING
            """, (image, identifier))

    def pending(self):
        return self.timings.measure("sqlite", super().pending)

    def acknowledge(self, identifier):
        return self.timings.measure("sqlite", super().acknowledge, identifier)

    def record_observation(self, event):
        identifier = event["trfev"]
        row = self.database.execute("""
            SELECT payload, COALESCE(first_seen_at, registered_at), observations
            FROM parser_events WHERE trfev = ?
        """, (identifier,)).fetchone()
        now = utc_now()
        previous = json.loads(row[0]) if row else {}
        first = row[1] if row else now
        count = row[2] + 1 if row else 1
        event.update(first_seen_at=first, last_seen_at=now, processed_at=now)
        latest = previous | event
        latest.pop("new", None)
        previous_card = previous.get("card") or {}
        latest["card"] = previous_card | {
            key: value if value is not None else previous_card.get(key)
            for key, value in event["card"].items()
        }
        location = event["location"]
        previous_location = previous.get("location")
        if location is None or (previous_location and previous_location.get("address") and not location.get("address")):
            location = previous_location
        latest["location"] = location
        latest["event_url"] = event.get("event_url") or previous.get("event_url")
        self.database.execute("""
            INSERT INTO parser_events (trfev, payload, first_seen_at, last_seen_at, observations)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (trfev) DO UPDATE SET payload = excluded.payload,
                first_seen_at = excluded.first_seen_at, last_seen_at = excluded.last_seen_at,
                observations = excluded.observations, status = excluded.status
        """, (identifier, json.dumps(latest, ensure_ascii=False), first, now, count))

    def record_observation_location(self, identifier, location):
        return self._fill_location("parser_events", identifier, location, complete_address=True)

    def can_retry_details(self, identifier):
        row = self.database.execute("""
            SELECT e.payload, p.trfev FROM parser_events AS e
            LEFT JOIN parser_map_previews AS p USING (trfev)
            WHERE e.trfev = ? AND e.observations <= ?
        """, (identifier, MAX_DETAIL_OBSERVATIONS)).fetchone()
        if row is None:
            return False
        payload, preview_id = row
        event = json.loads(payload)
        location = event.get("location") or {}
        return (preview_id is None or not location.get("coordinates")
                or not (location.get("address") or (event.get("card") or {}).get("address")))

    def successful_areas(self):
        return {area_id for (area_id,) in self.database.execute(
            "SELECT area_id FROM parser_areas WHERE last_success_at IS NOT NULL"
        )}

    def record_area(self, area_id, status):
        now = utc_now()
        successful = now if status in ("empty", "events") else None
        with self.database:
            self.database.execute("""
                INSERT INTO parser_areas VALUES (?, ?, ?, ?)
                ON CONFLICT (area_id) DO UPDATE SET status = excluded.status,
                    last_attempt_at = excluded.last_attempt_at,
                    last_success_at = COALESCE(excluded.last_success_at, parser_areas.last_success_at)
            """, (area_id, status, now, successful))
