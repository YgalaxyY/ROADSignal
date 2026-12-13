"""Exercise the real managed stop watcher and queue without contacting either service."""

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import Conflict, InvalidToken, NetworkError

from .live import LiveMonitor, ManagedLiveExit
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
        handlers = SimpleNamespace(owner_only=True, store=store, delivery=delivery, set_monitor_status=Mock())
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
