"""Local checks for managed resumes, without opening Chrome or Telegram."""

import subprocess
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from . import city_live
from .watchdog import BOT, FULL, GENERATION, RESTART, Watchdog, WorkerProgress


class WatchdogResumeTests(unittest.TestCase):
    def setUp(self):
        shared = bytearray(RESTART + 1)
        self.worker = WorkerProgress(shared)
        self.parent = Watchdog(shared)
        self.start = self.parent.started

    def test_long_pause_starts_new_deadlines_and_reaccepts_same_layer(self):
        record = {"full_overview": True, "data_freshness": "confirmed",
                  "road_event_layer": {"version": "2026.12.13.17.17.00"}}
        self.worker.cycle(record)
        self.worker.pulse(BOT)
        self.parent.stalled(self.start)
        self.worker.pause()
        now = self.start + 10800
        self.assertIsNone(self.parent.stalled(now))
        self.worker.resume()
        self.worker.pulse(BOT)
        self.assertIsNone(self.parent.stalled(now))
        self.assertNotIn(FULL, self.parent.last)
        self.worker.cycle(record)
        self.assertIsNone(self.parent.stalled(now + 1))
        self.assertEqual(self.parent.last[GENERATION], now + 1)
        self.worker.resume()  # A duplicate request cannot extend the running timeout.
        self.assertEqual(self.parent.stalled(now + 46), "telegram_loop")
        self.assertTrue(self.worker.restart_requested)

    def test_resume_between_polls_cancels_already_armed_termination(self):
        def wait(timeout):
            if worker.wait.call_count == 2:
                self.assertTrue(self.worker.restart_requested)
                self.worker.pause()
                self.worker.resume()
                self.assertFalse(self.worker.restart_requested)
            elif worker.wait.call_count == 3:
                return 0
            raise subprocess.TimeoutExpired("worker", timeout)

        worker = Mock(pid=1234)
        worker.wait.side_effect = wait
        with (patch.object(city_live, "worker_watchdog", return_value=nullcontext((self.parent, {}))),
              patch.object(city_live.subprocess, "Popen", return_value=nullcontext(worker)),
              patch.object(city_live, "monotonic", side_effect=[self.start + 160, self.start + 220]),
              patch.object(city_live, "terminate_worker_tree") as terminate):
            self.assertEqual(city_live.run_worker([], Mock(exists=lambda: False)), 0)
        terminate.assert_not_called()
        self.assertEqual(self.parent.started, self.start + 220)
