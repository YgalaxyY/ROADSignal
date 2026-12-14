"""Run the Windows city monitor continuously and supervise local process faults."""

import argparse
import json
import logging
import math
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic, sleep

from traffic_parser.sector_plan import SECTOR_MODES

from .__main__ import PollingInUse, check_owner_database, polling_lock, settings
from .city_config import (BOUNDARY, CAPTURES, CITY_PROFILES, DATABASE, NOVOROSSIYSK, NOVOROSSIYSK_DATABASE,
                          STOP_FILE, share_map_pause)
from .live import ManagedLiveExit
from .watchdog import GRACE_SECONDS, terminate_worker_tree, worker_watchdog


LOG = logging.getLogger(__name__)
INSTANCE = f"{STOP_FILE.stem}-supervisor"
START_DELAY = 5
MAX_DELAY = 120
STABLE_RUN_SECONDS = 600
FINAL_EXIT_CODES = (ManagedLiveExit.STOPPED, 2, ManagedLiveExit.RESTRICTED, ManagedLiveExit.IN_USE, 130, 0xC000013A)
# Internal outcome, distinct from all process exit codes. A replacement must
# see the durable pause both in the supervisor and in the child before startup.
RETRY_PAUSED_WORKER = "retry_paused_worker"


@dataclass(frozen=True)
class Supervisor:
    database: Path
    stop_file: Path
    instance: str

    @property
    def log_file(self):
        return self.stop_file.with_name(f"{self.stop_file.stem}-supervisor.log")


def pilot_supervisor(database):
    # The worker separately locks the Telegram token, including across different databases.
    identity = sha256(os.fsencode(os.path.normcase(database))).hexdigest()
    stop_file = database.with_name(f"{database.name}.owner-pilot.stop")
    return Supervisor(database, stop_file, f"owner-pilot-live-{identity}")


CITY = Supervisor(DATABASE, STOP_FILE, INSTANCE)


def saved_restriction(database=DATABASE):
    """Return None on unknown state. Only an explicit SQL NULL means no pause."""
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
            row = db.execute("SELECT live_restriction FROM telegram_settings WHERE slot = 1").fetchone()
        if row is None:
            return None
        if row[0] is None:
            return False
        record = json.loads(row[0])
        if not isinstance(record, dict) or not isinstance(record.get("reason"), str) or not record["reason"].strip():
            return None
        observed = datetime.fromisoformat(record["observed_at"])
        deadline = record.get("retry_not_before", 0)
        if observed.utcoffset() is None or type(deadline) not in (int, float) or not math.isfinite(deadline):
            return None
        return True
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as error:
        if isinstance(error, sqlite3.OperationalError) and (
                getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                or str(error) in ("database is locked", "database table is locked", "database is busy")):
            raise
        LOG.error("supervisor_pause_read_failed error=%s", type(error).__name__)
        return None


def _read_pause(supervisor, *, initial_start=False):
    if initial_start:
        # Leave first-time setup and owner validation to the ordinary CLI.
        # File loss during recovery is never equivalent to that initial launch.
        try:
            supervisor.database.stat()
        except FileNotFoundError:
            return False
        except OSError:
            return None
    waiting = False
    while not supervisor.stop_file.exists():
        try:
            return saved_restriction(supervisor.database)
        except sqlite3.OperationalError:
            if not waiting:
                LOG.warning("База занята. Ожидаю локальной проверки паузы перед запуском.")
                waiting = True
            sleep(1)
    return None


def worker_command(*, owner_only=False, overview_zoom=11, north_sector=False, sectors=None, stop_file=STOP_FILE):
    command = [
        sys.executable, "-m", "traffic_bot", "--quiet-first-pass",
        "--require-complete-live-alerts", "--live-profile", CITY_PROFILES[overview_zoom],
        "--live-boundary", str(BOUNDARY), "--channel", "chrome", "--headed",
        "--managed-stop-file", str(stop_file),
    ]
    if owner_only:
        command.append("--owner-only")
    if north_sector:
        command.append("--north-sector")
    if sectors:
        command.extend(("--sectors", sectors))
    return command


def stop_monitor(stop_file):
    stop_file.touch()
    LOG.info("Запрошена штатная остановка LIVE · %s", stop_file.name)


