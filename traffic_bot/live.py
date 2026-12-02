"""Run the existing synchronous map parser alongside the Telegram bot."""

import asyncio
import logging
import sqlite3
from threading import Event

from playwright.sync_api import Error as PlaywrightError
from telegram.constants import ParseMode
from telegram.error import TelegramError

from experiments.traffic_canvas.core import SourceHalted
from traffic_parser.__main__ import run
from traffic_parser.browser import open_controller
from traffic_parser.yandex import YandexMapAdapter, YandexMapsSource

from .panel import last_success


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
        self.handlers.set_monitor_status("starting")
        loop = asyncio.get_running_loop()
        self.task = asyncio.create_task(asyncio.to_thread(self.scan, application.bot, loop))

    async def stop(self, _application):
        self.stop_event.set()
        if self.task is not None:
            await self.task

    async def notify_admin(self, bot, text):
        try:
            await bot.send_message(chat_id=self.handlers.admin_id, text=text, parse_mode=ParseMode.HTML)
        except TelegramError as error:
            LOG.warning("admin_diagnostic_failed error=%s", type(error).__name__)

    def scan(self, bot, loop):
        if self.stop_event.is_set():
            return
        store = self.handlers.store
        source_issue = False
        last_cycle = {}

        def report_admin(title, state, detail):
            if not self.stop_event.is_set():
                success = last_success(store, last_cycle) or "Нет данных"
                text = (f"<b>{title}</b>\n\nИсточник: Яндекс Карты\nСостояние: {state}\n"
                        f"Последний успешный цикл: {success}\n\n{detail}")
                asyncio.run_coroutine_threadsafe(self.notify_admin(bot, text), loop).result()

        def publish(record):
            nonlocal source_issue, last_cycle
            if record["kind"] == "new_event":
                event = {key: value for key, value in record.items() if key != "kind"}
                store.enqueue(f"live:{event['trfev']}", event)
            elif record["kind"] == "cycle":
                last_cycle = record
                loop.call_soon_threadsafe(self.handlers.set_monitor_status, "running", record)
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
                    reason = "кадр недоступен." if not record["frame_available"] else "возникли ошибки чтения карточек."
                    report_admin("⚠️ Проблема с источником", reason,
                                 "Повторная проверка зависит от настроенной политики восстановления.")
                    source_issue = True
                elif source_issue and record["status"] in ("events", "empty"):
                    detail = ("Свежесть дорожных данных подтверждена." if record["data_freshness"] == "confirmed"
                              else "Свежесть дорожных данных пока не подтверждена.")
                    report_admin("Чтение источника восстановлено", "цикл завершён успешно.", detail)
                    source_issue = False

        try:
            adapter = YandexMapAdapter(self.profile)
            with open_controller(self.channel, 1280, 720, 5000, adapter=adapter, live_permit=self.permit) as ctl:
                source = YandexMapsSource(ctl, self.profile, card_timeout_ms=2000)
                summary = run(source, self.detector, self.cycle_config, store.live_parser_path, output=publish,
                              stop_event=self.stop_event, quiet_first_pass=self.quiet_first_pass)
            if summary.get("stop_reason"):
                loop.call_soon_threadsafe(self.handlers.set_monitor_status, "failed")
                report_admin("🔴 Мониторинг остановлен", "достигнут предел ошибок чтения.", "Подробности в журнале.")
            else:
                loop.call_soon_threadsafe(self.handlers.set_monitor_status, "stopped")
            LOG.info("LIVE завершён · циклов %s · причина %s", summary["cycles"],
                     summary.get("stop_reason") or ("остановка" if self.stop_event.is_set() else "лимит циклов"))
        except SourceHalted as error:
            LOG.error("LIVE остановлен · %s", error)
            loop.call_soon_threadsafe(self.handlers.set_monitor_status, "failed")
            report_admin("🔴 Мониторинг остановлен", "источник ограничил доступ.", "Подробности в журнале.")
        except (OSError, PlaywrightError, ValueError, sqlite3.Error) as error:
            LOG.error("Сбой LIVE · %s", type(error).__name__)
            loop.call_soon_threadsafe(self.handlers.set_monitor_status, "failed")
            report_admin("🔴 Мониторинг остановлен", "сбой источника или приложения.", "Подробности в журнале.")
