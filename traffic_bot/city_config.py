"""Local resources for the selected supervised city worker."""

import json
import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from time import time

from traffic_parser.city import CITY_SLUG

from .map_recovery import auto_recovery_at


CAPTURES = Path("captures")
NOVOROSSIYSK = CITY_SLUG == "novorossiysk"
KRASNODAR_DATABASE = CAPTURES / "telegram-live-owner-test.db"
NOVOROSSIYSK_DATABASE = CAPTURES / "telegram-novorossiysk.db"

if NOVOROSSIYSK:
    DATABASE = NOVOROSSIYSK_DATABASE
    STOP_FILE = CAPTURES / "novorossiysk-live.stop"
    BOUNDARY = Path("assets/novorossiysk/boundary.geojson")
    CITY_PROFILES = {12: "traffic_parser/yandex-live.novorossiysk.toml"}
else:
    DATABASE = KRASNODAR_DATABASE
    STOP_FILE = CAPTURES / "city-live.stop"
    BOUNDARY = CAPTURES / "krasnodar-city-boundary.geojson"
    CITY_PROFILES = {11: "traffic_parser/yandex-live.krasnodar.toml", 12: "traffic_parser/yandex-live.krasnodar-z12.toml"}


@contextmanager
def _city_pair(first, second, *, mode):
    # One transaction can recheck both pauses before replacing an older copy.
    # Even the writer must never create a missing city's database.
    with closing(sqlite3.connect(first.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=.25)) as db:
        db.execute("ATTACH DATABASE ? AS peer", (second.resolve().as_uri() + "?mode=" + mode,))
        yield db


def _pauses(db):
    row = db.execute("""
        SELECT a.live_restriction, b.live_restriction
        FROM main.telegram_settings a CROSS JOIN peer.telegram_settings b
        WHERE a.slot=1 AND b.slot=1
    """).fetchone()
    if not row:
        raise ValueError("Отсутствует состояние городского монитора")
    records = [json.loads(value) if value is not None else None for value in row]
    for raw, record in zip(row, records):
        if raw is None:
            continue
        if (not isinstance(record, dict) or not isinstance(record.get("reason"), str)
                or not record["reason"].strip() or not isinstance(record.get("observed_at"), str)
                or datetime.fromisoformat(record["observed_at"]).utcoffset() is None
                or type(record.get("retry_not_before", 0)) not in (int, float)
                or not math.isfinite(record.get("retry_not_before", 0))):
            raise ValueError("Некорректная запись паузы карты")
    return records


def _leader(records):
    # Keep explicit denials outside automatic recovery. For simultaneous
    # recoverable stops the newest original wins, with a stable tie break.
    return max((i for i in (0, 1) if records[i]), default=None, key=lambda i: (
        not records[i].get("other_city"), auto_recovery_at(records[i]) is None,
        datetime.fromisoformat(records[i]["observed_at"])
    ))


def can_probe_map(database: Path, restriction: dict) -> bool:
    """Only the leader may resume until its own verified frame clears its pause."""
    try:
        now = time()
        if restriction.get("retry_not_before", 0) > now:
            return False
        paths = (KRASNODAR_DATABASE.resolve(), NOVOROSSIYSK_DATABASE.resolve())
        path = database.resolve()
        if path not in paths:
            return True  # Independent owner pilot, unrelated to this pair.
        index = paths.index(path)
        if not paths[1 - index].is_file():
            return not restriction.get("other_city")
        with _city_pair(*paths, mode="ro") as db:
            records = _pauses(db)
        return (records[index] == restriction and _leader(records) == index
                and all(not row or row.get("retry_not_before", 0) <= now for row in records))
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
        return False


def share_map_pause(first=KRASNODAR_DATABASE, second=NOVOROSSIYSK_DATABASE):
    """Share the newest stop and longest service deadline, never a successful resume."""
    if not first.is_file() or not second.is_file():
        return
    with _city_pair(first, second, mode="rw") as db:
        records = _pauses(db)
        leader = _leader(records)
        if leader is None or records[leader].get("other_city"):
            return
        source, target = records[leader], records[1 - leader]
        primary, secondary = ("main", "peer") if leader == 0 else ("peer", "main")
        identity = (source["observed_at"], source["reason"])
        deadline = max(source.get("retry_not_before", 0), (target or {}).get("retry_not_before", 0))
        shared = dict(source)
        if deadline:
            shared["retry_not_before"] = deadline
        # Local scheduling/reservation fields belong to the worker that wrote
        # them. Keep an existing copy's attempts only for the same incident.
        if (target and target.get("other_city") and
                (target["observed_at"], target["reason"]) == identity):
            copy = dict(target)
            if deadline:
                copy["retry_not_before"] = deadline
        else:
            copy = dict(shared, other_city=True)
            copy.pop("auto_retry_at", None)
            copy.pop("recovery_attempt", None)
        if shared == source and copy == target:
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            if _pauses(db) != records:
                return  # A newer stop or a completed resume won the race.
            db.execute(f"CREATE TABLE IF NOT EXISTS {secondary}.map_pause_receipt "
                       "(slot INTEGER PRIMARY KEY, observed_at TEXT, reason TEXT)")
            if target is None and db.execute(
                f"SELECT observed_at, reason FROM {secondary}.map_pause_receipt WHERE slot=1"
            ).fetchone() == identity:
                return
            if shared != source:
                db.execute(f"UPDATE {primary}.telegram_settings SET live_restriction=? WHERE slot=1",
                           (json.dumps(shared, ensure_ascii=False),))
            db.execute(f"UPDATE {secondary}.telegram_settings SET live_restriction=? WHERE slot=1",
                       (json.dumps(copy, ensure_ascii=False),))
            db.execute(f"INSERT OR REPLACE INTO {secondary}.map_pause_receipt VALUES (1, ?, ?)", identity)
