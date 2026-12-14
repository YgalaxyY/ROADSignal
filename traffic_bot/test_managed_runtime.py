"""Exercise the real managed stop watcher and queue without contacting either service."""

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import Conflict, InvalidToken, NetworkError

from .live import LiveMapAdapter, LiveMonitor, ManagedLiveExit
from .health import MonitorHealth, SECTOR_NOTICE
from .map_pause import pause_notice
from .monitor_notice import MonitorNotice, RECOVERED
from .managed_runtime import run_managed
from .monitor_status import window_status
from .panel import source_is_ready
from .storage import TelegramStore


class ManagedStartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.stop = Path(area.name) / "stop"
        store = TelegramStore(Path(area.name) / "bot.db")
        delivery = SimpleNamespace(store=store, recipient_id=None, require_complete_live_alerts=True,
                                   send=AsyncMock(return_value=(0, 0)),
                                   update_live_messages=AsyncMock(return_value=(0, 0)))
        handlers = SimpleNamespace(owner_only=True, admin_id=1, store=store, delivery=delivery,
                                   request_map_resume=Mock(), set_monitor_status=Mock())
        self.monitor = LiveMonitor(SimpleNamespace(overview=True), None, None, SimpleNamespace(cycles=None), handlers)
        self.app = SimpleNamespace(bot=Mock(shutdown=AsyncMock()), running=False, initialize=AsyncMock(), shutdown=AsyncMock(),
                                   start=AsyncMock(side_effect=lambda: setattr(self.app, "running", True)),
                                   stop=AsyncMock(), updater=SimpleNamespace(
                                       running=False, start_polling=AsyncMock(), stop=AsyncMock()))

        def scan(bot, loop, ready, **kwargs):
            queue = self.monitor.delivery_queue
            queue.access_allowed = lambda: True
            loop.call_soon_threadsafe(queue.notify_initial)
            loop.call_soon_threadsafe(ready.set_result, True)
            self.monitor.stop_event.wait(6)
        self.monitor.scan = Mock(side_effect=scan)

    async def run_monitor(self):
        with patch("traffic_bot.live.WorkerProgress.attach", return_value=None):
            await asyncio.wait_for(run_managed(self.app, self.monitor, self.stop, ("message",)), 5)

    async def test_scan_survives_failed_init_and_failed_polling(self):
        sent = self.monitor.handlers.delivery.send

        async def initialize():
            self.assertTrue(self.monitor.scan.called)
            sent.assert_not_awaited()
            if self.app.initialize.await_count == 1:
                raise NetworkError("offline")

        async def polling(**kwargs):
            if self.app.updater.start_polling.await_count == 1:
                raise NetworkError("offline")
            self.app.updater.running = True
            self.stop.touch()

        self.app.initialize.side_effect = initialize
        self.app.updater.start_polling.side_effect = polling
        await self.run_monitor()
        self.assertEqual(self.app.initialize.await_count, 2)
        self.assertEqual(self.app.updater.start_polling.await_count, 2)
        self.monitor.scan.assert_called_once()
        self.app.start.assert_awaited_once()
        self.assertTrue(any(c.kwargs.get("early") for c in sent.await_args_list))
        self.app.updater.stop.assert_awaited_once()
        self.app.stop.assert_awaited_once()
        self.app.shutdown.assert_awaited_once()

    async def test_stop_does_not_wait_for_network(self):
        async def hang():
            self.stop.touch()
            await asyncio.Future()
        self.app.initialize.side_effect = hang
        await self.run_monitor()
        self.monitor.handlers.delivery.send.assert_not_awaited()
        self.app.start.assert_not_awaited()
        self.app.shutdown.assert_awaited_once()
        self.app.bot.shutdown.assert_awaited_once()

    async def test_polling_conflict_stops_duplicate_process(self):
        async def polling(**kwargs):
            kwargs["error_callback"](Conflict("second polling process"))
        self.app.updater.start_polling.side_effect = polling
        await self.run_monitor()
        self.assertEqual(self.monitor.managed_exit, ManagedLiveExit.IN_USE)

    async def test_bad_token_fails_closed(self):
        self.app.initialize.side_effect = InvalidToken()
        with self.assertRaises(InvalidToken):
            await self.run_monitor()
        self.assertTrue(self.monitor.stop_event.is_set())
        self.app.initialize.assert_awaited_once()


    async def test_control_only_start_must_still_see_pause(self):
        self.monitor.progress = Mock(require_pause=True)
        await self.monitor.start(self.app, stop_file=self.stop)
        self.assertTrue(self.monitor.stop_event.is_set())
        self.monitor.scan.assert_not_called()

    async def test_aborted_navigation_schedules_clean_scan_without_pausing_watchdog(self):
        monitor = self.monitor
        monitor.independent_telegram = monitor.managed = True
        monitor.handlers.delivery.live_boundary = None
        monitor.profile = Mock(overview_viewport=None)
        monitor.progress = Mock()

        def closed_context(*args, adapter, **kwargs):
            adapter.guard_navigation("https://example.invalid/elsewhere", True)
            self.assertTrue(adapter.blocked)
            adapter.check_halted()

        with patch("traffic_bot.live.open_controller", side_effect=closed_context):
            LiveMonitor.scan(monitor, self.app.bot, asyncio.get_running_loop())
        self.assertEqual(monitor.managed_exit, ManagedLiveExit.RETRY)
        monitor.progress.pause.assert_not_called()
        self.assertIsNone(monitor.handlers.store.live_restriction())
        self.assertTrue(monitor.schedule_scan_retry())
        self.assertIsNone(monitor.diagnostic)

    async def test_late_access_restriction_overrides_aborted_route(self):
        store = self.monitor.handlers.store
        for reason in ("CAPTCHA", "HTTP 429"):
            adapter = LiveMapAdapter(Mock(), Mock(), store)
            adapter.guard_navigation("https://example.invalid/elsewhere", True)
            self.assertTrue(adapter.route_aborted)
            if reason == "CAPTCHA":
                adapter.guard_navigation("https://yandex.ru/showcaptcha", False)
            else:
                adapter.observe_response(Mock(status=429, url="https://yandex.ru/maps/",
                                              headers={"retry-after": "120"}))
            self.assertFalse(adapter.route_aborted)
            self.assertEqual(store.live_restriction()["reason"], reason)
            adapter.progress.pause.assert_called()

    async def test_local_repair_leaves_telegram_alive_and_reuses_delivery_queue(self):
        monitor = self.monitor
        monitor.independent_telegram = True
        monitor.managed_exit = ManagedLiveExit.RETRY
        monitor.scan = Mock()
        monitor.ensure_delivery_queue(self.app)
        delivery = monitor.delivery_task
        try:
            self.assertTrue(monitor.schedule_scan_retry())
            with patch.object(monitor.handlers.store, "live_restriction", side_effect=sqlite3.OperationalError()):
                monitor.restart_scan(self.app, self.stop)
                self.assertIsNotNone(monitor.next_scan_at)
                monitor.scan.assert_not_called()
            monitor.restart_scan(self.app, self.stop)
            monitor.restart_scan(self.app, self.stop)
            await monitor.task
            monitor.scan.assert_called_once()
            self.assertIs(delivery, monitor.delivery_task)
            self.assertFalse(monitor.stop_event.is_set())
            self.assertIsNone(monitor.diagnostic)
            self.app.stop.assert_not_awaited()
        finally:
            await monitor.stop(self.app)

    async def test_new_restriction_or_manual_stop_wins_over_pending_repair(self):
        monitor = self.monitor
        monitor.independent_telegram = True
        monitor.managed_exit = ManagedLiveExit.RETRY
        self.assertTrue(monitor.schedule_scan_retry())
        self.stop.touch()
        monitor.restart_scan(self.app, self.stop)
        monitor.scan.assert_not_called()
        self.stop.unlink()
        monitor.handlers.store.set_live_restriction("CAPTCHA")
        with patch.object(monitor, "send_diagnostic") as notice:
            monitor.restart_scan(self.app, self.stop)
            notice.assert_called_once()
        self.assertEqual(monitor.managed_exit, ManagedLiveExit.RESTRICTED)
        self.assertFalse(monitor.schedule_scan_retry())
        monitor.scan.assert_not_called()

    async def test_one_outage_message_across_restarts_until_recovered(self):
        store = self.monitor.handlers.store
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=98)),
                              edit_message_text=AsyncMock())
        store.set_live_restriction("CAPTCHA", context={"view": "east"})
        first = MonitorNotice(store, 1)
        first.update(bot, *pause_notice(store.live_restriction()))
        await first.task
        second = MonitorNotice(store, 1)
        second.update(bot, *pause_notice(store.live_restriction()))
        await second.task
        bot.edit_message_text.assert_not_awaited()
        store.set_live_restriction("CAPTCHA", context={"view": "north"})
        second.update(bot, *pause_notice(store.live_restriction()))
        await second.task
        self.assertIn("север", bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 98)
        second.update(bot, RECOVERED)
        await second.task
        self.assertEqual(bot.edit_message_text.await_count, 1)
        store.clear_live_restriction(store.live_restriction())
        second.update(bot, RECOVERED)
        await second.task
        self.assertIsNone(store.monitor_notice(1))
        self.assertEqual(bot.edit_message_text.await_count, 2)
        bot.send_message.assert_awaited_once()

    async def test_partial_window_and_single_good_frame_do_not_emit_notifications(self):
        with patch("traffic_bot.health.monotonic", return_value=0) as clock:
            monitor = self.monitor
            monitor.health = health = MonitorHealth()
            monitor.send_diagnostic = Mock()
            monitor.recovery_pending = True
            monitor.sector_profile = {"west": True}
            for now in (1, 150, 500, 510, 520, 691):
                clock.return_value = now
                ts = datetime.now(timezone.utc)
                layer = dict(version=ts.strftime("%Y.%m.%d.%H.%M.%S"))
                sector = {"state": "partial"} if now < 510 else dict(layer, last_full_at=ts.isoformat(), state="full")
                health.observe(dict(full_overview=True, data_freshness="confirmed", observed_at=ts.isoformat(),
                                    road_event_layer=layer, sector_health={"west": sector}))
                health.advanced = now
                monitor.check_health(self.app.bot)
                if now == 500:
                    self.assertEqual(health.problem, SECTOR_NOTICE)
                if now < 691:
                    monitor.send_diagnostic.assert_not_called()
            monitor.send_diagnostic.assert_called_once_with(self.app.bot, RECOVERED)

    async def test_sqlite_guard_failure_blocks_browser_without_faking_a_captcha(self):
        from experiments.traffic_canvas.core import SourceHalted
        progress = Mock()
        adapter = LiveMapAdapter(Mock(), progress, self.monitor.handlers.store)
        with patch.object(adapter.store, "live_restriction", side_effect=sqlite3.OperationalError()):
            with self.assertRaises(SourceHalted):
                adapter.check_halted()
        self.assertTrue(adapter.blocked)
        self.assertTrue(adapter.guard_unreadable)
        self.assertIsNone(adapter.access_restriction)
        progress.pause.assert_not_called()


class WindowStatusTests(unittest.TestCase):
    def test_six_windows_and_clock_advancing_during_freeze(self):
        now = datetime.now(timezone.utc)
        layer = dict(version=now.strftime("%Y.%m.%d.%H.%M.%S"), loaded=12, required=12)
        sector = dict(layer, last_full_at=now.isoformat(), state="full")
        cycle = dict(city_last_full_at=now.isoformat(), full_overview=True, data_freshness="confirmed",
                     frame_available=True, application_ready=True, status="empty", road_event_layer=layer,
                     sector_health=dict.fromkeys(("center", "west", "east", "north", "south"), sector))
        self.assertTrue(source_is_ready("running", cycle))
        self.assertEqual(len(window_status(cycle)), 6)
        cycle["sector_health"]["west"] = dict(sector, state="partial", loaded=9)
        self.assertFalse(source_is_ready("running", cycle))
        self.assertIn("9/12", window_status(cycle)[2][2])
        later = datetime.fromtimestamp(now.timestamp() + 121, timezone.utc)
        self.assertFalse(any(ok for _, ok, _ in window_status(cycle, later)))
