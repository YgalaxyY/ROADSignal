"""Start the local Telegram application with settings from the environment."""

import argparse
import logging
import os
import sqlite3
from pathlib import Path

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, filters

from experiments.traffic_canvas.core import CycleConfig
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import decode_image
from traffic_parser.live_profile import LiveProfile

from .bot import TelegramHandlers, log_update_error, show_id, telegram_id
from .live import LiveMonitor
from .storage import TelegramStore


SETTING_NAMES = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID", "TELEGRAM_DB_PATH", "TELEGRAM_LIVE_BOUNDS")


def settings(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if separator and key in SETTING_NAMES:
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                values[key] = value
    return {key: os.environ.get(key, values.get(key, "")).strip() for key in SETTING_NAMES}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--identify", action="store_true", help="Ответить на /start своим Telegram ID без меню и рассылки.")
    mode.add_argument("--check-config", action="store_true", help="Проверить локальные настройки без подключения к Telegram.")
    parser.add_argument("--live-profile", type=Path, help="Запустить разрешённый мониторинг вместе с ботом.")
    parser.add_argument("--confirm-live-access", metavar="BASIS", help="Действующее основание для доступа и рассылки.")
    parser.add_argument("--channel", choices=("chrome", "msedge"))
    parser.add_argument("--cycles", type=int, help="Число циклов мониторинга для конечной проверки.")
    parser.add_argument("--quiet-first-pass", action="store_true", help="Сохранить первый полный проход без рассылки.")
    args = parser.parse_args()
    if args.live_profile and args.identify:
        parser.error("--identify предназначен для настройки Telegram.")
    if not args.live_profile and (args.confirm_live_access is not None or args.channel or args.cycles is not None
                                  or args.quiet_first_pass):
        parser.error("Укажите --live-profile для параметров мониторинга.")
    try:
        config = settings(Path(".env"))
    except (OSError, UnicodeError):
        parser.error("Не удалось прочитать .env в UTF-8.")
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
    live_args = None
    if args.live_profile:
        try:
            profile = LiveProfile.load(args.live_profile)
            permit = None if args.check_config else profile.authorize(args.confirm_live_access)
            if live_bounds is None:
                raise ValueError("Укажите согласованные границы TELEGRAM_LIVE_BOUNDS для рассылки.")
            detector = profile.detector_config.detector([decode_image(profile.template.read_bytes())])
            cycles = CycleConfig(args.cycles, profile.min_interval_ms)
            live_args = (profile, permit, detector, cycles)
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
    if args.check_config:
        print("Профиль LIVE и настройки Telegram прочитаны. Сетевых запросов не было."
              if live_args else "Настройки Telegram-демо прочитаны. Сетевых запросов не было.")
        return 0

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    for logger in ("httpx", "httpcore", "telegram"):
        logging.getLogger(logger).setLevel(logging.CRITICAL + 1)
    try:
        builder = Application.builder().token(token).concurrent_updates(False)
        if not args.identify:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            handlers = TelegramHandlers(admin_id, TelegramStore(db_path), live_bounds, live_enabled=live_args is not None)
            if live_args:
                monitor = LiveMonitor(*live_args, handlers, channel=args.channel, quiet_first_pass=args.quiet_first_pass)
                builder.post_init(monitor.start).post_stop(monitor.stop).post_shutdown(monitor.stop)
            else:
                builder.post_init(handlers.recover_pending)
        app = builder.build()
        app.add_error_handler(log_update_error)
        if args.identify:
            app.add_handler(CommandHandler("start", show_id, filters=filters.UpdateType.MESSAGE))
        else:
            handlers.register(app)
        logging.getLogger(__name__).info("telegram_polling mode=%s",
                                         "identify" if args.identify else "live" if live_args else "demo")
        app.run_polling(allowed_updates=(Update.MESSAGE, Update.CALLBACK_QUERY), bootstrap_retries=0)
    except (TelegramError, sqlite3.Error, OSError) as error:
        logging.getLogger(__name__).error("telegram_start_failed error=%s", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
