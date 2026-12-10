"""Initialize a fresh owner database before systemd starts the LIVE worker."""

import os
import sqlite3
import sys
from pathlib import Path

from traffic_bot.__main__ import check_owner_database, managed_live_basis, settings, telegram_id
from traffic_bot.storage import TelegramStore
from traffic_parser.live_profile import LiveProfile


def main():
    config = settings(Path(".env"))
    admin_id = telegram_id(config["TELEGRAM_ADMIN_ID"])
    bot_id, _, secret = config["TELEGRAM_BOT_TOKEN"].partition(":")
    if not bot_id.isascii() or not bot_id.isdecimal() or not secret or any(char.isspace() for char in secret):
        raise ValueError("Укажите токен бота в TELEGRAM_BOT_TOKEN.")
    profile = LiveProfile.load(Path("traffic_parser/yandex-live.krasnodar.toml"))
    profile.authorize(managed_live_basis(os.environ.get("ROADSIGNAL_LIVE_BASIS")))
    database = Path(config["TELEGRAM_DB_PATH"])
    if database.parent != Path("/var/lib/roadsignal"):
        raise ValueError("TELEGRAM_DB_PATH должен указывать на файл в /var/lib/roadsignal.")
    parser_database = database.with_name(f"{database.stem}-live-parser.db")
    if not database.exists():
        if parser_database.exists():
            raise ValueError("Найдена история парсера без базы доставок. Восстановите обе базы из одной копии.")
        TelegramStore(database).add(admin_id)
    check_owner_database(database, admin_id, allow_other_recipients=True)


def cli():
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(cli())
