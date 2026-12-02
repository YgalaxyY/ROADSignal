"""Run the existing synchronous map parser alongside the Telegram bot."""

import asyncio
import logging
import sqlite3
from threading import Event

from playwright.sync_api import Error as PlaywrightError
from telegram.error import TelegramError

from experiments.traffic_canvas.core import SourceHalted
from traffic_parser.__main__ import run
from traffic_parser.browser import open_controller
from traffic_parser.yandex import YandexMapAdapter, YandexMapsSource


LOG = logging.getLogger(__name__)


class LiveMonitor:
    def __init__(self, profile, permit, detector, cycle_config, handlers, *, channel=None, quiet_first_pass=False):
        self.profile = profile
        self.permit = permit
        self.detector = detector
        self.cycle_config = cycle_config
        self.handlers = handlers
        self.channel = channel
        self.quiet_first_pass = quiet_first_pass
        self.stop_event = Event()
        self.task = None

    async def start(self, application):
        await self.handlers.recover_pending(application)
        loop = asyncio.get_running_loop()
        self.task = asyncio.create_task(asyncio.to_thread(self.scan, application.bot, loop))

    async def stop(self, _application):
        self.stop_event.set()
        if self.task is not None:
            await self.task

    async def notify_admin(self, bot, text):
        try:
            await bot.send_message(chat_id=self.handlers.admin_id, text=text)
        except TelegramError as error:
            LOG.warning("admin_diagnostic_failed error=%s", type(error).__name__)

    def scan(self, bot, loop):
        if self.stop_event.is_set():
            return
        store = self.handlers.store
        state_path = store.path.with_name(f"{store.path.stem}-live-parser.db")
        source_issue = False

        def report_issue(text):
            if not self.stop_event.is_set():
                asyncio.run_coroutine_threadsafe(self.notify_admin(bot, text), loop).result()

        def publish(record):
            nonlocal source_issue
            if record["kind"] == "new_event":
                event = {key: value for key, value in record.items() if key != "kind"}
                store.enqueue(f"live:{event['trfev']}", event)
            elif record["kind"] == "cycle":
                sent, failed = 0, 0
                if not self.stop_event.is_set():
                    delivery = asyncio.run_coroutine_threadsafe(self.handlers.delivery.send(bot), loop)
                    sent, failed = delivery.result()
                errors = record["read_errors"] + record["delivery_errors"] + failed + (not record["frame_available"])
                LOG.info("LIVE · цикл %s · источник %s/%s · свежесть %s · кандидатов %s · подтверждено %s · "
                         "новых %s · дубликатов %s · доставлено %s · ошибок %s",
                         record["cycle"], record["source_state"], record["status"], record["data_freshness"],
                         len(record["candidates"]), record["confirmed"], record["new"], record["duplicates"], sent, errors)
                failed_read = not record["frame_available"] or record["read_errors"] > 0
                if failed_read and not source_issue:
                    report_issue("ROADSignal · Ошибка чтения Яндекс Карт. Подробности в журнале.")
                source_issue = failed_read

        try:
            adapter = YandexMapAdapter(self.profile)
            with open_controller(self.channel, 1280, 720, 5000, adapter=adapter, live_permit=self.permit) as ctl:
                source = YandexMapsSource(ctl, self.profile, card_timeout_ms=2000)
                summary = run(source, self.detector, self.cycle_config, state_path, output=publish,
                              stop_event=self.stop_event, quiet_first_pass=self.quiet_first_pass)
            if summary.get("stop_reason"):
                report_issue("ROADSignal · Мониторинг остановлен после ошибок чтения. Подробности в журнале.")
            LOG.info("LIVE завершён · циклов %s · причина %s", summary["cycles"],
                     summary.get("stop_reason") or ("остановка" if self.stop_event.is_set() else "лимит циклов"))
        except SourceHalted as error:
            LOG.error("LIVE остановлен · %s", error)
            report_issue("ROADSignal · Мониторинг остановлен из-за ограничения доступа к Яндекс Картам.")
        except (OSError, PlaywrightError, ValueError, sqlite3.Error) as error:
            LOG.error("Сбой LIVE · %s", type(error).__name__)
            report_issue("ROADSignal · Сбой мониторинга. Подробности в журнале.")
