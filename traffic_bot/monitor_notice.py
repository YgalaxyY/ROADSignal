"""One editable owner message per outage, independent of incident deliveries."""

import asyncio
import logging
import sqlite3
from hashlib import sha256
from time import time

from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError

from .bot import show
from .delivery import flood_wait_seconds

LOG = logging.getLogger(__name__)
RECOVERED = "🟢 Сбор ДТП восстановлен. Карта обновляется, полный обзор подтверждён."


class MonitorNotice:
    def __init__(self, store, admin_id):
        self.store = store
        self.admin_id = admin_id
        self.task = None
        self.pending = None

    def update(self, bot, text, markup=None):
        # Never cancel a send already on the wire. Replace only the queued change.
        self.pending = (text, markup)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._flush(bot))

    async def close(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def _flush(self, bot):
        while self.pending is not None:
            change, self.pending = self.pending, None
            try:
                with self.store.connection() as db:
                    until, = db.execute("SELECT flood_not_before FROM telegram_settings WHERE slot=1").fetchone()
                if until and until > time():
                    self.pending = change
                    await asyncio.sleep(min(60, until - time()))
                    continue
                await self._write(bot, *change)
            except RetryAfter as error:
                wait = flood_wait_seconds(error)
                self.pending = self.pending or change
                try:
                    self.store.defer_delivery("RetryAfter", retry_after=wait)
                except (OSError, sqlite3.Error):
                    LOG.warning("monitor_notice_cooldown_not_saved")
                await asyncio.sleep(max(1, wait))
            except (OSError, sqlite3.Error, TelegramError) as error:
                # An ambiguous send must not create another copy after a timeout.
                LOG.warning("monitor_notice_failed error=%s", type(error).__name__)

    async def _write(self, bot, text, markup):
        current = self.store.monitor_notice(self.admin_id)
        if text == RECOVERED:
            if not current or self.store.live_restriction() is not None:
                return
            try:
                await bot.edit_message_text(chat_id=self.admin_id, message_id=current[0], text=text,
                                            parse_mode=ParseMode.HTML, reply_markup=None)
            except BadRequest as error:
                if not any(reason in str(error).casefold() for reason in (
                        "message is not modified", "message to edit not found", "message can't be edited")):
                    raise
            self.store.clear_monitor_notice(self.admin_id, current[0])
            LOG.info("monitor_notice_resolved")
            return
        revision = sha256((text + (markup.to_json() if markup else "")).encode()).hexdigest()
        if current and current[1] == revision:
            return
        mid = await show(bot, self.admin_id, text, markup, message_id=current[0] if current else None)
        self.store.save_monitor_notice(self.admin_id, mid, revision)
        LOG.info("monitor_notice_updated previous=%s", bool(current))
