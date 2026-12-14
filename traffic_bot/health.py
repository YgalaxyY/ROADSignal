"""Coalesced owner diagnostics for the managed LIVE worker."""

import logging
import sqlite3
from time import monotonic

from .watchdog import GENERATION_WARNING_SECONDS
from .monitor_status import window_status

LOG = logging.getLogger(__name__)
SECTOR_NOTICE = "Более двух минут нет полного свежего кадра участка. Проверьте окна в /admin."
STABLE_SECONDS = 180
PERSISTENT_SECONDS = 180


class MonitorHealth:
    def __init__(self):
        self.started = self.last_full = self.advanced = monotonic()
        self.version = None
        self.oldest = None
        self.problem = None
        self.problem_since = self.stable_since = None
        self.next_check = 0.0
        self.windows = {}
        self.impaired_since = {}
        self.next_window_log = 0.0

    def stable(self, expected_sectors=0):
        """A single initial frame does not prove that the restarted scanner is healthy."""
        now = monotonic()
        sectors = self.windows.get("sector_health", {})
        return (self.version is not None and self.problem is None and self.stable_since is not None
                and now - self.stable_since >= STABLE_SECONDS and now - self.last_full < 60
                and now - self.advanced < GENERATION_WARNING_SECONDS
                and len(sectors) >= expected_sectors
                and all(row.get("last_full_at") for row in sectors.values())
                and not any(now - since >= 90 for since in self.impaired_since.values()))

    def persistent_warning(self):
        # A local recovery is recorded in /admin. Escalate only prolonged
        # degradation of the city, its layer or the first dispatch queue.
        if (self.problem and self.problem != SECTOR_NOTICE and self.problem_since is not None
                and monotonic() - self.problem_since >= PERSISTENT_SECONDS):
            return "⚠️ ROADSignal\n" + self.problem

    def observe(self, record):
        self.windows = {"sector_health": record.get("sector_health", {}),
                        "road_event_layer": record.get("road_event_layer"),
                        "full_overview": record["full_overview"], "data_freshness": record["data_freshness"],
                        "city_last_full_at": self.windows.get("city_last_full_at")}
        if record["full_overview"] and record["data_freshness"] == "confirmed":
            self.windows["city_last_full_at"] = record.get("observed_at")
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
        windows = window_status(self.windows)
        if windows and now >= self.next_window_log:
            LOG.info("window_health %s", " | ".join(line for _, _, line in windows))
            self.next_window_log = now + 60
        self.impaired_since = {name: self.impaired_since.get(name, now)
                               for name, ok, _ in windows if name != "Город" and not ok}
        problem = None
        if now - self.last_full >= (180 if self.last_full == self.started else 120):
            problem = "Давно нет полного свежего кадра города. Проверяю восстановление карты."
        elif now - self.advanced >= GENERATION_WARNING_SECONDS:
            problem = "Пять минут нет новой версии дорожного слоя. Возможны задержки."
        elif pending is not None and now - self.waiting_since >= 60:
            problem = "Первое уведомление ждёт отправки больше минуты. Проверьте очередь в /admin."
        elif any(now - since >= 120 for since in self.impaired_since.values()):
            problem = SECTOR_NOTICE
        elif self.impaired_since and self.problem == SECTOR_NOTICE:
            problem = self.problem
        if problem or self.version is None or now - self.last_full >= 60:
            self.stable_since = None
        elif self.stable_since is None:
            self.stable_since = now
        if problem != self.problem:
            self.problem_since = now if problem else None
            self.problem = problem
            LOG.info("managed_health full_age_s=%.1f layer_unchanged_s=%.1f issue=%s",
                     now - self.last_full, now - self.advanced, problem)
            if problem:
                return "⚠️ ROADSignal\n" + problem
            return "🟢 ROADSignal\nСвежие кадры снова поступают. Долгого ожидания первой отправки нет."
