"""Coalesced owner diagnostics for the managed LIVE worker."""

import logging
import sqlite3
from time import monotonic

from .watchdog import GENERATION_WARNING_SECONDS

LOG = logging.getLogger(__name__)


class MonitorHealth:
    def __init__(self):
        self.started = self.last_full = self.advanced = monotonic()
        self.version = None
        self.oldest = None
        self.problem = None
        self.next_check = 0.0

    def observe(self, record):
        if record["full_overview"] and record["data_freshness"] == "confirmed":
            self.last_full = monotonic()
            version = (record.get("road_event_layer") or {}).get("version")
            if version and (self.version is None or version > self.version):
                self.advanced = self.last_full
                self.version = version

    def check(self, store, recipient_id):
        """Return one notice per transition. The watchdog owns actual restarts."""
        now = monotonic()
        if now < self.next_check:
            return
        self.next_check = now + 5
        try:
            with store.connection() as db:
                # Only first alerts ready for dispatch. Older observations for
                # newly approved chats require a fresh sighting before sending.
                pending = db.execute("""
                    SELECT min(d.rowid) FROM telegram_deliveries d
                    JOIN telegram_recipients r USING (chat_id)
                    JOIN telegram_settings s ON s.slot = 1
                    WHERE d.status = 'pending' AND d.initial_text = 1 AND d.observed_only = 0
                        AND r.active = 1 AND s.sending_enabled = 1 AND s.live_restriction IS NULL
                        AND (? IS NULL OR d.chat_id = ?)
                """, (recipient_id, recipient_id)).fetchone()[0]
        except sqlite3.Error as error:
            LOG.warning("health_read_failed error=%s", type(error).__name__)
            return
        if pending != self.oldest:
            self.oldest, self.waiting_since = pending, now
        problem = None
        if now - self.last_full >= (180 if self.last_full == self.started else 120):
            problem = "Давно нет полного свежего кадра города. Проверяю восстановление карты."
        elif now - self.advanced >= GENERATION_WARNING_SECONDS:
            problem = "Пять минут нет новой версии дорожного слоя. Возможны задержки."
        elif pending is not None and now - self.waiting_since >= 60:
            problem = "Первое уведомление ждёт отправки больше минуты. Проверьте очередь в /admin."
        if problem != self.problem:
            self.problem = problem
            LOG.info("managed_health full_age_s=%.1f layer_unchanged_s=%.1f issue=%s",
                     now - self.last_full, now - self.advanced, problem)
            if problem:
                return "⚠️ ROADSignal\n" + problem
            return "🟢 ROADSignal\nСвежие кадры снова поступают. Долгого ожидания первой отправки нет."