def run_worker(command, stop_file=STOP_FILE, *, require_pause=False):
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    manual = forced = False
    deadline = None
    with worker_watchdog(require_pause=require_pause) as (watchdog, env), subprocess.Popen(
            command, creationflags=flags, start_new_session=os.name != "nt", env=env) as worker:
        LOG.info("watchdog_started pid=%d stop=%s", worker.pid, stop_file.name)
        while True:
            try:
                try:
                    result = worker.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if NOVOROSSIYSK:
                        try:
                            share_map_pause()
                        except (OSError, sqlite3.Error, ValueError) as error:
                            LOG.warning("map_pause_sync_failed error=%s", type(error).__name__)
                    now = monotonic()
                    manual = manual or stop_file.exists()
                    if not manual and not watchdog.restart_requested:
                        # A pause or confirmed resume invalidates the old stall deadline.
                        deadline = None
                    if deadline is None and (manual or watchdog.stalled(now)):
                        deadline = now + GRACE_SECONDS
                    if deadline is not None and now >= deadline and (manual or watchdog.restart_requested):
                        # Never start a replacement until wait() reaps this exact worker.
                        forced = terminate_worker_tree(worker) or forced
                        deadline = monotonic() + GRACE_SECONDS
                    continue
                if manual or stop_file.exists():
                    return ManagedLiveExit.STOPPED
                if watchdog.paused and (result not in FINAL_EXIT_CODES or (
                        result == ManagedLiveExit.RESTRICTED and watchdog.restart_requested)):
                    # The cooperative watcher preserves RESTRICTED on a paused
                    # heartbeat timeout. Explicit terminal errors still win.
                    return RETRY_PAUSED_WORKER
                if result in FINAL_EXIT_CODES:
                    return result
                return ManagedLiveExit.RETRY if forced else result
            except KeyboardInterrupt:
                manual = True
                stop_monitor(stop_file)


