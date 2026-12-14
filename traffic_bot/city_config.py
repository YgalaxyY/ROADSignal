"""Local resources for the selected supervised city worker."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from traffic_parser.city import CITY_SLUG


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


def share_map_pause(first=KRASNODAR_DATABASE, second=NOVOROSSIYSK_DATABASE):
    """Two monitors on one PC use the same map service. Only share a stop.

    The second supervisor can also guard an already running first worker.
    No Telegram recipients, delivery state or resume actions cross cities.
    """
    if not first.is_file() or not second.is_file():
        return
    with closing(sqlite3.connect(first.resolve().as_uri() + "?mode=rw", uri=True, timeout=.5)) as a, \
            closing(sqlite3.connect(second.resolve().as_uri() + "?mode=rw", uri=True, timeout=.5)) as b:
        query = "SELECT live_restriction FROM telegram_settings WHERE slot=1"
        left, right = (db.execute(query).fetchone() for db in (a, b))
        if not left or not right or bool(left[0]) == bool(right[0]):
            return
        record = json.loads(left[0] or right[0])
        if record.get("other_city"):
            return
        target = b if left[0] else a
        # A confirmed, successful resume clears only this worker's pause.
        # Do not recreate it a second later while the other city is paused.
        # The receipt must survive a restart of either supervisor.
        identity = (record["observed_at"], record["reason"])
        if target.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='map_pause_receipt'").fetchone():
            if target.execute("SELECT observed_at, reason FROM map_pause_receipt WHERE slot=1").fetchone() == identity:
                return
        with target:
            target.execute("BEGIN IMMEDIATE")
            target.execute("CREATE TABLE IF NOT EXISTS map_pause_receipt "
                           "(slot INTEGER PRIMARY KEY, observed_at TEXT, reason TEXT)")
            changed = target.execute("UPDATE telegram_settings SET live_restriction=? "
                                     "WHERE slot=1 AND live_restriction IS NULL AND NOT EXISTS "
                                     "(SELECT 1 FROM map_pause_receipt WHERE slot=1 AND observed_at=? AND reason=?)",
                                     (json.dumps(dict(record, other_city=True), ensure_ascii=False), *identity))
            if changed.rowcount:
                target.execute("INSERT OR REPLACE INTO map_pause_receipt VALUES (1, ?, ?)", identity)
