"""Start the local Telegram application with settings from the environment."""

import argparse
import asyncio
import logging
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telegram import Bot, Update
from telegram.error import Conflict, InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, MessageHandler, filters

from experiments.traffic_canvas.core import CycleConfig
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import decode_image
from traffic_parser.city_boundary import CityBoundary
from traffic_parser.city import CITY_NAME, CITY_SLUG
from traffic_parser.live_profile import LiveProfile
from traffic_parser.osm_roads import OsmRoads
from traffic_parser.sector_plan import SECTOR_MODES, sector_profiles

from .bot import TelegramHandlers, log_update_error, show_id, telegram_id
from .city_config import BOUNDARY, DATABASE, NOVOROSSIYSK, NOVOROSSIYSK_DATABASE, STOP_FILE, share_map_pause
from .live import PHOTO_PILOT_CYCLES, LiveBrowserStartupError, LiveMonitor, ManagedLiveExit
from .managed_runtime import run_managed
from .telegram_transport import configure_telegram, direct_enabled
from .publication_monitor import PublicationMonitor
from .publications import load_sources
from .storage import TelegramStore


SETTING_NAMES = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID", "TELEGRAM_DB_PATH", "TELEGRAM_LIVE_BOUNDS")
PUBLICATION_DB_PATH = Path("captures/telegram-publications-owner-test.db")


def check_owner_database(path: Path, admin_id: int, *, allow_other_recipients=False):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if allow_other_recipients:
            recipient = db.execute("SELECT active FROM telegram_recipients WHERE chat_id = ?", (admin_id,)).fetchone()
            if recipient != (1,):
                raise ValueError("В городской базе должна быть активная запись владельца.")
            return
        recipients = db.execute("SELECT chat_id, active FROM telegram_recipients LIMIT 2").fetchall()
    if recipients != [(admin_id, 1)]:
        raise ValueError("База пилота должна содержать только активного получателя-владельца.")


class PollingInUse(Exception):
    pass


@contextmanager
def polling_lock(bot_id: str):
    if os.name != "nt":
        yield
        return
    import msvcrt

    path = Path(tempfile.gettempdir()) / f"roadsignal-polling-{bot_id}.lock"
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise PollingInUse from error
        yield


def settings(path: Path, *, inherit=True) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if separator and key in SETTING_NAMES:
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                values[key] = value
    environment = os.environ if inherit else {}
    return {key: environment.get(key, values.get(key, "")).strip() for key in SETTING_NAMES}


def novorossiysk_settings(config, local_app_data):
    if not local_app_data or not Path(local_app_data).is_absolute():
        raise ValueError("Не задан каталог LOCALAPPDATA.")
    path = Path(local_app_data) / "ROADSignal" / "novorossiysk.env"
    token = settings(path, inherit=False)["TELEGRAM_BOT_TOKEN"]
    if not token or token.partition(":")[0] == config["TELEGRAM_BOT_TOKEN"].partition(":")[0]:
        raise ValueError("В novorossiysk.env нужен токен отдельного бота Новороссийска.")
    return dict(config, TELEGRAM_BOT_TOKEN=token, TELEGRAM_DB_PATH=str(NOVOROSSIYSK_DATABASE),
                TELEGRAM_LIVE_BOUNDS="")