def supervise(resume_live, *, owner_only=False, overview_zoom=11, north_sector=False, sectors=None, supervisor=CITY):
    stop_file = supervisor.stop_file
    stop_file.unlink(missing_ok=True)
    delay = START_DELAY
    require_pause = False
    initial_start = not resume_live
    command = worker_command(owner_only=owner_only, overview_zoom=overview_zoom, north_sector=north_sector,
                             sectors=sectors, stop_file=stop_file)
    while not stop_file.exists():
        paused = _read_pause(supervisor, initial_start=initial_start)
        initial_start = False
        if stop_file.exists():
            return ManagedLiveExit.STOPPED
        if paused is None:
            LOG.error("Состояние паузы неизвестно. Запуск LIVE отменён.")
            return 2
        if require_pause and not paused:
            LOG.error("Запись паузы отсутствует. Автоматический запуск LIVE отменён.")
            return ManagedLiveExit.RESTRICTED
        if not resume_live and paused:
            LOG.info("Запуск Telegram при сохранённой паузе источника LIVE")
        arguments = [*command, "--resume-live"] if resume_live else command
        require_pause = paused and not resume_live
        resume_live = False
        if stop_file.exists():
            return ManagedLiveExit.STOPPED
        started = monotonic()
        result = run_worker(arguments, stop_file, require_pause=require_pause)
        if stop_file.exists():
            return ManagedLiveExit.STOPPED
        if result in FINAL_EXIT_CODES:
            LOG.info("Процесс LIVE завершён · код %s", result)
            return result
        # A browser may have stopped before its pause could be persisted.
        # Never turn such a stop into an ordinary full-monitor restart.
        paused = _read_pause(supervisor)
        if stop_file.exists():
            return ManagedLiveExit.STOPPED
        if paused is None:
            LOG.error("Состояние паузы неизвестно. Перезапуск LIVE отменён.")
            return 2
        if result == RETRY_PAUSED_WORKER and not paused:
            LOG.error("Worker приостановил карту без подтверждённой записи паузы. Перезапуск отменён.")
            return ManagedLiveExit.RESTRICTED
        require_pause = paused
        if monotonic() - started >= STABLE_RUN_SECONDS:
            delay = START_DELAY
        LOG.warning("LIVE завершился с кодом %s. Повтор через %s с", result, delay)
        deadline = monotonic() + delay
        while (remaining := deadline - monotonic()) > 0 and not stop_file.exists():
            sleep(min(remaining, 1))
        delay = min(delay * 2, MAX_DELAY)
    return ManagedLiveExit.STOPPED


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-config", action="store_true")
    mode.add_argument("--resume-live", action="store_true")
    mode.add_argument("--stop", action="store_true")
    parser.add_argument("--overview-zoom", type=int, choices=tuple(CITY_PROFILES),
                        help="масштаб обзора. Без параметров городской запуск использует z12 и три участка")
    views = parser.add_mutually_exclusive_group()
    views.add_argument("--north-sector", action="store_true", help="Отдельный северный участок на z15.")
    views.add_argument("--sectors", choices=SECTOR_MODES,
                       help="К обзору z12 добавить центр z15 (center), также запад и восток z13 (districts) "
                            "или все эти участки с севером z15 и югом z14 (six).")
    audience = parser.add_mutually_exclusive_group()
    audience.add_argument("--owner-pilot-db", type=Path, metavar="PATH",
                          help="Использовать существующую отдельную базу пилота владельца.")
    audience.add_argument("--owner-only", action="store_true", help="Открыть бот только в чате владельца.")
    audience.add_argument("--subscribers", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stop and (args.owner_only or args.subscribers or args.overview_zoom or args.north_sector or args.sectors):
        parser.error("Для остановки используйте --stop, а для отдельного пилота добавьте --owner-pilot-db PATH.")
    supervisor = CITY
    owner_only = args.owner_only or args.owner_pilot_db is not None
    if NOVOROSSIYSK:
        if args.north_sector or args.sectors or args.owner_pilot_db:
            parser.error("Новороссийск использует отдельную городскую базу и обзор z12 без участков Краснодара.")
        args.overview_zoom = 12
    elif args.overview_zoom is None:
        if not owner_only and not args.north_sector and not args.stop:
            args.sectors = args.sectors or "districts"
        args.overview_zoom = 12 if args.sectors else 11
    if args.sectors and args.overview_zoom != 12:
        parser.error("Для --sectors укажите --overview-zoom 12.")
    if args.owner_pilot_db is not None:
        database = args.owner_pilot_db.resolve()
        if database in (DATABASE.resolve(), NOVOROSSIYSK_DATABASE.resolve()):
            parser.error("Для --owner-pilot-db укажите отдельную базу пилота.")
        supervisor = pilot_supervisor(database)
    os.environ["TELEGRAM_DB_PATH"] = str(supervisor.database)
    if not NOVOROSSIYSK:
        os.environ["TELEGRAM_LIVE_BOUNDS"] = "38.76,44.96,39.16,45.19"
    if args.owner_pilot_db is not None and not args.stop:
        try:
            check_owner_database(supervisor.database, int(settings(Path(".env"))["TELEGRAM_ADMIN_ID"]))
        except (OSError, sqlite3.Error, ValueError):
            parser.error("Для --owner-pilot-db нужна существующая база с единственным активным получателем-владельцем.")
    if args.check_config:
        return subprocess.call([*worker_command(owner_only=owner_only, overview_zoom=args.overview_zoom,
                                                north_sector=args.north_sector, sectors=args.sectors,
                                                stop_file=supervisor.stop_file),
                                "--check-config"])

    CAPTURES.mkdir(exist_ok=True)
    log = RotatingFileHandler(supervisor.log_file, maxBytes=512 * 1024, backupCount=1,
                              encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), log])
    try:
        if args.stop:
            stop_monitor(supervisor.stop_file)
            return ManagedLiveExit.STOPPED
        with polling_lock(supervisor.instance):
            LOG.info("Аудитория LIVE · %s", "чат владельца" if owner_only else "активные получатели")
            return supervise(args.resume_live, owner_only=owner_only, overview_zoom=args.overview_zoom,
                             north_sector=args.north_sector, sectors=args.sectors, supervisor=supervisor)
    except PollingInUse:
        LOG.info("Этот экземпляр монитора LIVE уже запущен")
        return ManagedLiveExit.IN_USE
    except KeyboardInterrupt:
        return ManagedLiveExit.STOPPED
    except (OSError, sqlite3.Error) as error:
        LOG.error("Ошибка управления монитором LIVE · %s", type(error).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
