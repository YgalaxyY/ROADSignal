"""SQLite identity registry and pending local notifications."""

import json
import sqlite3
from contextlib import closing, contextmanager


@contextmanager
def event_store(path):
    with closing(sqlite3.connect(path)) as database:
        database.execute("CREATE TABLE IF NOT EXISTS seen_events (trfev TEXT PRIMARY KEY NOT NULL)")
        database.execute(
            "CREATE TABLE IF NOT EXISTS pending_notifications "
            "(trfev TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL)"
        )
        yield database


def insert_id(database, trfev):
    result = database.execute("INSERT OR IGNORE INTO seen_events (trfev) VALUES (?)", (trfev,))
    return result.rowcount == 1


def record_seen_id(database, trfev):
    if trfev is None:
        return None
    with database:
        return insert_id(database, trfev)


class SQLiteState:
    def __init__(self, database):
        self.database = database

    def register(self, event):
        identifier = event["trfev"]
        if identifier is None:
            return None
        with self.database:
            is_new = insert_id(self.database, identifier)
            self.record_observation(event)
            if is_new:
                payload = json.dumps({**event, "new": True}, ensure_ascii=False)
                self.database.execute(
                    "INSERT INTO pending_notifications (trfev, payload) VALUES (?, ?)",
                    (identifier, payload),
                )
        return is_new

    def record_observation(self, event):
        """Optional history write within the same transaction as the ID and outbox."""

    def update_location(self, identifier, location):
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            location = self.record_observation_location(identifier, location)
            self._fill_location("pending_notifications", identifier, location)
        return location

    def record_observation_location(self, identifier, location):
        """Optional history update within the same transaction as the outbox."""
        return location

    def store_map_preview(self, identifier, image):
        """Optional snapshot storage provided by the parser history."""

    def _fill_location(self, table, identifier, location, *, complete_address=False):
        row = self.database.execute(f"SELECT payload FROM {table} WHERE trfev = ?", (identifier,)).fetchone()
        if row is None:
            return location
        payload = json.loads(row[0])
        previous = payload.get("location")
        if previous is not None and not (complete_address and not previous.get("address") and location.get("address")):
            return previous
        payload["location"] = location
        self.database.execute(f"UPDATE {table} SET payload = ? WHERE trfev = ?",
                              (json.dumps(payload, ensure_ascii=False), identifier))
        return location

    def pending(self):
        rows = self.database.execute("SELECT payload FROM pending_notifications ORDER BY rowid")
        return [json.loads(payload) for (payload,) in rows]

    def acknowledge(self, identifier):
        with self.database:
            self.database.execute("DELETE FROM pending_notifications WHERE trfev = ?", (identifier,))
