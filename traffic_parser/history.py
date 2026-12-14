"""Parser history with SQLite transactions shared by detection and deduplication."""

import json
import math
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic, time
from urllib.parse import urlsplit

from experiments.traffic_canvas.core import MAX_MAP_PREVIEW_BYTES
from experiments.traffic_canvas.probe import trfev_from_url
from experiments.traffic_canvas.state import SQLiteState

from .geo import verified_overview_location
from .live_profile import is_city_traffic_page


MAX_DETAIL_ATTEMPTS = 3
# A single tighter view can add one z16 -> z17 recentering pair for the entire ID.
MAX_REFINEMENT_ATTEMPTS = MAX_DETAIL_ATTEMPTS + 2
DETAIL_PREVIEW_RETRY_SECONDS = 60
MAX_ABSENCE_OBSERVATION_GAP = timedelta(minutes=10)
PENDING_SIGNAL_SECONDS = 15 * 60
MAX_PENDING_SIGNALS = 512


@dataclass(frozen=True)
class RefinementBudget:
    attempts: int
    attempt_limit: int
    retry_in: float
    status: str
    previous: dict


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def vector_received_at(signal):
    if not isinstance(signal, dict):
        return None
    try:
        when = datetime.fromisoformat(signal["received_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return when if when.tzinfo is not None else None


def location_is_more_precise(previous, refined):
    overview = "map_overview_projection"
    map_estimates = ("map_center", "map_detail_projection", "map_detail_vector", "public_card_footprint", overview)
    old_method, new_method = previous.get("method"), refined.get("method")
    if old_method == overview and new_method == "card_description":
        return True
    if old_method == "card_description" and new_method == overview:
        return False
    if old_method in map_estimates and new_method in map_estimates:
        old_radius = previous.get("accuracy_m")
        new_radius = refined.get("accuracy_m")
        if all(type(radius) in (int, float) and math.isfinite(radius) and radius > 0
               for radius in (old_radius, new_radius)) and old_radius != new_radius:
            return new_radius < old_radius
        if new_method == overview and old_method != overview:
            return False
    return None


def prefer_refined_location(previous, refined):
    more_precise = location_is_more_precise(previous, refined)
    if more_precise is not None:
        return more_precise
    return not previous.get("address") and bool(refined.get("address"))


def same_covered_area(previous, current):
    if previous == current:
        return True
    # Fixed overviews include the declared geographic bounds as the final segment.
    return (isinstance(previous, str) and isinstance(current, str)
            and previous.startswith("overview:") and current.startswith("overview:")
            and previous.rsplit(":", 1)[-1] == current.rsplit(":", 1)[-1])


class ParserState(SQLiteState):
    def __init__(self, database, timings, source):
        super().__init__(database)
        self.timings = timings
        self.absent = {}
        self.before_generation = {}
        self._pending_signals = OrderedDict()
        self.last_complete_observation = None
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
                    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REMOVED')),
                    removed_at TEXT,
                    detail_attempts INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {row[1] for row in database.execute("PRAGMA table_info(parser_events)")}
            for column, definition in (("first_seen_at", "TEXT"), ("last_seen_at", "TEXT"),
                                       ("observations", "INTEGER NOT NULL DEFAULT 1"),
                                       ("status", "TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REMOVED'))"),
                                       ("removed_at", "TEXT"), ("detail_attempts", "INTEGER NOT NULL DEFAULT 0")):
                if column not in columns:
                    database.execute(f"ALTER TABLE parser_events ADD COLUMN {column} {definition}")
            database.execute("""
                CREATE INDEX IF NOT EXISTS parser_active_last_seen ON parser_events(last_seen_at DESC, trfev DESC)
                WHERE status = 'ACTIVE'
            """)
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
                CREATE TABLE IF NOT EXISTS parser_coverage_minutes (
                    area_id TEXT NOT NULL, minute_utc INTEGER NOT NULL,
                    cycles INTEGER NOT NULL, full_frames INTEGER NOT NULL,
                    deferred_cycles INTEGER NOT NULL, error_cycles INTEGER NOT NULL,
                    last_full_at TEXT, PRIMARY KEY (minute_utc, area_id)
                ) WITHOUT ROWID
            """)
            if not database.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'parser_initial_coverage'"
            ).fetchone():
                database.execute("""
                    CREATE TABLE parser_initial_coverage (
                        area_id TEXT PRIMARY KEY NOT NULL, verified_at TEXT, migration_started_at TEXT
                    )
                """)
                # Legacy aggregates have no projection or unknown-ID flag. They
                # identify an existing monitor, never proof of a clean pass.
                database.execute("""
                    INSERT INTO parser_initial_coverage (area_id, migration_started_at)
                    SELECT a.area_id, ? FROM parser_areas a
                    WHERE a.last_success_at IS NOT NULL AND a.area_id GLOB 'overview:*'
                      AND EXISTS (SELECT 1 FROM parser_coverage_minutes m
                                  WHERE m.area_id = a.area_id AND m.full_frames > 0
                                    AND m.deferred_cycles = 0 AND m.error_cycles = 0)
                """, (utc_now(),))
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_map_previews (
                    trfev TEXT PRIMARY KEY NOT NULL, image BLOB NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'detail' CHECK (kind IN ('detail', 'overview'))
                )
            """)
            if not any(row[1] == "kind" for row in database.execute("PRAGMA table_info(parser_map_previews)")):
                database.execute("""
                    ALTER TABLE parser_map_previews ADD COLUMN kind TEXT NOT NULL DEFAULT 'detail'
                    CHECK (kind IN ('detail', 'overview'))
                """)
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_detail_jobs (
                    trfev TEXT PRIMARY KEY NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL,
                    attempt_limit INTEGER NOT NULL DEFAULT 3,
                    last_result TEXT,
                    finished_at TEXT
                )
            """)
            columns = {row[1] for row in database.execute("PRAGMA table_info(parser_detail_jobs)")}
            if "attempt_limit" not in columns:
                database.execute("ALTER TABLE parser_detail_jobs ADD COLUMN attempt_limit INTEGER NOT NULL DEFAULT 3")
                database.execute("""
                    UPDATE parser_detail_jobs AS j SET attempt_limit = ?
                    WHERE attempts = ?
                        AND EXISTS (SELECT 1 FROM parser_events e WHERE e.trfev = j.trfev AND e.status = 'ACTIVE')
                        AND NOT EXISTS (SELECT 1 FROM parser_map_previews p WHERE p.trfev = j.trfev AND p.kind = 'detail')
                """, (MAX_DETAIL_ATTEMPTS + 1, MAX_DETAIL_ATTEMPTS))
            for name in ("last_result", "finished_at"):
                if name not in columns:
                    database.execute(f"ALTER TABLE parser_detail_jobs ADD COLUMN {name} TEXT")
            database.execute("""
                CREATE TABLE IF NOT EXISTS parser_refinement_cooldowns (
                    trfev TEXT PRIMARY KEY NOT NULL, retry_at REAL NOT NULL,
                    observed_at TEXT NOT NULL, generation TEXT NOT NULL,
                    zoom REAL NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL
                )
            """)
            # Legacy rows were written only after three failed navigations.
            # Expiring a timer must not buy another set of attempts.
            columns = {row[1] for row in database.execute("PRAGMA table_info(parser_refinement_cooldowns)")}
            for name, definition in (
                ("attempts", "INTEGER NOT NULL DEFAULT 3"),
                ("attempt_limit", "INTEGER NOT NULL DEFAULT 3"),
                ("status", "TEXT NOT NULL DEFAULT 'exhausted'"),
                ("last_result", "TEXT"),
            ):
                if name not in columns:
                    database.execute(f"ALTER TABLE parser_refinement_cooldowns ADD COLUMN {name} {definition}")

    def register(self, event):
        return self.timings.measure("sqlite", super().register, event)

    def has_seen(self, identifier):
        return self.database.execute("SELECT 1 FROM seen_events WHERE trfev = ?", (identifier,)).fetchone() is not None

    def active_event(self, identifier):
        row = self.database.execute("SELECT payload FROM parser_events WHERE trfev = ? AND status = 'ACTIVE'",
                                    (identifier,)).fetchone()
        return json.loads(row[0]) if row else None

    def refinement_budget(self, identifier):
        row = self.database.execute("""
            SELECT attempts, attempt_limit, retry_at, status, observed_at, generation, zoom, latitude, longitude
            FROM parser_refinement_cooldowns WHERE trfev = ?
        """, (identifier,)).fetchone()
        if row is None:
            return None
        attempts, limit, retry_at, status, observed, generation, zoom, latitude, longitude = row
        return RefinementBudget(attempts, limit, max(0, retry_at - time()), status, {
            "observed_at": observed, "road_event_generation": generation, "map_observation": {"zoom": zoom},
            "overview_point": {"latitude": latitude, "longitude": longitude},
        })

    def begin_refinement_attempt(self, event, attempts, limit, retry_seconds):
        """Charge before goto. A crash or another queue with a stale count cannot refund the action."""
        if (not 0 <= attempts < limit <= MAX_REFINEMENT_ATTEMPTS
                or limit != (MAX_DETAIL_ATTEMPTS if attempts < MAX_DETAIL_ATTEMPTS else MAX_REFINEMENT_ATTEMPTS)):
            return False
        point = event["overview_point"]
        identifier = event["trfev"]
        status = "exhausted" if attempts + 1 == limit else "pending"
        with self.database:
            return bool(self.database.execute("""
                INSERT INTO parser_refinement_cooldowns
                    (trfev, retry_at, observed_at, generation, zoom, latitude, longitude,
                     attempts, attempt_limit, status, last_result)
                SELECT trfev, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'navigation_started'
                FROM parser_events WHERE trfev = ? AND status = 'ACTIVE'
                    AND COALESCE((SELECT attempts FROM parser_refinement_cooldowns WHERE trfev = ?), 0) = ?
                ON CONFLICT (trfev) DO UPDATE SET
                    retry_at = excluded.retry_at, observed_at = excluded.observed_at, generation = excluded.generation,
                    zoom = excluded.zoom, latitude = excluded.latitude, longitude = excluded.longitude,
                    attempts = excluded.attempts, attempt_limit = excluded.attempt_limit,
                    status = excluded.status, last_result = excluded.last_result
                WHERE (status = 'pending' AND attempt_limit = excluded.attempt_limit)
                   OR (status = 'exhausted' AND zoom < excluded.zoom
                       AND (latitude != excluded.latitude OR longitude != excluded.longitude))
            """, (time() + retry_seconds, event["observed_at"], event["road_event_generation"],
                  event["map_observation"]["zoom"], point["latitude"], point["longitude"],
                  attempts + 1, limit, status, identifier, identifier, attempts)).rowcount)

    def finish_refinement_attempt(self, identifier, attempts, status, reason, retry_seconds):
        with self.database:
            self.database.execute("""
                UPDATE parser_refinement_cooldowns SET status = ?, last_result = ?, retry_at = ?
                WHERE trfev = ? AND attempts = ? AND status != 'resolved'
            """, (status, reason, time() + retry_seconds, identifier, attempts))

    def recent_overview_batches(self, area_id, frame_at, max_age, limit):
        """One indexed batch per resume. Registration may finish just after the source frame."""
        try:
            frame = datetime.fromisoformat(frame_at)
        except (TypeError, ValueError):
            return
        if frame.utcoffset() is None:
            return
        cutoff = frame - max_age
        cursor = ()
        while True:
            page = "AND (last_seen_at, trfev) < (?, ?)" if cursor else ""
            rows = self.database.execute(f"""
                SELECT trfev, payload, last_seen_at FROM parser_events WHERE status = 'ACTIVE' AND last_seen_at >= ?
                {page} ORDER BY last_seen_at DESC, trfev DESC LIMIT ?
            """, (cutoff.astimezone(timezone.utc).isoformat(), *cursor, limit)).fetchall()
            if not rows:
                return
            events = []
            for identifier, payload, _ in rows:
                try:
                    event = self._detail_preview_event(identifier, payload)
                    if event is None or not same_covered_area(event["area_id"], area_id):
                        continue
                    observed = datetime.fromisoformat(event.get("observed_at") or "")
                    if observed.utcoffset() is not None and cutoff <= observed <= frame:
                        events.append(event)
                except (TypeError, ValueError):
                    continue
            yield events
            if len(rows) < limit:
                return
            cursor = rows[-1][2], rows[-1][0]

    def recent_city_positions(self, area_id, snapshot, max_age):
        """Exact recent city pixels for ordering the first click after a restart."""
        camera = snapshot.camera
        if not camera.get("overview_projection_verified"):
            return set()
        positions = set()
        batches = self.recent_overview_batches(area_id, snapshot.observed_at, max_age, 32)
        for event in next(batches, []):
            view = event.get("map_observation") or {}
            if (event["area_id"] != area_id or view.get("sector") or view.get("detail_only")
                    or any(view.get(key) != camera[key] for key in ("center", "zoom", "capture_box_css"))):
                continue
            marker = view.get("marker_css") or {}
            if isinstance(marker.get("x"), int) and isinstance(marker.get("y"), int):
                positions.add((marker["x"], marker["y"]))
        return positions

    def sector_after_removal(self, identifier, generation):
        row = self.database.execute("SELECT payload, removed_at FROM parser_events WHERE trfev = ? AND status = 'REMOVED'",
                                    (identifier,)).fetchone()
        if row is None:
            return True
        removed = json.loads(row[0])
        try:
            # The exact-link check can see a newer layer than the initial city frame.
            threshold = max(datetime.fromisoformat(t) for t in (removed.get("removed_generation"),
                            removed.get("removal_verified_at") or row[1]) if t)
            return datetime.fromisoformat(generation) > threshold
        except (ValueError, TypeError):
            return False

    def update_location(self, identifier, location):
        return self.timings.measure("sqlite", super().update_location, identifier, location)

    @staticmethod
    def _validate_map_preview(image):
        if (not isinstance(image, bytes) or len(image) > MAX_MAP_PREVIEW_BYTES
                or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9")):
            raise ValueError("Снимок карты должен быть JPEG размером до 1 МиБ.")

    def _write_map_preview(self, identifier, image, kind):
        return bool(self.timings.measure("sqlite", self.database.execute, """
            INSERT INTO parser_map_previews (trfev, image, kind)
            SELECT trfev, ?, ? FROM parser_events WHERE trfev = ?
            ON CONFLICT (trfev) DO UPDATE SET image = excluded.image, kind = excluded.kind
            WHERE parser_map_previews.kind = 'overview' AND excluded.kind = 'detail'
        """, (image, kind, identifier)).rowcount)

    def store_map_preview(self, identifier, image, *, kind="detail"):
        self._validate_map_preview(image)
        with self.database:
            return self._write_map_preview(identifier, image, kind)

    @staticmethod
    def _detail_preview_event(identifier, payload):
        event = json.loads(payload)
        if (not isinstance(event, dict) or event.get("trfev") != identifier
                or event.get("source") != "yandex_live" or event.get("origin") != "live"
                or event.get("confirmed") is not True or event.get("observation_valid") is not True
                or not isinstance(event.get("area_id"), str) or not event["area_id"].startswith("overview:")
                or not isinstance(event.get("event_url"), str)):
            return None
        try:
            parts = urlsplit(event["event_url"])
        except ValueError:
            return None
        if is_city_traffic_page(parts) and trfev_from_url(parts.geturl()) == identifier:
            return event
        return None

    def queue_detail_preview(self, identifier):
        """Remember a verified ID. The worker starts the job only after an actual text receipt."""
        with self.database:
            row = self.database.execute("""
                SELECT e.payload FROM parser_events e
                WHERE e.trfev = ? AND e.status = 'ACTIVE'
                    AND NOT EXISTS (SELECT 1 FROM parser_map_previews p WHERE p.trfev = e.trfev AND p.kind = 'detail')
                    AND NOT EXISTS (SELECT 1 FROM parser_detail_jobs j WHERE j.trfev = e.trfev)
            """, (identifier,)).fetchone()
            if row is None or self._detail_preview_event(identifier, row[0]) is None:
                return False
            return bool(self.database.execute("""
                INSERT INTO parser_detail_jobs (trfev, next_attempt_at) VALUES (?, ?)
                ON CONFLICT (trfev) DO NOTHING
            """, (identifier, time())).rowcount)

    def next_detail_preview(self, area_id, eligible_ids, confirmed_ids=()):
        """Prefer a due job visible on the latest complete frame over a recently seen job."""
        eligible_ids = set(eligible_ids)
        if not eligible_ids:
            return None
        confirmed_ids = set(confirmed_ids)
        rows = self.database.execute("""
            SELECT e.trfev, e.payload, julianday(e.last_seen_at) >= julianday('now', '-10 minutes')
            FROM parser_detail_jobs j JOIN parser_events e USING (trfev)
            WHERE e.status = 'ACTIVE' AND j.attempts < j.attempt_limit AND j.next_attempt_at <= ?
                AND (j.attempts < ? OR julianday(e.last_seen_at) >= julianday('now', '-10 minutes'))
                AND NOT EXISTS (SELECT 1 FROM parser_map_previews p WHERE p.trfev = e.trfev AND p.kind = 'detail')
            ORDER BY j.next_attempt_at, j.rowid
        """, (time(), MAX_DETAIL_ATTEMPTS))
        recent = None
        for identifier, payload, recently_seen in rows:
            if identifier not in eligible_ids or (identifier not in confirmed_ids and (recent or not recently_seen)):
                continue
            event = self._detail_preview_event(identifier, payload)
            if event is not None and same_covered_area(event["area_id"], area_id):
                if identifier in confirmed_ids:
                    return event
                recent = event
        return recent

    def record_detail_preview_attempt(self, identifier, eligible_ids):
        """Charge a single attempt immediately before a guarded exact-link navigation."""
        if identifier not in eligible_ids:
            return None
        started = time()
        with self.database:
            changed = self.timings.measure("sqlite", self.database.execute, """
                UPDATE parser_detail_jobs SET attempts = attempts + 1, next_attempt_at = ?,
                    last_result = 'started', finished_at = NULL
                WHERE trfev = ? AND attempts < attempt_limit AND next_attempt_at <= ?
                    AND EXISTS (SELECT 1 FROM parser_events e WHERE e.trfev = ? AND e.status = 'ACTIVE')
                    AND NOT EXISTS (SELECT 1 FROM parser_map_previews p WHERE p.trfev = ? AND p.kind = 'detail')
            """, (started + DETAIL_PREVIEW_RETRY_SECONDS, identifier, started,
                  identifier, identifier)).rowcount
            if changed:
                return self.database.execute("SELECT attempts FROM parser_detail_jobs WHERE trfev = ?",
                                             (identifier,)).fetchone()[0]
        return None

    def defer_detail_preview(self, identifier):
        """Delay a job that failed before navigation without charging an attempt."""
        retry_at = time() + DETAIL_PREVIEW_RETRY_SECONDS
        with self.database:
            return bool(self.database.execute("""
                UPDATE parser_detail_jobs SET next_attempt_at = ?
                WHERE trfev = ? AND attempts < attempt_limit AND next_attempt_at < ?
            """, (retry_at, identifier, retry_at)).rowcount)

    def refine_active_photo_location(self, identifier, location):
        """Store a verified improvement even when the optional photo is still pending."""
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            event = self.active_event(identifier)
            if event is None:
                return False
            previous = event.get("location")
            if previous == location or (previous and not prefer_refined_location(previous, location)):
                return False
            stored = self.record_observation_location(identifier, location)
            self._fill_location("pending_notifications", identifier, stored, prefer_location=prefer_refined_location)
            return stored == location

    def finish_detail_preview_attempt(self, identifier, attempt, result):
        with self.database:
            self.database.execute("""
                UPDATE parser_detail_jobs SET last_result = ?, finished_at = ?
                WHERE trfev = ? AND attempts = ? AND last_result = 'started'
            """, (result, utc_now(), identifier, attempt))

    def complete_detail_preview(self, identifier, image, *, location=None, card_time=None):
        """Commit a verified close-up, missing card time and location while the event is active."""
        self._validate_map_preview(image)
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            started = self.database.execute("""
                SELECT e.payload FROM parser_detail_jobs j JOIN parser_events e USING (trfev)
                WHERE e.trfev = ? AND e.status = 'ACTIVE' AND j.attempts > 0
            """, (identifier,)).fetchone()
            if started is None or not self._write_map_preview(identifier, image, "detail"):
                return False
            if card_time is not None:
                event = json.loads(started[0])
                if event.get("vector_signal") and not event["card"].get("shown_time"):
                    event["card"]["shown_time"], event["card_time_read_at"] = card_time
                    self.database.execute("UPDATE parser_events SET payload = ? WHERE trfev = ?",
                                          (json.dumps(event, ensure_ascii=False), identifier))
            if location is not None:
                location = self.record_observation_location(identifier, location)
                self._fill_location("pending_notifications", identifier, location, prefer_location=prefer_refined_location)
            self.database.execute("UPDATE parser_detail_jobs SET last_result = 'stored', finished_at = ? WHERE trfev = ?",
                                  (utc_now(), identifier))
            return True

    def pending(self):
        return self.timings.measure("sqlite", super().pending)

    def acknowledge(self, identifier):
        return self.timings.measure("sqlite", super().acknowledge, identifier)

    def _expire_signals(self, now):
        while self._pending_signals and next(iter(self._pending_signals.values()))[0] <= now:
            self._pending_signals.popitem(last=False)

    def remember_initial_vector(self, identifier, signal):
        """A rejected point is only a potential timing sample, never an observation."""
        now = monotonic()
        self._expire_signals(now)
        received = vector_received_at(signal)
        if not received:
            return
        prior = self._pending_signals.get(identifier)
        if prior and vector_received_at(prior[1]) <= received:
            return
        # Preserve the original deadline and FIFO order on repeated sightings.
        deadline = prior[0] if prior else now + PENDING_SIGNAL_SECONDS
        self._pending_signals[identifier] = (deadline, dict(signal))
        if len(self._pending_signals) > MAX_PENDING_SIGNALS:
            self._pending_signals.popitem(last=False)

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
        if event.get("observation_valid") is False and row:
            self.database.execute("UPDATE parser_events SET observations = ? WHERE trfev = ?", (count, identifier))
            return
        view = event.get("map_observation") or {}
        is_vector = view.get("vector") is True
        # A transfer may be decoded after a newer one from another camera.
        # Keep one coherent receipt, including its original version and view.
        prior_received = vector_received_at(previous.get("vector_signal"))
        received = vector_received_at(event.get("vector_signal"))
        if prior_received and (not received or prior_received <= received):
            event["vector_signal"] = previous["vector_signal"]
        if (view and not is_vector and event.get("origin") == "live" and event.get("observation_valid") is True
                and (event.get("area_id") or "").startswith("overview:")):
            name = view.get("sector") or ("detail" if view.get("detail_only") else "city")
            first_by_view = dict(previous.get("first_by_view") or {})
            if name not in first_by_view:
                first_by_view[name] = {"frame_at": event["observed_at"],
                                       "candidate_at": event.get("first_candidate_at"),
                                       "confirmed_at": event.get("confirmed_at") or now}
                if view.get("local_tile_count"):
                    first_by_view[name]["local_tile_count"] = view["local_tile_count"]
            event["first_by_view"] = first_by_view
        self.absent.pop(identifier, None)
        self.before_generation.pop(identifier, None)
        event.update(first_seen_at=first, last_seen_at=now, processed_at=now)
        previous_card = previous.get("card") or {}
        if event["card"].get("shown_time"):
            event["card_time_read_at"] = event.get("confirmed_at") or now
        elif previous_card.get("shown_time") and not previous.get("card_time_read_at"):
            # Keep the best existing date when the payload predates per-field timestamps.
            prior_read = previous.get("processed_at") or previous.get("confirmed_at") or previous.get("observed_at")
            if prior_read:
                event["card_time_read_at"] = prior_read
        if previous.get("first_captured_at"):
            event["first_captured_at"] = previous["first_captured_at"]
        elif (not is_vector and event.get("observation_valid") is True and event.get("observed_at")
              and (not previous or prior_received or previous.get("observation_valid") is False)):
            event["first_captured_at"] = event["observed_at"]
        if is_vector or previous.get("first_captured_at"):
            event.pop("first_candidate_at", None)
        if "confirmed_at" in event and previous and previous.get("observation_valid") is not False:
            if "confirmed_at" in previous:
                event["confirmed_at"] = previous["confirmed_at"]
            else:
                event.pop("confirmed_at")
        latest = previous | event
        # Only annotate the stored payload after a matching, valid confirmation.
        # Never pass this timing to the baseline, delivery or preview gates.
        if (self._pending_signals and event.get("confirmed") is True
                and event.get("observation_valid") is True and event.get("origin") == "live"
                and event.get("source") == "yandex_live"):
            self._expire_signals(monotonic())
            sample = self._pending_signals.get(identifier)
            if sample and not previous.get("initial_vector_signal"):
                latest["initial_vector_signal"] = sample[1]
        old_view = previous.get("map_observation") or {}
        if row and (view.get("sector") or old_view.get("sector")):
            old_frame, new_frame = previous.get("observed_at"), event.get("observed_at")
            old_layer, new_layer = previous.get("road_event_generation"), event.get("road_event_generation")
            if ((old_frame and new_frame and datetime.fromisoformat(old_frame) > datetime.fromisoformat(new_frame))
                    or (old_layer and new_layer and datetime.fromisoformat(old_layer) > datetime.fromisoformat(new_layer))):
                for key in ("observed_at", "map_observation", "road_event_generation", "area_id",
                            "overview_point", "verified_window_bounds"):
                    if key in previous:
                        latest[key] = previous[key]
        latest.pop("new", None)
        latest.pop("status", None)
        latest.pop("removed_at", None)
        latest.pop("removed_generation", None)
        latest.pop("removal_verified_at", None)
        latest["card"] = previous_card | {
            key: value if value is not None else previous_card.get(key)
            for key, value in event["card"].items()
        }
        location = event["location"]
        previous_location = previous.get("location")
        last_view = previous.get("map_observation") or {}
        confirmed_from_overview = (last_view.get("detail_only") is True
                                   and last_view.get("needs_overview_location") is True
                                   and event.get("observation_valid") is True
                                   and not view.get("needs_overview_location")
                                   and event.get("overview_point") is not None)
        if location is None:
            if not confirmed_from_overview:
                location = previous_location
        elif previous_location:
            more_precise = location_is_more_precise(previous_location, location)
            if more_precise is False or (
                more_precise is None and previous_location.get("address") and not location.get("address")
            ):
                location = previous_location
        latest["location"] = location
        latest["event_url"] = event.get("event_url") or previous.get("event_url")
        self.database.execute("""
            INSERT INTO parser_events (trfev, payload, first_seen_at, last_seen_at, observations)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (trfev) DO UPDATE SET payload = excluded.payload,
                first_seen_at = excluded.first_seen_at, last_seen_at = excluded.last_seen_at,
                observations = excluded.observations, status = excluded.status, removed_at = NULL
        """, (identifier, json.dumps(latest, ensure_ascii=False), first, now, count))
        if latest.get("initial_vector_signal"):
            self._pending_signals.pop(identifier, None)
        if confirmed_from_overview:
            event["_confirmed_from_overview"] = True

    def note_boundary_check(self, active, evidence):
        """A rejected point is diagnostic only. Never renew presence or publish it."""
        old = active.get("boundary_check")
        if old and (old["generation"] > evidence["generation"] or (
                old["generation"] == evidence["generation"] and old["radius_m"] <= evidence["radius_m"])):
            return False
        with self.database:
            row = self.database.execute(
                "SELECT payload FROM parser_events WHERE trfev=? AND status='ACTIVE'", (active["trfev"],)
            ).fetchone()
            if not row or json.loads(row[0]) != active:
                return False
            return bool(self.database.execute("""
                UPDATE parser_events SET payload = ? WHERE trfev = ? AND status = 'ACTIVE' AND payload = ?
            """, (json.dumps(dict(active, boundary_check=evidence), ensure_ascii=False),
                  active["trfev"], row[0])).rowcount)

    def record_observation_location(self, identifier, location):
        return self._fill_location("parser_events", identifier, location, prefer_location=prefer_refined_location)

    def record_detail_attempt(self, identifier):
        with self.database:
            self.timings.measure("sqlite", self.database.execute, """
                UPDATE parser_events SET detail_attempts = detail_attempts + 1 WHERE trfev = ?
            """, (identifier,))

    def can_retry_details(self, identifier, *, overview_sufficient=False):
        row = self.database.execute("""
            SELECT e.payload, p.kind FROM parser_events AS e
            LEFT JOIN parser_map_previews AS p USING (trfev)
            WHERE e.trfev = ? AND e.detail_attempts < ?
        """, (identifier, MAX_DETAIL_ATTEMPTS)).fetchone()
        if row is None:
            return False
        payload, preview_kind = row
        if overview_sufficient and preview_kind == "overview":
            return False
        event = json.loads(payload)
        location = event.get("location") or {}
        return (preview_kind is None or not location.get("coordinates")
                or not (location.get("address") or (event.get("card") or {}).get("address")))

    @staticmethod
    def covers_location(bounds, location):
        latitude = (location.get("coordinates") or {}).get("latitude")
        longitude = (location.get("coordinates") or {}).get("longitude")
        if not (type(latitude) in (int, float) and type(longitude) in (int, float)
                and bounds.south <= latitude <= bounds.north and bounds.west <= longitude <= bounds.east):
            return False
        accuracy = location.get("accuracy_m")
        if type(accuracy) not in (int, float) or not math.isfinite(accuracy) or accuracy <= 0:
            return True
        # Use a conservative latitude scale and the latitude with the smallest longitude scale in this view.
        latitude_margin = accuracy / 110_000
        longitude_margin = latitude_margin / math.cos(math.radians(max(abs(bounds.south), abs(bounds.north))))
        return (bounds.south + latitude_margin <= latitude <= bounds.north - latitude_margin
                and bounds.west + longitude_margin <= longitude <= bounds.east - longitude_margin)

    def has_missing_overview_event(self, area_id, bounds, cached_ids, absence_possible):
        if bounds is None:
            return False
        cached_ids = set(cached_ids)
        for identifier, payload in self.database.execute("""
            SELECT trfev, payload FROM parser_events WHERE status = 'ACTIVE'
        """):
            if identifier in cached_ids:
                continue
            event = json.loads(payload)
            if not same_covered_area(event.get("area_id"), area_id) or event.get("observation_valid") is not True:
                continue
            location = event.get("location") or verified_overview_location(event)
            if location is not None and self.covers_location(bounds, location) and absence_possible(event):
                return True
        return False

    def record_presence(self, area_id, observed_at, observed_ids, bounds, removal_observations, *,
                        generation=None, absence_visible=None, confirm_removal=None, queue_removal=None):
        """Track absence only across fresh, complete observations of the same verified area."""
        def reset_series():
            self.absent.clear()
            self.before_generation.clear()

        if bounds is None or not isinstance(observed_at, str):
            reset_series()
            return []
        try:
            captured_at = datetime.fromisoformat(observed_at)
        except ValueError:
            reset_series()
            return []
        previous = self.last_complete_observation
        if captured_at.tzinfo is None or (previous and captured_at <= previous[1]):
            reset_series()
            return []
        if previous and previous[0] != area_id:
            reset_series()
        elif previous and generation is not None and previous[2] is not None:
            if generation == previous[2] and queue_removal is None:
                return []
            if generation < previous[2]:
                reset_series()
                return []
            if generation - previous[2] > MAX_ABSENCE_OBSERVATION_GAP:
                reset_series()
        # A nearby control may be read later on the same layer. Recompute
        # from the series *before* this version, never increment it twice.
        if queue_removal is not None and (not previous or (area_id, generation) != (previous[0], previous[2])):
            self.before_generation = self.absent.copy()
        counts = self.before_generation if queue_removal is not None else self.absent
        self.last_complete_observation = area_id, captured_at, generation

        absent = {}
        removed = []
        rows = self.database.execute("""
            SELECT trfev, payload FROM parser_events WHERE status = 'ACTIVE' ORDER BY first_seen_at, trfev
        """).fetchall()
        link_checked = False
        try:
            for identifier, payload in rows:
                if identifier in observed_ids:
                    continue
                event = json.loads(payload)
                location = event.get("location") or verified_overview_location(event)
                if (not same_covered_area(event.get("area_id"), area_id) or event.get("observation_valid") is not True
                        or location is None or not self.covers_location(bounds, location)):
                    continue
                if absence_visible is not None and not absence_visible(event):
                    continue
                if generation is not None:
                    try:
                        latest_seen = datetime.fromisoformat(event["observed_at"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if latest_seen.tzinfo is None or generation <= latest_seen:
                        continue
                missed = counts.get(identifier, 0) + 1
                if missed < removal_observations:
                    absent[identifier] = missed
                    continue
                if queue_removal is not None:
                    # The verified frame is shared by all eligible IDs. Link checks
                    # run independently, without taking the overview away from detection.
                    absent[identifier] = removal_observations
                    queue_removal(identifier, payload, observed_at, generation)
                    continue
                if confirm_removal is not None:
                    if link_checked:
                        absent[identifier] = removal_observations - 1
                        continue
                    link_checked = True
                    if not confirm_removal(event, generation):
                        continue
                if self.mark_removed(identifier, payload, observed_at, generation):
                    removed.append(identifier)
        finally:
            self.absent = absent
        return sorted(removed)

    def mark_removed(self, identifier, payload, observed_at, generation):
        """A re-observation or refinement during the public link check invalidates the proof."""
        event = json.loads(payload)
        event.update(status="REMOVED", removed_at=observed_at)
        if generation is not None:
            event["removed_generation"] = generation.isoformat()
            event["removal_verified_at"] = utc_now()
        with self.database:
            changed = self.database.execute("""
                UPDATE parser_events SET status = 'REMOVED', removed_at = ?, payload = ?
                WHERE trfev = ? AND status = 'ACTIVE' AND payload = ?
            """, (observed_at, json.dumps(event, ensure_ascii=False), identifier, payload)).rowcount
            if changed:
                self.database.execute("DELETE FROM parser_refinement_cooldowns WHERE trfev = ?", (identifier,))
        self.absent.pop(identifier, None)
        self.before_generation.pop(identifier, None)
        return bool(changed)

    def successful_areas(self):
        return {area_id for (area_id,) in self.database.execute("""
            SELECT area_id FROM parser_areas
            WHERE last_success_at IS NOT NULL AND area_id NOT GLOB 'overview:*'
            UNION ALL
            SELECT area_id FROM parser_initial_coverage WHERE verified_at IS NOT NULL
        """)}

    def _verify_initial_coverage(self, area_id, now, observed_ids):
        row = self.database.execute("""
            SELECT migration_started_at FROM parser_initial_coverage
            WHERE area_id = ? AND verified_at IS NULL
        """, (area_id,)).fetchone()
        self.database.execute("""
            INSERT INTO parser_initial_coverage (area_id, verified_at) VALUES (?, ?)
            ON CONFLICT (area_id) DO UPDATE SET verified_at = excluded.verified_at
            WHERE parser_initial_coverage.verified_at IS NULL
        """, (area_id, now))
        if not row or not row[0]:
            return None
        recovered = []
        # A previous installation already has a baseline. Restore only new
        # arrivals during revalidation, still identified on this clean frame.
        # Commit the outbox and the readiness proof in the same transaction.
        for identifier in observed_ids:
            event = self.active_event(identifier)
            if (not event or event.get("area_id") != area_id or event.get("observation_valid") is not True
                    or (event.get("first_seen_at") or "") < row[0]):
                continue
            event["new"] = True
            self.database.execute("""
                INSERT OR IGNORE INTO pending_notifications (trfev, payload) VALUES (?, ?)
            """, (identifier, json.dumps(event, ensure_ascii=False)))
            recovered.append(event)
        return recovered

    def record_area(self, area_id, status, *, frame_at=None, full_frame=False, deferred=False, errors=False,
                    verify_initial=False, observed_ids=()):
        now = utc_now()
        successful = now if status in ("empty", "events") else None
        with self.database:
            if status is not None:
                self.database.execute("""
                    INSERT INTO parser_areas VALUES (?, ?, ?, ?)
                    ON CONFLICT (area_id) DO UPDATE SET status = excluded.status,
                        last_attempt_at = excluded.last_attempt_at,
                        last_success_at = COALESCE(excluded.last_success_at, parser_areas.last_success_at)
                """, (area_id, status, now, successful))
            if frame_at is not None:
                minute = int(datetime.fromisoformat(frame_at).timestamp()) // 60
                self.database.execute("""
                    INSERT INTO parser_coverage_minutes
                        (area_id, minute_utc, cycles, full_frames, deferred_cycles, error_cycles, last_full_at)
                    VALUES (?, ?, 1, ?, ?, ?, ?)
                    ON CONFLICT (minute_utc, area_id) DO UPDATE SET
                        cycles = cycles + 1, full_frames = full_frames + excluded.full_frames,
                        deferred_cycles = deferred_cycles + excluded.deferred_cycles,
                        error_cycles = error_cycles + excluded.error_cycles,
                        last_full_at = COALESCE(excluded.last_full_at, last_full_at)
                """, (area_id, minute, int(full_frame), int(deferred), int(errors), frame_at if full_frame else None))
            if verify_initial and successful and full_frame and not (deferred or errors):
                return self._verify_initial_coverage(area_id, now, observed_ids)
