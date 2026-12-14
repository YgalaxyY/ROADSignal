"""Run the existing synchronous map parser alongside the Telegram bot."""

import asyncio
import logging
import sqlite3
import traceback
from collections import Counter
from contextlib import suppress
from dataclasses import asdict
from enum import IntEnum
from threading import Event
from time import monotonic, time

from playwright.sync_api import Error as PlaywrightError
from telegram import BotCommandScopeChat
from telegram.constants import ParseMode
from telegram.error import TelegramError

from experiments.traffic_canvas.core import SourceHalted
from traffic_parser.__main__ import run
from traffic_parser.browser import open_controller
from traffic_parser.geo import OVERVIEW_CITY_MARGIN_M
from traffic_parser.history import utc_now
from traffic_parser.yandex import YandexMapAdapter, YandexMapsSource

from .city_config import can_probe_map
from .delivery import alert_overview_location
from .health import MonitorHealth
from .map_pause import pause_notice
from .map_recovery import PROBE_TIMEOUT_SECONDS, auto_recovery_at
from .monitor_notice import MonitorNotice, RECOVERED
from .panel import last_success
from .watchdog import BOT, WorkerProgress


LOG = logging.getLogger(__name__)
PHOTO_PILOT_CYCLES = 4
CATCHUP_REFRESH_SECONDS = 120
MESSAGE_EDIT_RECHECK_SECONDS = 45


class LiveBrowserStartupError(RuntimeError):
    """The continuous monitor could not start a local Chromium context."""


class ManagedLiveExit(IntEnum):
    STOPPED = 0
    RETRY = 1
    RESTRICTED = 3
    IN_USE = 4


class LiveMapAdapter(YandexMapAdapter):
    """Persist access guards before Playwright starts closing pages."""

    def __init__(self, profile, progress, store):
        super().__init__(profile)
        self.progress = progress
        self.store = store
        self.reading_http = False
        self.restriction_saved = False
        self.resuming = None
        self.probe_deadline = None
        self.next_guard_check = 0.0
        self.guard_unreadable = False

    def check_halted(self):
        super().check_halted()
        # A concurrent read-only browser review can encounter a protection
        # page before this window does. Honour the shared pause in both.
        now = monotonic()
        if self.resuming is not None and self.probe_deadline is not None and now >= self.probe_deadline:
            self.halt("Контрольное чтение карты не получило полный свежий обзор за отведённое время.")
            super().check_halted()
        if now >= self.next_guard_check:
            self.next_guard_check = now + .5
            try:
                restriction = self.store.live_restriction()
            except (OSError, sqlite3.Error):
                # Stop this browser immediately. Only the local DB can prove
                # that another scan may start. No access restriction was seen.
                self.guard_unreadable = True
                super().halt("Не удалось проверить сохранённую паузу доступа.")
                super().check_halted()
                return
            if restriction != self.resuming:
                self.halt("Доступ приостановлен в другом окне мониторинга.")
                super().check_halted()

    def halt(self, reason, *, access_restriction=None):
        # Only a source restriction pauses the supervisor's map deadlines.
        # An aborted route still closes the entire browser context.
        if self.progress is not None and access_restriction is not None:
            self.progress.pause()
        super().halt(reason, access_restriction=access_restriction)
        if not self.reading_http:
            self.persist_restriction()

    def finish_resume(self, record, *, require_overview):
        """Only a live, complete primary view may end an automatic check."""
        camera = record.get("camera") or {}
        if (self.resuming is None or self.blocked or record["application_ready"] is not True
                or record["invalidated_reads"] or record["status"] not in ("events", "empty")):
            return False
        if require_overview and not (record.get("full_overview") and record.get("data_freshness") == "confirmed"
                                     and camera.get("overview_projection_verified")):
            return False
        if self.probe_deadline is not None and camera.get("layer_enabled") is not True:
            return False
        self.check_halted()
        if self.probe_deadline is not None and not can_probe_map(self.store.path, self.resuming):
            raise SourceHalted("Проверка карты отложена из-за другой паузы.")
        if not self.store.clear_live_restriction(self.resuming):
            raise SourceHalted("Сохранённое состояние паузы изменилось во время возобновления.")
        self.resuming = None
        self.probe_deadline = None
        return True

    def observe_restriction(self, status, host, resource_type, main_document, retry_after):
        # The adapter calls halt() first, then finishes parsing Retry-After.
        self.reading_http = True
        try:
            super().observe_restriction(status, host, resource_type, main_document, retry_after)
        finally:
            self.reading_http = False
            self.persist_restriction()

    def persist_restriction(self):
        if self.access_restriction is not None and not self.restriction_saved:
            try:
                self.store.set_live_restriction(self.access_restriction,
                                                context=self.restriction_context,
                                                retry_after=(self.http_restriction or {}).get("retry_after"))
            except (OSError, sqlite3.Error) as error:
                # The supervisor already saw PAUSED. Retry before and after browser cleanup.
                LOG.error("live_restriction_save_failed error=%s", type(error).__name__)
            else:
                self.restriction_saved = True