async def scan_publications(token, monitor, *, once):
    async def deliver():
        if not monitor.handlers.store.counts().get("pending"):
            return 0, 0
        try:
            async with Bot(token) as bot:
                return await monitor.handlers.delivery.send(bot)
        except TelegramError as error:
            logging.getLogger(__name__).warning("publication_telegram_unavailable error=%s", type(error).__name__)
            return 0, 1

    if once:
        return await monitor.run_once(deliver)
    logging.getLogger(__name__).info("publication_monitor_started mode=rss")
    await monitor.loop(deliver)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--identify", action="store_true", help="Ответить на /start своим Telegram ID без меню и рассылки.")
    mode.add_argument("--check-config", action="store_true", help="Проверить локальные настройки без подключения к Telegram.")
    parser.add_argument("--live-profile", type=Path, help="Запустить мониторинг Яндекс Карт вместе с ботом.")
    parser.add_argument("--live-boundary", type=Path, help="Ограничить отправку ДТП полигоном города GeoJSON.")
    views = parser.add_mutually_exclusive_group()
    views.add_argument("--north-sector", action="store_true", help="Добавить проверенный северный вид z15.")
    views.add_argument("--sectors", choices=SECTOR_MODES,
                       help="Центр, центр с западом и востоком или шесть видов с севером и югом.")
    parser.add_argument("--resume-live", action="store_true", help="Возобновить чтение после сохранённой паузы.")
    parser.add_argument("--channel", choices=("chrome", "msedge", "chromium"))
    parser.add_argument("--headed", action="store_true", help="Запустить браузер LIVE с видимым окном.")
    parser.add_argument("--cycles", type=int, help="Число циклов мониторинга для конечной проверки.")
    parser.add_argument("--managed-stop-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--single-event-pilot", action="store_true",
                        help="Один вид, одна доставка владельцу и проверка повтора метки.")
    parser.add_argument("--quiet-first-pass", action="store_true", help="Сохранить первый полный проход без рассылки.")
    parser.add_argument("--require-complete-live-alerts", action="store_true",
                        help="Для полной карточки LIVE-ДТП требовать проверенную точку и снимок.")
    parser.add_argument("--owner-only", action="store_true", help="Ограничить доступ и рассылку чатом владельца.")
    parser.add_argument("--publication-config", type=Path, help="Читать дополнительные источники только для владельца.")
    parser.add_argument("--publication-once", action="store_true", help="Проверить RSS одним проходом без polling.")
    args = parser.parse_args()
    if args.publication_config is not None and (args.identify or args.live_profile):
        parser.error("Пилот дополнительных источников запускается отдельно от Яндекс Карт и настройки бота.")
    if args.publication_once and args.publication_config is None:
        parser.error("Укажите --publication-config для однократного чтения RSS.")
    if args.live_profile and args.identify:
        parser.error("--identify предназначен для настройки Telegram.")
    if (args.north_sector or args.sectors) and not (args.managed_stop_file and args.live_profile
                                                  and args.live_boundary and args.require_complete_live_alerts):
        parser.error("Участки требуют управляемого городского запуска с границей Краснодара.")
    if args.managed_stop_file is not None and (not args.live_profile or args.single_event_pilot or args.cycles is not None):
        parser.error("Управляемый запуск предназначен для непрерывного LIVE-мониторинга.")
    if args.single_event_pilot:
        if not args.live_profile or args.quiet_first_pass:
            parser.error("Для --single-event-pilot нужен профиль LIVE с отправкой на первом проходе.")
        args.owner_only = True
    if not args.live_profile and (args.live_boundary is not None or args.resume_live or args.channel
                                  or args.headed or args.cycles is not None
                                  or args.quiet_first_pass or args.require_complete_live_alerts
                                  or (args.owner_only and args.publication_config is None)):
        parser.error("Укажите --live-profile для параметров мониторинга.")
    if args.publication_config is not None:
        args.owner_only = True
    try:
        config = settings(Path(".env"))
        if NOVOROSSIYSK:
            if (args.managed_stop_file != STOP_FILE or args.live_boundary != BOUNDARY
                    or args.north_sector or args.sectors or not args.require_complete_live_alerts):
                parser.error("Используйте start_novorossiysk_live.cmd для отдельного запуска города.")
            config = novorossiysk_settings(config, os.environ.get("LOCALAPPDATA"))
    except (OSError, UnicodeError):
        parser.error("Не удалось прочитать файл настроек бота в UTF-8.")
    except ValueError as error:
        parser.error(str(error))
    token = config["TELEGRAM_BOT_TOKEN"]
    if not token:
        parser.error("Укажите TELEGRAM_BOT_TOKEN в .env или переменной окружения.")
    bot_id, _, token_secret = token.partition(":")
    if not bot_id.isascii() or not bot_id.isdecimal() or not token_secret or any(char.isspace() for char in token):
        parser.error("Проверьте формат TELEGRAM_BOT_TOKEN из BotFather.")
    if not args.identify:
        try:
            admin_id = telegram_id(config["TELEGRAM_ADMIN_ID"])
        except ValueError:
            parser.error("Укажите положительный TELEGRAM_ADMIN_ID.")
    live_bounds = None
    if not args.identify and config["TELEGRAM_LIVE_BOUNDS"]:
        try:
            live_bounds = Bounds(*map(float, config["TELEGRAM_LIVE_BOUNDS"].split(",")))
        except (TypeError, ValueError):
            parser.error("TELEGRAM_LIVE_BOUNDS принимает границы west,south,east,north через запятую.")
    db_path = Path(config["TELEGRAM_DB_PATH"] or "telegram-demo.db")
    if not NOVOROSSIYSK and db_path.resolve() == NOVOROSSIYSK_DATABASE.resolve():
        parser.error("База Новороссийска зарезервирована для отдельного бота.")
    first_city_start = NOVOROSSIYSK and not db_path.exists()
    publications = None
    if args.publication_config is not None:
        db_path = PUBLICATION_DB_PATH
        try:
            feeds, channels = load_sources(args.publication_config)
            publications = feeds, channels
            if db_path.exists():
                check_owner_database(db_path, admin_id)
            if not args.check_config and not (feeds or channels):
                raise ValueError("В конфигурации нет активных источников.")
            if args.publication_once and not feeds:
                raise ValueError("Для однократного прохода включите хотя бы одну ленту RSS.")
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
            parser.error(str(error))
    live_args = None
    live_boundary = None
    roads = None
    route_refs = None
    sector_profile = None
    managed_live = args.managed_stop_file is not None
    if args.live_profile:
        try:
            if args.owner_only or managed_live:
                if not config["TELEGRAM_DB_PATH"]:
                    raise ValueError("Укажите подготовленную базу LIVE в TELEGRAM_DB_PATH.")
                if not first_city_start:
                    check_owner_database(db_path, admin_id, allow_other_recipients=managed_live)
            profile = LiveProfile.load(args.live_profile)
            if NOVOROSSIYSK:
                live_bounds = profile.overview
            if args.sectors:
                sector_profile = sector_profiles(profile, args.sectors)
            if args.north_sector:
                sector_profile = LiveProfile.load(Path("traffic_parser/yandex-live.krasnodar-north.toml"))
                city, sector = profile.overview, sector_profile.overview
                if (city is None or sector is None or profile.url != sector_profile.url
                        or not (city.west <= sector.west < sector.east <= city.east
                                and city.south <= sector.south < sector.north <= city.north)
                        or sector_profile.min_interval_ms != profile.min_interval_ms):
                    raise ValueError("Северный сектор должен лежать внутри городского обзора с общим профилем доступа.")
            if args.require_complete_live_alerts and (args.single_event_pilot or not profile.attach_map_preview):
                raise ValueError("Для полных LIVE-уведомлений нужен профиль со снимками вне разового пилота.")
            if profile.osm_roads is not None:
                roads = OsmRoads.load(profile.osm_roads)
                refs_path = Path("assets") / CITY_SLUG / "road-refs.json"
                if refs_path.is_file():
                    route_refs = OsmRoads.load(refs_path)
            if args.single_event_pilot and (profile.grid is not None or profile.refresh != "in_place"):
                raise ValueError("Для --single-event-pilot задайте один вид без сетки с refresh = 'in_place'.")
            if args.single_event_pilot:
                if profile.attach_map_preview:
                    if args.cycles is not None and not 2 <= args.cycles <= PHOTO_PILOT_CYCLES:
                        raise ValueError(f"Для фото-пилота задайте от 2 до {PHOTO_PILOT_CYCLES} циклов.")
                    args.cycles = args.cycles or PHOTO_PILOT_CYCLES
                elif args.cycles not in (None, 2):
                    raise ValueError("Для текстового пилота нужны два цикла.")
                else:
                    args.cycles = 2
            permit = None if args.check_config else profile.authorize()
            if live_bounds is None:
                raise ValueError("Укажите границы TELEGRAM_LIVE_BOUNDS для рассылки.")
            if args.live_boundary is not None:
                live_boundary = CityBoundary.load(args.live_boundary)
                extent = live_boundary.bounds
                if not (live_bounds.west <= extent.west < extent.east <= live_bounds.east and
                        live_bounds.south <= extent.south < extent.north <= live_bounds.north):
                    raise ValueError("Контур города должен целиком лежать в TELEGRAM_LIVE_BOUNDS.")
            template = decode_image(profile.template.read_bytes())
            detail_detector = profile.detector_config.detector([template])
            detector = (profile.overview_detector_config.detector([template])
                        if profile.overview is not None else detail_detector)
            cycles = CycleConfig(args.cycles, profile.frame_interval_ms)
            live_args = (profile, permit, detector, cycles)
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        except sqlite3.Error:
            parser.error("Не удалось прочитать существующую базу получателей LIVE.")
    if args.check_config:
        if managed_live:
            print(f"Город · {CITY_NAME} · {db_path}")
            print("Telegram · " + ("напрямую" if direct_enabled() else "системный маршрут"))
        if args.sectors:
            for name, view in sector_profile.items():
                print(f"{name} · z{view.camera.zoom} · {view.overview} · {view.overview_viewport}")
        elif sector_profile is not None:
            print("Включён дополнительный обзор у 3-й Трудовой, масштаб 15.")
        if publications is not None:
            print(f"Дополнительные источники: RSS {len(feeds)}, Telegram {len(channels)}. Сетевых запросов не было.")
        else:
            print("Профиль LIVE и настройки Telegram прочитаны. Сетевых запросов не было."
                  if live_args else "Настройки Telegram прочитаны. Сетевых запросов не было.")
        return 0

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    for logger in ("httpx", "httpcore", "telegram"):
        logging.getLogger(logger).setLevel(logging.CRITICAL + 1)
    try:
        with polling_lock(bot_id), ExitStack() as cleanup:
            if args.owner_only or managed_live:
                db_path.parent.mkdir(parents=True, exist_ok=True)
                # Keep the morning's frames and Telegram receipts available for a same-day incident review.
                log = RotatingFileHandler(db_path.with_suffix(".log"), maxBytes=4 * 1024 * 1024,
                                          backupCount=11, encoding="utf-8")
                log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
                logging.getLogger().addHandler(log)
                cleanup.callback(log.close)
                cleanup.callback(logging.getLogger().removeHandler, log)
            builder = Application.builder().token(token).concurrent_updates(False)
            if managed_live:
                configure_telegram(builder)
            if not args.identify:
                db_path.parent.mkdir(parents=True, exist_ok=True)
                create_publication_owner = publications is not None and not db_path.exists()
                store = TelegramStore(db_path, roads=roads, route_refs=route_refs)
                if create_publication_owner or first_city_start:
                    store.add(admin_id, only_new=True)
                if managed_live and db_path.resolve() == DATABASE.resolve():
                    share_map_pause()
                handlers = TelegramHandlers(admin_id, store, live_bounds, live_enabled=live_args is not None,
                                            owner_only=args.owner_only, publications_enabled=publications is not None,
                                            attach_map_preview=live_args is not None and live_args[0].attach_map_preview,
                                            require_complete_live_alerts=args.require_complete_live_alerts,
                                            live_boundary=live_boundary)
                if live_args:
                    monitor = LiveMonitor(*live_args, handlers, channel=args.channel, headed=args.headed,
                                          quiet_first_pass=args.quiet_first_pass,
                                          single_event_pilot=args.single_event_pilot, resume_live=args.resume_live,
                                          detail_detector=detail_detector, sector_profile=sector_profile)
                    start_live = monitor.start
                    if args.managed_stop_file is not None:
                        start_live = partial(monitor.start_managed, stop_file=args.managed_stop_file)
                    builder.post_init(start_live).post_stop(monitor.stop).post_shutdown(monitor.stop)
                elif publications is not None:
                    monitor = PublicationMonitor(feeds, channels, handlers)
                    if args.publication_once or not channels:
                        return asyncio.run(scan_publications(token, monitor, once=args.publication_once))
                    builder.post_init(monitor.start).post_stop(monitor.stop).post_shutdown(monitor.stop)
                else:
                    builder.post_init(handlers.recover_pending)
            app = builder.build()
            error_handler = partial(log_update_error, recipient_id=admin_id) if args.owner_only else log_update_error
            app.add_error_handler(error_handler)
            if args.identify:
                app.add_handler(CommandHandler("start", show_id, filters=filters.UpdateType.MESSAGE))
            else:
                handlers.register(app)
            updates = (Update.MESSAGE, Update.CALLBACK_QUERY)
            if publications is not None and channels:
                app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, monitor.channel_post), group=-2)
                updates += (Update.CHANNEL_POST,)
            if args.single_event_pilot:
                return asyncio.run(monitor.run_pilot(app))
            logging.getLogger(__name__).info("telegram_polling mode=%s",
                                             "identify" if args.identify else "live" if live_args
                                             else "publications" if publications is not None else "offline")
            try:
                if managed_live and monitor.complete_alerts and monitor.profile.overview is not None:
                    asyncio.run(run_managed(app, monitor, args.managed_stop_file, updates))
                else:
                    app.run_polling(allowed_updates=updates, bootstrap_retries=0)
            except Exception as error:
                # The outer handlers run after the pilot log has been detached.
                # Keep only exception types here. URLs may include the bot token.
                logging.getLogger(__name__).error(
                    "telegram_polling_failed error=%s cause=%s", type(error).__name__,
                    type(error.__cause__).__name__ if error.__cause__ else "-",
                )
                raise
            if args.managed_stop_file is not None:
                return monitor.managed_exit
    except LiveBrowserStartupError:
        logging.getLogger(__name__).error("Chromium не запустился. Служба завершится с кодом 1.")
        return 1
    except PollingInUse:
        logging.getLogger(__name__).error("Локальный экземпляр этого бота уже опрашивает Telegram.")
        return ManagedLiveExit.IN_USE if args.managed_stop_file is not None else 1
    except KeyboardInterrupt:
        return 130
    except (Conflict, InvalidToken) as error:
        logging.getLogger(__name__).error("telegram_start_failed error=%s", type(error).__name__)
        if args.managed_stop_file is not None:
            return ManagedLiveExit.IN_USE if isinstance(error, Conflict) else 2
        return 1
    except (TelegramError, sqlite3.Error, OSError) as error:
        logging.getLogger(__name__).error("telegram_start_failed error=%s", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
