"""Local checks of durable pause scheduling. No map or Telegram requests."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

from experiments.traffic_canvas.core import SourceHalted

from .live import LiveMapAdapter, LiveMonitor, ManagedLiveExit
from .map_recovery import auto_recovery_at
from .storage import TelegramStore


class MapRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.store = TelegramStore(Path(area.name) / "bot.db")
        self.stop_file = Path(area.name) / "manual.stop"
        self.app = SimpleNamespace(running=False, bot=Mock())
        handlers = Mock(store=self.store)
        handlers.delivery.require_complete_live_alerts = True
        self.monitor = LiveMonitor(Mock(overview=True), None, None, Mock(cycles=None), handlers)
        self.monitor.independent_telegram = True
        self.monitor.managed = True
        self.monitor.managed_exit = ManagedLiveExit.RESTRICTED
        self.monitor.ensure_delivery_queue = Mock()
        self.monitor.send_diagnostic = Mock()

    def test_deadlines_and_other_restrictions(self):
        at = {"observed_at": "1970-01-01T00:00:00+00:00"}
        self.assertEqual(auto_recovery_at(dict(at, reason="CAPTCHA")), 120)
        self.assertEqual(auto_recovery_at(dict(at, reason="HTTP 429")), 300)
        self.assertEqual(auto_recovery_at(dict(at, reason="HTTP 429", retry_not_before=811)), 811)
        for invalid in ({"reason": "HTTP 403"}, {"reason": "unknown"}, {"observed_at": "no date"},
                        {"retry_not_before": float("nan")}, {"auto_retry_at": "bad"}):
            self.assertIsNone(auto_recovery_at({**at, "reason": "CAPTCHA", **invalid}))

    def test_reservation_survives_exit_and_first_frame_relapse(self):
        s = self.store
        s.set_live_restriction("CAPTCHA")
        first = s.live_restriction()
        due = auto_recovery_at(first)
        self.assertIsNone(s.reserve_map_probe(first))
        with patch("traffic_bot.storage.time.time", return_value=due):
            claim = s.reserve_map_probe(first)
            self.assertEqual(auto_recovery_at(claim), due + 300)
            self.assertFalse(s.clear_live_restriction(first))
            fresh = TelegramStore(s.path)
            self.assertEqual(fresh.live_restriction(), claim)
            self.assertIsNone(fresh.reserve_map_probe(first))
            self.assertIsNone(fresh.reserve_map_probe(claim))
            self.assertTrue(fresh.clear_live_restriction(claim))
            fresh.set_live_restriction("CAPTCHA", context={"view": "east"})
            self.assertGreaterEqual(auto_recovery_at(fresh.live_restriction()), due + 300)
            self.assertFalse(s.clear_live_restriction(claim))

    async def test_saved_pause_recovers_without_telegram_and_never_opens_two_scanners(self):
        s, m = self.store, self.monitor
        s.set_live_restriction("CAPTCHA")
        original = s.live_restriction()
        due = auto_recovery_at(original)
        m.scan = Mock()
        await m.start(self.app, stop_file=self.stop_file)
        self.assertIsNone(m.task)
        with (patch("traffic_bot.live.time", return_value=due),
              patch("traffic_bot.storage.time.time", return_value=due)):
            await asyncio.gather(*(m.check_map_recovery(self.app, self.stop_file) for _ in range(2)))
            await m.task
            m.scan.assert_called_once()
            claim = m.scan.call_args.kwargs["resuming"]
            self.assertEqual(claim, s.live_restriction())
            self.assertEqual(claim["recovery_attempt"], 1)
            s.add(1)
            self.assertTrue(s.enqueue("live:pending", {"trfev": "pending", "source": "yandex_live",
                                                        "origin": "live", "confirmed": True}))
            self.assertFalse(s.begin_attempt("live:pending", 1))
            m.pause_scan(self.app.bot, claim)
            await m.check_map_recovery(self.app, self.stop_file)
            m.scan.assert_called_once()

    async def test_restriction_or_manual_stop_takes_priority_over_scheduled_check(self):
        s, m = self.store, self.monitor
        s.set_live_restriction("HTTP 429", retry_after="860")
        original = s.live_restriction()
        due = auto_recovery_at(original)
        m.scan = Mock()
        with (patch("traffic_bot.live.time", return_value=due - 1),
              patch("traffic_bot.storage.time.time", return_value=due - 1)):
            await m.check_map_recovery(self.app, self.stop_file)
        with (patch("traffic_bot.live.time", return_value=due),
              patch("traffic_bot.storage.time.time", return_value=due)):
            m.next_pause_check = 0
            with patch("traffic_bot.live.can_probe_map", return_value=False):
                await m.check_map_recovery(self.app, self.stop_file)
            self.stop_file.touch()
            m.next_pause_check = 0
            await m.check_map_recovery(self.app, self.stop_file)
            self.assertEqual(s.live_restriction(), original)
            self.stop_file.unlink()
            s.set_live_restriction("HTTP 403")
            self.assertIsNone(s.reserve_map_probe(original))
            m.next_pause_check = 0
            await m.check_map_recovery(self.app, self.stop_file)
            m.scan.assert_not_called()

    def test_timeout_keeps_pause_and_closes_attempt(self):
        self.store.set_live_restriction("CAPTCHA")
        adapter = LiveMapAdapter(Mock(), None, self.store)
        adapter.resuming = self.store.live_restriction()
        adapter.probe_deadline = 0
        with self.assertRaises(SourceHalted):
            adapter.check_halted()
        self.assertTrue(adapter.blocked)
        self.assertEqual(adapter.resuming, self.store.live_restriction())

    def test_only_a_working_fresh_layer_can_end_the_same_outage(self):
        self.store.set_live_restriction("CAPTCHA")
        adapter = LiveMapAdapter(Mock(), None, self.store)
        adapter.resuming = self.store.live_restriction()
        adapter.probe_deadline = monotonic() + 120
        frame = dict(application_ready=True, invalidated_reads=0, status="empty", full_overview=True,
                     data_freshness="confirmed", camera=dict(overview_projection_verified=True, layer_enabled=True))
        for change in (dict(full_overview=False), dict(data_freshness="stale"), dict(application_ready=False),
                       dict(status="unavailable"), dict(invalidated_reads=1), dict(camera={"layer_enabled": True}),
                       dict(camera={"overview_projection_verified": True})):
            self.assertFalse(adapter.finish_resume({**frame, **change}, require_overview=True))
            self.assertIsNotNone(self.store.live_restriction())
        self.assertTrue(adapter.finish_resume(frame, require_overview=True))
        self.assertIsNone(self.store.live_restriction())
        self.store.set_live_restriction("CAPTCHA")
        adapter.resuming = self.store.live_restriction()
        adapter.probe_deadline = monotonic() + 120
        self.store.set_live_restriction("HTTP 429", retry_after="900")
        with self.assertRaises(SourceHalted):
            adapter.finish_resume(frame, require_overview=True)
        self.assertEqual(self.store.live_restriction()["reason"], "HTTP 429")
