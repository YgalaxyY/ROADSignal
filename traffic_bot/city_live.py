"""Run the Windows city monitor continuously and supervise local process faults."""

import argparse
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic, sleep

from .__main__ import PollingInUse, polling_lock
from .live import ManagedLiveExit


LOG = logging.getLogger(__name__)
CAPTURES = Path("captures")
DATABASE = CAPTURES / "telegram-live-owner-test.db"
STOP_FILE = CAPTURES / "city-live.stop"
INSTANCE = "city-live-supervisor"
CITY_PROFILES = {11: "traffic_parser/yandex-live.krasnodar.toml", 12: "traffic_parser/yandex-live.krasnodar-z12.toml"}
START_DELAY = 30
MAX_DELAY = 300
STABLE_RUN_SECONDS = 600
FINAL_EXIT_CODES = (ManagedLiveExit.STOPPED, 2, ManagedLiveExit.RESTRICTED, ManagedLiveExit.IN_USE, 130, 0xC000013A)


def saved_restriction():
    if not DATABASE.is_file():
        return False
    with closing(sqlite3.connect(DATABASE.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        columns = {field[1] for field in db.execute("PRAGMA table_info(telegram_settings)")}
        if "live_restriction" not in columns:
            return False
        row = db.execute("SELECT live_restriction FROM telegram_settings WHERE slot = 1").fetchone()
        return row is not None and row[0] is not None


def worker_command(*, owner_only=False, overview_zoom=11):
    command = [
        sys.executable, "-m", "traffic_bot", "--quiet-first-pass",
        "--require-complete-live-alerts", "--live-profile", CITY_PROFILES[overview_zoom],
        "--live-boundary", str(CAPTURES / "krasnodar-city-boundary.geojson"), "--channel", "chrome", "--headed",
        "--managed-stop-file", str(STOP_FILE),
    ]
    if owner_only:
        command.append("--owner-only")
    return command


def stop_city():
    STOP_FILE.touch()
    LOG.info("Запрошена штатная остановка городского монитора")


def run_worker(command):
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with subprocess.Popen(command, creationflags=flags) as worker:
        while True:
            try:
                return worker.wait(timeout=1)
            except subprocess.TimeoutExpired:
                continue
            except KeyboardInterrupt:
                STOP_FILE.touch()
                LOG.info("Запрошена штатная остановка городского монитора")


def supervise(resume_live, *, owner_only=False, overview_zoom=11):
    STOP_FILE.unlink(missing_ok=True)
    delay = START_DELAY
    command = worker_command(owner_only=owner_only, overview_zoom=overview_zoom)
    while not STOP_FILE.exists():
        if not resume_live and saved_restriction():
            LOG.info("Запуск Telegram при сохранённой паузе источника LIVE")
        arguments = [*command, "--resume-live"] if resume_live else command
        resume_live = False
        started = monotonic()
        result = run_worker(arguments)
        if result in FINAL_EXIT_CODES or STOP_FILE.exists():
            return result
        if monotonic() - started >= STABLE_RUN_SECONDS:
            delay = START_DELAY
        LOG.warning("LIVE завершился с кодом %s. Повтор через %s с", result, delay)
        deadline = monotonic() + delay
        while (remaining := deadline - monotonic()) > 0 and not STOP_FILE.exists():
            sleep(min(remaining, 1))
        delay = min(delay * 2, MAX_DELAY)
    return ManagedLiveExit.STOPPED


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-config", action="store_true")
    mode.add_argument("--resume-live", action="store_true")
    mode.add_argument("--stop", action="store_true")
    parser.add_argument("--overview-zoom", type=int, choices=tuple(CITY_PROFILES), default=11,
                        help="масштаб городского обзора карты")
    audience = parser.add_mutually_exclusive_group()
    audience.add_argument("--owner-only", action="store_true", help="Открыть бот только в чате владельца.")
    audience.add_argument("--subscribers", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stop and (args.owner_only or args.subscribers or args.overview_zoom != 11):
        parser.error("Для остановки достаточно --stop.")
    os.environ.update(TELEGRAM_DB_PATH=str(DATABASE), TELEGRAM_LIVE_BOUNDS="38.76,44.96,39.16,45.19")
    if args.check_config:
        return subprocess.call([*worker_command(owner_only=args.owner_only, overview_zoom=args.overview_zoom),
                                "--check-config"])

    CAPTURES.mkdir(exist_ok=True)
    log = RotatingFileHandler(CAPTURES / "city-live-supervisor.log", maxBytes=512 * 1024, backupCount=1,
                              encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), log])
    try:
        if args.stop:
            stop_city()
            return ManagedLiveExit.STOPPED
        with polling_lock(INSTANCE):
            LOG.info("Аудитория LIVE · %s", "чат владельца" if args.owner_only else "активные получатели")
            return supervise(args.resume_live, owner_only=args.owner_only, overview_zoom=args.overview_zoom)
    except PollingInUse:
        LOG.info("Городской монитор уже запущен")
        return ManagedLiveExit.IN_USE
    except KeyboardInterrupt:
        return ManagedLiveExit.STOPPED
    except (OSError, sqlite3.Error) as error:
        LOG.error("Ошибка управления городским монитором · %s", type(error).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