class LiveDeliveryQueue:
    """Coalesce wakeups on the bot loop. SQLite holds the deliveries themselves."""

    def __init__(self, delivery, stop_event, *, fast_overview=False):
        self.delivery = delivery
        self.stop_event = stop_event
        self.fast_overview = fast_overview
        self.ready = asyncio.Event()
        self.edit_ready = asyncio.Event()
        self.delivery.wake_retry_queue = self.ready.set
        self.retry_checked_through = 0.0
        self.initial_waiting = False
        self.cycle_waiting = False
        self.edits_waiting = False
        self.observed_ids = ()
        self.verified_overview_ids = ()
        self.counts = (0, 0)
        self.access_allowed = lambda: False
        self.transport_ready = True

    def notify_initial(self):
        self.initial_waiting = True
        self.ready.set()

    def notify_cycle(self, observed_ids, edit_existing, verified_overview_ids=()):
        self.observed_ids = observed_ids
        self.verified_overview_ids = verified_overview_ids
        self.cycle_waiting = True
        self.edits_waiting |= edit_existing
        self.ready.set()

    def paused(self):
        return self.stop_event.is_set() or not self.transport_ready or not self.access_allowed()

    def pause_cycle(self, observed_ids):
        if self.initial_waiting:
            self.cycle_waiting = True
        return self.initial_waiting or self.observed_ids != observed_ids or self.paused()

    def pause_edits(self):
        if self.initial_waiting or self.paused():
            self.edits_waiting = True
            return True
        return False

    def record_counts(self, counts):
        self.counts = (self.counts[0] + counts[0], self.counts[1] + counts[1])

    async def wait_for_work(self):
        while not self.stop_event.is_set():
            try:
                deadline = self.delivery.store.next_live_retry_at(self.retry_checked_through, self.delivery.recipient_id)
            except (OSError, sqlite3.Error) as error:
                LOG.warning("telegram_live_retry_clock_failed error=%s", type(error).__name__)
                deadline = None
            now = time()
            if deadline is not None and deadline <= now and not self.paused():
                # Once per elapsed deadline. A row still waiting for a usable card wakes again on a map observation.
                self.retry_checked_through = now
                self.cycle_waiting = True
                self.edits_waiting = True
                LOG.info("telegram_live_retry_due overdue_ms=%d", round((now - deadline) * 1000))
                return
            if self.ready.is_set():
                return
            # The stop flag and map access can change on the parser thread without a new observation.
            delay = 5.0
            if deadline is not None:
                delay = min(delay, deadline - now) if deadline > now else 1.0
            try:
                await asyncio.wait_for(self.ready.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def run(self, bot):
        LOG.info("telegram_live_queue_started parallel_chats=6 parallel_edits=3")
        # A media upload can take several seconds. Keep accepting first texts
        # while it is in flight, without ever racing two edits of one message.
        async with asyncio.TaskGroup() as group:
            group.create_task(self.run_edits(bot))
            try:
                await self.run_sends(bot)
            finally:
                self.edit_ready.set()

    async def run_edits(self, bot):
        while not self.stop_event.is_set():
            await self.edit_ready.wait()
            self.edit_ready.clear()
            if self.pause_edits():
                continue
            try:
                await self.delivery.update_live_messages(bot, should_pause=self.pause_edits)
            except (OSError, sqlite3.Error) as error:
                self.edits_waiting = True
                self.record_counts((0, 1))
                LOG.warning("telegram_live_edit_queue_failed error=%s", type(error).__name__)

    async def run_sends(self, bot):
        while not self.stop_event.is_set():
            await self.wait_for_work()
            self.ready.clear()
            if self.paused():
                continue
            self.initial_waiting = False
            try:
                verified_overview_ids = self.verified_overview_ids
                initial = await self.delivery.send(
                    bot, early=True, observed_ids=verified_overview_ids, fast_overview=self.fast_overview,
                    should_pause=lambda: (self.initial_waiting or self.paused()
                                          or self.verified_overview_ids != verified_overview_ids),
                )
                self.record_counts(initial)
                if self.fast_overview and initial[0]:
                    self.edits_waiting = True
                if self.initial_waiting or self.paused():
                    continue
                if self.cycle_waiting:
                    self.cycle_waiting = False
                    observed_ids = self.observed_ids
                    self.record_counts(await self.delivery.send(
                        bot, observed_ids=observed_ids, should_pause=lambda: self.pause_cycle(observed_ids),
                    ))
                if self.edits_waiting and not self.initial_waiting and not self.paused():
                    self.edits_waiting = False
                    self.edit_ready.set()
            except (OSError, sqlite3.Error) as error:
                self.record_counts((0, 1))
                LOG.warning("telegram_live_queue_failed error=%s", type(error).__name__)


class LiveMonitor:
    def __init__(self, profile, permit, detector, cycle_config, handlers, *, channel=None, headed=False,
                 quiet_first_pass=False, single_event_pilot=False, resume_live=False, detail_detector=None,
                 sector_profile=None):
        self.profile = profile
        self.sector_profile = sector_profile
        self.permit = permit
        self.detector = detector
        self.detail_detector = detail_detector if detail_detector is not None else detector
        self.cycle_config = cycle_config
        self.handlers = handlers
        self.channel = channel
        self.headed = headed
        self.quiet_first_pass = quiet_first_pass
        self.single_event_pilot = single_event_pilot
        self.photo_pilot = single_event_pilot and profile.attach_map_preview
        self.complete_alerts = handlers.delivery.require_complete_live_alerts
        self.resume_live = resume_live
        self.pilot_passed = False
        self.stop_event = Event()
        self.task = None
        self.stop_watcher = None
        self.delivery_queue = None
        self.delivery_task = None
        self.managed = False
        self.managed_exit = ManagedLiveExit.STOPPED
        self.progress = None
        self.health = MonitorHealth()
        self.diagnostic = None
        self.recovery_pending = False
        self.independent_telegram = False
        self.telegram_ready = True
        self.deferred_notice = None
        self.next_scan_at = None
        self.next_pause_check = 0.0
        self.announced_pause = None
        self.local_failures = 0
        self.last_warning = None

    def ensure_delivery_queue(self, application):
        if self.delivery_task is None or self.delivery_task.done():
            self.delivery_queue = LiveDeliveryQueue(self.handlers.delivery, self.stop_event,
                                                    fast_overview=self.managed)
            self.delivery_queue.transport_ready = self.telegram_ready
            self.delivery_task = asyncio.create_task(self.run_delivery(application))

    def telegram_connected(self, bot):
        self.telegram_ready = True
        if self.delivery_queue is not None:
            queue = self.delivery_queue
            queue.transport_ready = True
            queue.notify_cycle(queue.observed_ids, True, queue.verified_overview_ids)
        if self.deferred_notice:
            self.send_diagnostic(bot, *self.deferred_notice)
            self.deferred_notice = None

    def resume_from_admin(self, application, stop_file, expected):
        if auto_recovery_at(expected) is not None:
            return False
        return self._resume_map(application, stop_file, expected, automatic=False)

    def _resume_map(self, application, stop_file, expected, *, automatic):
        # Called on the Telegram loop. Reserve the worker before yielding so
        # neither a repeated callback nor another /admin screen can start two.
        if (not self.managed or self.task is not None
                or not (application.running or (automatic and self.independent_telegram))
                or self.managed_exit != ManagedLiveExit.RESTRICTED
                or self.stop_event.is_set() or stop_file.exists()
                or not expected or expected.get("retry_not_before", 0) > time()
                or self.handlers.store.live_restriction() != expected):
            return False
        if self.progress is not None:
            self.progress.resume()
        self.health = MonitorHealth()
        self.managed_exit = ManagedLiveExit.STOPPED
        self.handlers.set_monitor_status("starting")
        self.ensure_delivery_queue(application)
        self.recovery_pending = True
        self.task = asyncio.create_task(asyncio.to_thread(
            self.scan, application.bot, asyncio.get_running_loop(), resuming=expected, stop_file=stop_file))
        LOG.info("map_resume_requested by=%s incident_at=%s attempt=%s",
                 "automatic" if automatic else "owner", expected["observed_at"], expected.get("recovery_attempt", 0))
        return True

    async def check_map_recovery(self, application, stop_file):
        """Only the live watcher can claim a check. A timer never clears a pause."""
        if (not self.managed or not self.independent_telegram or not self.complete_alerts
                or self.profile.overview is None or self.task is not None
                or self.managed_exit != ManagedLiveExit.RESTRICTED or self.stop_event.is_set()
                or stop_file.exists() or monotonic() < self.next_pause_check):
            return
        self.next_pause_check = monotonic() + 4
        store = self.handlers.store
        try:
            record = store.live_restriction()
            due = auto_recovery_at(record)
            if due is None:
                return
            if record != self.announced_pause:
                self.announce_pause(application.bot, record)
            if time() < due or not can_probe_map(store.path, record):
                return
            claimed = await asyncio.to_thread(store.reserve_map_probe, record)
            if claimed is not None and can_probe_map(store.path, claimed):
                self._resume_map(application, stop_file, claimed, automatic=True)
        except (OSError, sqlite3.Error, ValueError) as error:
            LOG.warning("map_recovery_wait_for_db error=%s", type(error).__name__)

    async def start(self, application, *, stop_file=None):
        restriction = self.handlers.store.live_restriction()
        if getattr(self.progress, "require_pause", False) is True and (not restriction or self.resume_live):
            LOG.error("paused_worker_missing_restriction")
            self.managed_exit = 2
            self.stop_event.set()
            return
        if restriction is not None:
            remaining = restriction.get("retry_not_before", 0) - time()
            auto = self.managed and self.independent_telegram and auto_recovery_at(restriction) is not None
            if auto or not self.resume_live or remaining > 0:
                if self.progress is not None:
                    self.progress.pause()
                self.managed_exit = ManagedLiveExit.RESTRICTED
                self.handlers.set_monitor_status("failed")
                if auto:
                    LOG.info("map_recovery_wait reason=%s not_before=%s",
                             restriction["reason"], auto_recovery_at(restriction))
                    return
                if remaining > 0:
                    LOG.warning("LIVE · Retry-After · осталось %.1f с · автоматического возобновления нет", remaining)
                LOG.info("LIVE · сохранённая пауза · %s · время исходного отказа %s. "
                         "После восстановления используйте --resume-live.",
                         restriction["reason"], restriction["observed_at"])
                return
            LOG.info("LIVE · ожидается первое успешное чтение карты для снятия сохранённой паузы")
        self.recovery_pending = self.managed
        background_delivery = (self.complete_alerts and self.profile.overview is not None
                               and self.cycle_config.cycles is None and not self.single_event_pilot)
        if background_delivery:
            self.ensure_delivery_queue(application)
        elif not self.single_event_pilot and restriction is None:
            await self.handlers.recover_pending(application)
        self.handlers.set_monitor_status("starting")
        loop = asyncio.get_running_loop()
        browser_started = loop.create_future() if self.cycle_config.cycles is None else None
        self.task = asyncio.create_task(asyncio.to_thread(self.scan, application.bot, loop, browser_started,
                                                        resuming=restriction, stop_file=stop_file))
        if browser_started is not None:
            scan = self.task  # The managed watcher clears self.task on a map restriction.
            await asyncio.wait((browser_started, scan), return_when=asyncio.FIRST_COMPLETED)
            if not self.independent_telegram and scan.done() and scan.result() and not self.stop_event.is_set():
                # PTB can stop waiting for post_init on SIGTERM while its task still runs.
                # Observe the exception even then. Normal startup still propagates it to main.
                asyncio.current_task().add_done_callback(asyncio.Future.exception)
                raise LiveBrowserStartupError

    async def run_delivery(self, application):
        try:
            await self.delivery_queue.run(application.bot)
        except Exception as error:
            LOG.error("telegram_live_queue_stopped error=%s", type(error).__name__)
        if self.stop_event.is_set() or self.managed_exit == ManagedLiveExit.RESTRICTED:
            return
        self.managed_exit = ManagedLiveExit.RETRY
        self.handlers.set_monitor_status("failed")
        if self.independent_telegram:
            self.stop_event.set()
            return
        # PTB enters run_forever only after its startup hooks have returned.
        while not application.running and not self.stop_event.is_set():
            await asyncio.sleep(0.25)
        if not self.stop_event.is_set() and self.managed_exit != ManagedLiveExit.RESTRICTED:
            self.stop_event.set()
            application.stop_running()

    async def start_managed(self, application, stop_file):
        if stop_file.exists():
            self.stop_event.set()
            if not self.independent_telegram:
                application.stop_running()
            return
        self.managed = True
        self.progress = WorkerProgress.attach()
        if self.complete_alerts and self.profile.overview is not None:
            self.handlers.request_map_resume = lambda expected: self.resume_from_admin(application, stop_file, expected)
        self.stop_watcher = asyncio.create_task(self.watch_managed(application, stop_file))
        await self.start(application, stop_file=stop_file)
        if not self.independent_telegram:
            await self.configure_owner_menu(application)
        if self.task is None:
            if self.managed_exit != ManagedLiveExit.RESTRICTED:
                self.stop_event.set()
                if not self.independent_telegram:
                    application.stop_running()
                return
            LOG.info("Источник LIVE на паузе, управление доступно после подключения Telegram")

    async def configure_owner_menu(self, application):
        if not self.handlers.owner_only and not self.stop_event.is_set():
            try:
                await application.bot.set_my_commands(
                    [("admin", "Панель управления и подписчики"), ("status", "Состояние карты и рассылки")],
                    scope=BotCommandScopeChat(chat_id=self.handlers.admin_id),
                )
                self.handlers.retry_owner_menu = None
                LOG.info("telegram_owner_menu_ready")
            except TelegramError as error:
                # Inline navigation via /start and /admin is independent of the menu shortcut.
                self.handlers.retry_owner_menu = self.configure_owner_menu
                LOG.warning("telegram_owner_menu_unavailable error=%s", type(error).__name__)

    def schedule_scan_retry(self):
        """Only for a closed local scanner. A hard block always wins over a retry."""
        if not self.independent_telegram or self.managed_exit != ManagedLiveExit.RETRY or self.local_failures >= 3:
            return False
        delay = 5 * 2 ** self.local_failures
        self.local_failures += 1
        self.task = None
        self.next_scan_at = monotonic() + delay
        self.handlers.set_monitor_status("starting")
        LOG.warning("local_scan_retry attempt=%s wait_s=%s", self.local_failures, delay)
        return True

    def restart_scan(self, application, stop_file):
        if self.stop_event.is_set() or stop_file.exists() or self.task is not None:
            return
        try:
            restriction = self.handlers.store.live_restriction()
        except (OSError, sqlite3.Error) as error:
            self.next_scan_at = monotonic() + 5
            LOG.warning("local_scan_wait_for_db error=%s", type(error).__name__)
            return
        self.next_scan_at = None
        if restriction:
            self.pause_scan(application.bot, restriction)
            return
        self.health = MonitorHealth()
        self.managed_exit = ManagedLiveExit.STOPPED
        self.recovery_pending = True
        self.ensure_delivery_queue(application)
        self.task = asyncio.create_task(asyncio.to_thread(
            self.scan, application.bot, asyncio.get_running_loop(), stop_file=stop_file))
        LOG.info("local_scan_restarted attempt=%s", self.local_failures)

    def pause_scan(self, bot, restriction):
        self.managed_exit = ManagedLiveExit.RESTRICTED
        self.handlers.set_monitor_status("failed")
        if self.progress is not None:
            self.progress.pause()
        self.task = None
        self.next_scan_at = None
        self.recovery_pending = False
        LOG.info("Telegram работает, источник LIVE на паузе")
        self.next_pause_check = 0.0
        self.announce_pause(bot, restriction)

    def announce_pause(self, bot, restriction):
        self.announced_pause = restriction
        if restriction and self.handlers.request_map_resume:
            self.send_diagnostic(bot, *pause_notice(restriction))
        else:
            self.send_diagnostic(bot, "🔴 Сбор ДТП остановлен. Бот работает. "
                                 "Проверьте журнал и состояние источника в /admin.")

    def check_health(self, bot):
        self.health.check(self.handlers.store, self.handlers.delivery.recipient_id)
        warning = self.health.persistent_warning()
        if warning and warning != self.last_warning:
            self.last_warning = warning
            self.recovery_pending = True
            self.send_diagnostic(bot, warning)
        expected = len(self.sector_profile) if isinstance(self.sector_profile, dict) else int(bool(self.sector_profile))
        if self.recovery_pending and self.health.stable(expected):
            self.recovery_pending = False
            self.last_warning = None
            self.local_failures = 0
            LOG.info("monitor_stable expected_sectors=%s", expected)
            self.send_diagnostic(bot, RECOVERED)

    async def watch_managed(self, application, stop_file):
        while not self.stop_event.is_set():
            manual = stop_file.exists()
            if manual or (self.progress is not None and self.progress.restart_requested):
                if manual:
                    LOG.info("LIVE · получена команда штатной остановки")
                    self.managed_exit = ManagedLiveExit.STOPPED
                elif self.managed_exit != ManagedLiveExit.RESTRICTED:
                    LOG.warning("LIVE · остановка по запросу watchdog")
                    self.managed_exit = ManagedLiveExit.RETRY
                self.stop_event.set()
                if self.independent_telegram:
                    return
                if not application.running:
                    application.stop_running()
                    # PTB can already be starting its updater after post_init.
                    # Shutdown cancels this watcher if the early stop was honored.
                    while not application.running:
                        await asyncio.sleep(0.25)
                application.stop_running()
                return
            if self.independent_telegram or application.running:
                if self.progress is not None:
                    self.progress.pulse(BOT)
                if self.next_scan_at is not None:
                    if monotonic() >= self.next_scan_at:
                        self.restart_scan(application, stop_file)
                elif self.task is not None and self.task.done():
                    try:
                        self.task.result()
                    except Exception as error:
                        if self.managed_exit != ManagedLiveExit.RESTRICTED:
                            self.managed_exit = ManagedLiveExit.RETRY
                        # Keep the failing code path, never request URLs, locals or exception text.
                        frames = traceback.extract_tb(error.__traceback__, limit=-6)
                        LOG.error("LIVE · непредвиденное завершение · %s · %s", type(error).__name__,
                                  " > ".join(f"{frame.name}:{frame.lineno}" for frame in frames))
                    try:
                        restriction = self.handlers.store.live_restriction()
                    except (OSError, sqlite3.Error) as error:
                        # Do not lose the stop-file watcher or infer access
                        # from a missing read. Retry only the local database.
                        LOG.warning("map_pause_read_failed error=%s", type(error).__name__)
                        await asyncio.sleep(0.5)
                        continue
                    if restriction or self.managed_exit == ManagedLiveExit.RESTRICTED:
                        self.pause_scan(application.bot, restriction)
                    elif not self.schedule_scan_retry():
                        if self.independent_telegram:
                            self.stop_event.set()
                        else:
                            application.stop_running()
                        return
                elif self.task is None and self.managed_exit == ManagedLiveExit.RESTRICTED:
                    await self.check_map_recovery(application, stop_file)
                elif self.task is not None and self.managed_exit != ManagedLiveExit.RESTRICTED:
                    self.check_health(application.bot)
            await asyncio.sleep(0.5)

    def send_diagnostic(self, bot, text, markup=None):
        if not self.telegram_ready:
            self.deferred_notice = (text, markup)
            return
        if self.diagnostic is None:
            self.diagnostic = MonitorNotice(self.handlers.store, self.handlers.admin_id)
        self.diagnostic.update(bot, text, markup)

    async def stop(self, _application):
        self.handlers.request_map_resume = None
        self.stop_event.set()
        if self.delivery_queue is not None:
            self.delivery_queue.ready.set()
        if self.stop_watcher is not None:
            self.stop_watcher.cancel()
            with suppress(asyncio.CancelledError):
                await self.stop_watcher
            self.stop_watcher = None
        if self.diagnostic is not None:
            await self.diagnostic.close()
            self.diagnostic = None
        try:
            if self.task is not None:
                await self.task
        finally:
            if self.progress is not None:
                self.progress.shared.close()
                self.progress = None
            if self.delivery_task is not None:
                await self.delivery_task
                self.delivery_task = None

    async def run_pilot(self, application):
        async with application:
            try:
                await self.start(application)
                if self.task is not None:
                    await asyncio.shield(self.task)
            finally:
                await self.stop(application)
        return int(not self.pilot_passed)

    async def notify_admin(self, bot, text, markup=None):
        try:
            await bot.send_message(chat_id=self.handlers.admin_id, text=text, parse_mode=ParseMode.HTML,
                                   reply_markup=markup)
        except TelegramError as error:
            LOG.warning("admin_diagnostic_failed error=%s", type(error).__name__)

    def scan(self, bot, loop, browser_started=None, *, resuming=None, stop_file=None):
        """Return True if a continuous run failed locally before opening its browser context."""
        if self.stop_event.is_set() or (stop_file is not None and stop_file.exists()):
            return
        store = self.handlers.store
        source_issue = False
        last_cycle = {}
        started_at = utc_now()
        started = monotonic()
        totals = Counter()
        stop_reason = "сбой приложения"
        browser_ready = False
        recipient_id = self.handlers.admin_id if self.handlers.owner_only else None
        pilot_event = None
        pilot_selection_cycle = None
        pilot_reobserved = False
        pilot_reported = False
        selection_cycles = self.cycle_config.cycles - 1 if self.photo_pilot else 1
        send_options = {"require_photo": True} if self.photo_pilot else {}
        early_delivery_enabled = self.complete_alerts and self.profile.overview is not None
        fast_overview_enabled = self.delivery_queue is not None and self.delivery_queue.fast_overview
        catchup_enabled = self.complete_alerts and self.profile.overview is not None and not self.handlers.owner_only
        catchup_after = 0.0
        edit_after = 0.0
        last_road_event_layer = None
        early_counts = Counter()
        queue_counts = self.delivery_queue.counts if self.delivery_queue is not None else (0, 0)
        queue_ready = False

        def refresh_for_new_subscribers():
            nonlocal catchup_after
            now = monotonic()
            if now < catchup_after or not store.has_pending_observed_catchup(exclude_recipient_id=self.handlers.admin_id):
                return False
            catchup_after = now + CATCHUP_REFRESH_SECONDS
            return True

        async def deliver_cycle(only_event_key, observed_ids, edit_existing):
            counts = await self.handlers.delivery.send(bot, only_event_key=only_event_key,
                                                       observed_ids=observed_ids, **send_options)
            if edit_existing and not self.stop_event.is_set():
                await self.handlers.delivery.update_live_messages(bot)
            return counts

        def deliver_confirmed(event):
            nonlocal queue_ready
            if resuming is not None or adapter.blocked or self.stop_event.is_set():
                return
            event_key = f"live:{event['trfev']}"
            reason = self.handlers.delivery.early_rejection_reason(event_key, event)
            if reason:
                if reason == "live_boundary_uncertain" and (event.get("map_observation") or {}).get("vector"):
                    # The background camera checks ordinary pending rows before
                    # navigating. Reserve the ID now, without an initial send.
                    store.enqueue(event_key, event, recipient_id=recipient_id)
                return
            if self.delivery_queue is not None:
                queue_ready = True
                if store.enqueue(event_key, event, recipient_id=recipient_id, initial_text=True):
                    loop.call_soon_threadsafe(self.delivery_queue.notify_initial)
                return
            store.enqueue(event_key, event, recipient_id=recipient_id)
            sent, failed = asyncio.run_coroutine_threadsafe(
                self.handlers.delivery.send(bot, only_event_key=event_key, observed_ids=(event["trfev"],),
                                            early=True), loop,
            ).result()
            early_counts.update(sent=sent, failed=failed)

        def fast_overview_preview(event):
            key = f"live:{event['trfev']}"
            return self.handlers.delivery.early_rejection_reason(key, event) is None

        def sector_needs_location(event):
            return self.handlers.delivery.early_rejection_reason(f"live:{event['trfev']}", event) == "live_boundary_uncertain"

        def report_admin(title, state, detail):
            if not (self.single_event_pilot or self.complete_alerts or self.stop_event.is_set()):
                success = last_success(store, last_cycle) or "Нет данных"
                text = (f"<b>{title}</b>\n\nИсточник: Яндекс Карты\nСостояние: {state}\n"
                        f"Последний успешный цикл: {success}\n\n{detail}")
                asyncio.run_coroutine_threadsafe(self.notify_admin(bot, text), loop).result()

        def report_pilot(completed):
            nonlocal pilot_reported
            if not self.single_event_pilot or pilot_reported:
                return
            self.pilot_passed = completed and totals["sent"] == 1 and pilot_reobserved
            LOG.info("LIVE пилот · пройден %s · отметка выбрана %s · доставок %s · та же отметка повторена %s",
                     self.pilot_passed, pilot_event is not None, totals["sent"], pilot_reobserved)
            pilot_reported = True

        def publish(record):
            nonlocal source_issue, last_cycle, pilot_event, pilot_selection_cycle, edit_after, resuming
            nonlocal last_road_event_layer, queue_counts, queue_ready
            if record["kind"] == "new_event":
                event = {key: value for key, value in record.items() if key != "kind"}
                event_key = f"live:{event['trfev']}"
                if not self.single_event_pilot:
                    if store.enqueue(event_key, event, recipient_id=recipient_id) and self.complete_alerts:
                        reason = self.handlers.delivery.photo_rejection_reason(
                            event_key, event, store.map_preview(event["trfev"]),
                        )
                        if reason:
                            LOG.info("telegram_live_photo_waiting event_key=%s reason=%s", event_key, reason)
                elif (totals["cycles"] < selection_cycles and pilot_event is None
                      and event.get("observed_at") == source.snapshot.observed_at):
                    if self.photo_pilot:
                        reason = self.handlers.delivery.photo_rejection_reason(
                            event_key, event, store.map_preview(event["trfev"]), require_approximate=True,
                        )
                        if reason:
                            LOG.info("LIVE фото-пилот · метка пропущена · %s", reason)
                    else:
                        reason = self.handlers.delivery.rejection_reason(event_key, event)
                    if reason is None and store.enqueue(event_key, event, recipient_id=recipient_id):
                        pilot_event = event
                        pilot_selection_cycle = totals["cycles"] + 1
            elif record["kind"] == "cycle":
                last_cycle = record
                if self.progress is not None:
                    self.progress.cycle(record)
                road_event_layer = record.get("road_event_layer")
                if road_event_layer is not None and road_event_layer != last_road_event_layer:
                    LOG.info("LIVE · слой дорожных событий %s · свежесть %s", road_event_layer, record["data_freshness"])
                    last_road_event_layer = road_event_layer
                successful = record["status"] in ("events", "empty")
                can_publish = successful and not adapter.blocked and not self.stop_event.is_set()
                coverage = record.get("coverage")
                if self.managed and self.quiet_first_pass and self.profile.overview is not None:
                    can_publish = can_publish and bool(coverage and coverage[0] == coverage[1] and coverage[1])
                if resuming is not None and can_publish and adapter.finish_resume(
                        record, require_overview=self.managed and self.profile.overview is not None):
                    resuming = None
                    LOG.info("LIVE · успешный цикл %s · сохранённая пауза снята", record["cycle"])
                if resuming is None:
                    loop.call_soon_threadsafe(self.handlers.set_monitor_status, "running", record)
                    if self.managed:
                        loop.call_soon_threadsafe(self.health.observe, record)
                    if can_publish and record["application_ready"] is True:
                        queue_ready = True
                observed_ids = verified_overview_ids = ()
                if (resuming is None and (catchup_enabled or fast_overview_enabled) and can_publish
                        and record["observed_at"] and record["application_ready"] is True
                        and (record["camera"] or {}).get("overview_projection_verified")):
                    observed_ids = record["observed_ids"]
                    catchup_options = {"observed_at": record["observed_at"],
                                       "exclude_recipient_id": self.handlers.admin_id}
                    if catchup_enabled and store.has_pending_observed_catchup(exclude_recipient_id=self.handlers.admin_id):
                        if queued := store.enqueue_observed(observed_ids, **catchup_options):
                            LOG.info("telegram_current_events_queued count=%d", queued)
                        if record["data_freshness"] == "confirmed" and not (
                                record.get("partial_overview") or record["cached_candidates"] or record["deferred_candidates"]
                                or record["invalidated_reads"] or record["unknown"]):
                            store.finish_observed_catchup(**catchup_options)
                    if self.delivery_queue is not None and record["data_freshness"] == "confirmed":
                        # The old ID can have been replaced under an identical icon on a new traffic layer.
                        observed_ids = tuple(sorted(set(observed_ids) | {
                            marker.identifier for position, marker in source.confirmed_overview_markers.items()
                            if not source.overview_card_covers(position) and source.marker_checked_on_current_layer(marker)
                        }))
                        if fast_overview_enabled:
                            verified_overview_ids = observed_ids
                sent, failed = early_counts["sent"], early_counts["failed"]
                early_counts.clear()
                if self.delivery_queue is not None:
                    delivered, failures = self.delivery_queue.counts
                    sent, failed = delivered - queue_counts[0], failures - queue_counts[1]
                    queue_counts = (delivered, failures)
                delivery_started = monotonic()
                if (resuming is None and not adapter.blocked and not self.stop_event.is_set()
                        and (not self.single_event_pilot or pilot_event is not None)):
                    only_event_key = f"live:{pilot_event['trfev']}" if pilot_event is not None else None
                    now = monotonic()
                    overview_ready_for_edit = bool(verified_overview_ids and record["confirmed"])
                    edit_existing = (can_publish and not self.single_event_pilot
                                     and (sent > 0 or now >= edit_after or bool(record["removed_ids"])
                                          or record.get("detail_preview_ready")
                                          or overview_ready_for_edit))
                    if edit_existing:
                        edit_after = now + MESSAGE_EDIT_RECHECK_SECONDS
                    if self.delivery_queue is not None:
                        loop.call_soon_threadsafe(self.delivery_queue.notify_cycle, observed_ids, edit_existing,
                                                  verified_overview_ids)
                    else:
                        delivery = asyncio.run_coroutine_threadsafe(
                            deliver_cycle(only_event_key, observed_ids, edit_existing), loop,
                        )
                        queued_sent, queued_failed = delivery.result()
                        sent += queued_sent
                        failed += queued_failed
                delivery_ms = (monotonic() - delivery_started) * 1000
                candidates = len(record["candidates"])
                unavailable = not record["frame_available"] and record["status"] != "loading"
                errors = record["read_errors"] + record["delivery_errors"] + failed + unavailable
                totals.update(cycles=1, successful=successful, candidates=candidates, confirmed=record["confirmed"],
                              new=record["new"], duplicates=record["duplicates"], sent=sent, errors=errors,
                              read_errors=record["read_errors"], send_errors=failed)
                LOG.info("LIVE · цикл %s · источник %s/%s · свежесть %s · кандидатов %s · подтверждено %s · "
                         "новых %s · дубликатов %s · доставлено %s · ошибок %s · "
                         "без повторного клика %s · отложено %s · за городом на обзоре %s · область %s · кадр %s · "
                         "дорожный слой %s · язык карты %s · обзор с карточкой %s · "
                         "последний успешный цикл %s · "
                         "обработка %.0f мс · %s %.0f мс · ошибка источника %s · ошибок чтения %s · ошибок Telegram %s",
                         record["cycle"], record["source_state"], record["status"], record["data_freshness"],
                         candidates, record["confirmed"], record["new"], record["duplicates"], sent, errors,
                         record["cached_candidates"], record["deferred_candidates"], record["outside_candidates"], record["area_id"],
                         record["observed_at"],
                         (record["camera"] or {}).get("layer_enabled"), (record["camera"] or {}).get("page_language"),
                         record.get("partial_overview", False),
                         record["last_success_at"], record["ms"]["total"],
                         "сигнал очереди" if self.delivery_queue is not None else "очередь", delivery_ms,
                         record["source_error"],
                         record["read_errors"], failed)
                if record["coverage"] is not None:
                    visited, total = record["coverage"]
                    LOG.info("LIVE обход · пройдено областей %s из %s · первый проход завершён %s · "
                             "текущий обзор целиком %s", visited, total, visited == total, record["full_overview"])
                failed_read = unavailable or record["read_errors"] > 0
                if failed_read and not source_issue:
                    reason = "кадр недоступен." if not record["frame_available"] else "возникли ошибки чтения карточек."
                    report_admin("⚠️ Проблема с источником", reason,
                                 "Повторная проверка зависит от настроенной политики восстановления.")
                    source_issue = True
                elif source_issue and successful:
                    detail = ("Свежесть дорожных данных подтверждена." if record["data_freshness"] == "confirmed"
                              else "Свежесть дорожных данных пока не подтверждена.")
                    report_admin("Чтение источника восстановлено", "цикл завершён успешно.", detail)
                    source_issue = False

        def verify_repeat(cycle, area_id, reobserved):
            nonlocal pilot_reobserved
            if pilot_event is None or area_id != pilot_event["area_id"]:
                return
            if self.photo_pilot:
                if (not pilot_reobserved and cycle > pilot_selection_cycle and totals["sent"] == 1
                        and pilot_event["trfev"] in reobserved):
                    pilot_reobserved = True
                    LOG.info("LIVE фото-пилот · та же метка прочитана в цикле %s · trfev=%s",
                             cycle, pilot_event["trfev"])
            elif cycle == 2:
                pilot_reobserved = pilot_event["trfev"] in reobserved

        def details_needed(identifier):
            event_key = f"live:{identifier}"
            return (store.has_unattempted_delivery(event_key, recipient_id)
                    or store.has_waiting_details(event_key, recipient_id))

        def map_delivery_available():
            return resuming is None and queue_ready and not adapter.blocked and not self.stop_event.is_set()

        def first_delivery_pending(identifier):
            if not map_delivery_available() or not store.sending_enabled():
                return None
            return store.has_unattempted_delivery(f"live:{identifier}", recipient_id, ordinary_only=True)

        def waiting_detail_ids():
            if not map_delivery_available():
                return None
            return store.waiting_detail_identifiers(recipient_id)

        def photo_location(event, location):
            if location is None:
                return None
            point = asdict(location)
            if location.method == "map_overview_projection":
                overview = alert_overview_location(event)
                if overview is None or point["coordinates"] != overview["coordinates"]:
                    return None
                point["accuracy_m"] = overview["accuracy_m"]
            if self.handlers.delivery.rejection_reason(f"live:{event['trfev']}", {**event, "location": point}) is None:
                return point
            return None

        boundary = self.handlers.delivery.live_boundary

        def near_city(point):
            return boundary.classify({"latitude": point.latitude, "longitude": point.longitude},
                                     margin_m=OVERVIEW_CITY_MARGIN_M) != "outside"

        def accept_projected_detail(event, location):
            key = f"live:{event['trfev']}"
            delivery = self.handlers.delivery
            return (event.get("overview_point") is not None and not event["card"].get("coordinates")
                    and delivery.early_rejection_reason(key, event) is None
                    and delivery.rejection_reason(key, {**event, "location": location}) is None)

        adapter = LiveMapAdapter(self.profile, self.progress, store)
        adapter.resuming = resuming
        if resuming and resuming.get("recovery_attempt"):
            adapter.probe_deadline = started + PROBE_TIMEOUT_SECONDS
        if self.delivery_queue is not None:
            self.delivery_queue.access_allowed = lambda: queue_ready and resuming is None and not adapter.blocked
        try:
            if resuming is not None and (store.live_restriction() != resuming
                                         or (adapter.probe_deadline is not None and not can_probe_map(store.path, resuming))
                                         or resuming.get("retry_not_before", 0) > time()):
                raise SourceHalted("Пауза изменилась до запуска карты.")
            width, height = self.profile.overview_viewport or (1280, 720)
            with open_controller(self.channel, width, height, 22_000 if self.profile.attach_map_preview else 5_000,
                                 headless=not self.headed, adapter=adapter,
                                 live_permit=self.permit) as ctl:
                browser_ready = True
                if browser_started is not None:
                    loop.call_soon_threadsafe(browser_started.set_result, None)
                if self.stop_event.is_set() or (stop_file is not None and stop_file.exists()):
                    stop_reason = "остановка"
                    return
                use_detail = (self.profile.lookup_marker_location or self.profile.attach_map_preview
                              or self.profile.center_marker_location)
                source = YandexMapsSource(ctl, self.profile,
                                          card_timeout_ms=8_500 if self.profile.attach_map_preview else 2_000,
                                          detail_detector=self.detail_detector if use_detail else None,
                                          overview_filter=near_city if boundary is not None else None,
                                          quick_overview_details=early_delivery_enabled,
                                          accept_projected_detail=accept_projected_detail
                                          if self.managed and self.delivery_queue is not None and boundary else None,
                                          early_overview_refresh=self.managed and self.delivery_queue is not None,
                                          direct_overview_reads=fast_overview_enabled)
                try:
                    summary = run(source, self.detector, self.cycle_config, store.live_parser_path, output=publish,
                                  stop_event=self.stop_event, quiet_first_pass=self.quiet_first_pass,
                                  on_reobserved=verify_repeat if self.single_event_pilot else None,
                                  on_confirmed=deliver_confirmed if early_delivery_enabled else None,
                                  force_reobserve=refresh_for_new_subscribers if catchup_enabled else None,
                                  retry_pending_details=details_needed if self.complete_alerts else None,
                                  fast_overview_preview=fast_overview_preview if fast_overview_enabled else None,
                                  waiting_detail_ids=waiting_detail_ids if fast_overview_enabled else None,
                                  first_delivery_ready=map_delivery_available if fast_overview_enabled else None,
                                  first_delivery_pending=first_delivery_pending if fast_overview_enabled else None,
                                  photo_location=photo_location if fast_overview_enabled else None,
                                  sector_profile=self.sector_profile, sector_needs_location=sector_needs_location,
                                  vector_alerts=fast_overview_enabled and self.managed,
                                  vector_rejection=self.handlers.delivery.early_rejection_reason,
                                  save_sector_reference=(self.managed or self.handlers.owner_only)
                                  and self.sector_profile is not None)
                finally:
                    adapter.persist_restriction()
                stop_reason = summary.get("stop_reason")
                report_pilot(summary.get("cycles") == self.cycle_config.cycles
                             and not stop_reason and not self.stop_event.is_set())
            if stop_reason:
                if not self.stop_event.is_set():
                    self.managed_exit = ManagedLiveExit.RETRY
                loop.call_soon_threadsafe(self.handlers.set_monitor_status, "failed")
                report_admin("🔴 Мониторинг остановлен", "достигнут предел ошибок источника.", "Подробности в журнале.")
            else:
                loop.call_soon_threadsafe(self.handlers.set_monitor_status, "stopped")
                stop_reason = "остановка" if self.stop_event.is_set() else "лимит циклов"
        except (SourceHalted, OSError, PlaywrightError, ValueError, sqlite3.Error) as error:
            loop.call_soon_threadsafe(self.handlers.set_monitor_status, "failed")
            if (self.independent_telegram and adapter.route_aborted and resuming is None
                    and not self.stop_event.is_set()):
                # Never follow the rejected destination. The watcher checks
                # SQLite again before starting a new context at the profile URL.
                self.managed_exit = ManagedLiveExit.RETRY
                stop_reason = "outside_map_scope"
                LOG.warning("local_scan_closed reason=%s recovery=profile", stop_reason)
            elif ((isinstance(error, SourceHalted) and not adapter.guard_unreadable)
                    or adapter.access_restriction is not None):
                if self.progress is not None:
                    self.progress.pause()
                self.managed_exit = ManagedLiveExit.RESTRICTED
                restriction = adapter.http_restriction
                stop_reason = "ограничение HTTP" if restriction else "защитная остановка"
                LOG.error("LIVE остановлен · %s", error if isinstance(error, SourceHalted) else type(error).__name__)
                if restriction:
                    LOG.info("LIVE HTTP · статус %s · хост %s · ресурс %s · основной документ %s · Retry-After %s",
                             restriction["status"], restriction["host"], restriction["resource_type"],
                             restriction["main_document"], restriction["retry_after"])
                detail = "источник вернул ограничение HTTP." if restriction else "сработала защита сеанса."
                report_admin("🔴 Мониторинг остановлен", detail, "Подробности в журнале.")
            else:
                if not self.stop_event.is_set():
                    self.managed_exit = ManagedLiveExit.RETRY
                stop_reason = type(error).__name__
                LOG.error("Сбой LIVE · %s", stop_reason)
                if browser_started is not None and not browser_ready and isinstance(error, (OSError, PlaywrightError)):
                    stop_reason = "browser_start_failed"
                    return True
                report_admin("🔴 Мониторинг остановлен", "сбой источника или приложения.", "Подробности в журнале.")
        finally:
            if self.delivery_queue is not None:
                self.delivery_queue.access_allowed = lambda: False
            if adapter.access_restriction is not None:
                self.managed_exit = ManagedLiveExit.RESTRICTED
                adapter.persist_restriction()
            report_pilot(False)
            LOG.info("LIVE итог · начало %s · конец %s · длительность %.1f с · причина %s · "
                     "циклов %s · успешных %s · прочих %s · свежесть %s · последний успешный цикл %s · "
                     "кандидатов %s · подтверждено %s · новых %s · дубликатов %s · доставлено в циклах %s · "
                     "ошибок в циклах %s · ошибок чтения %s · ошибок Telegram %s",
                     started_at, utc_now(), monotonic() - started, stop_reason,
                     totals["cycles"], totals["successful"], totals["cycles"] - totals["successful"],
                     last_cycle.get("data_freshness"), last_cycle.get("last_success_at"), totals["candidates"],
                     totals["confirmed"], totals["new"], totals["duplicates"], totals["sent"],
                     totals["errors"], totals["read_errors"], totals["send_errors"])
