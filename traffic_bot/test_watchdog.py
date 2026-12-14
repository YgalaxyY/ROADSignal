"""Local checks for managed resumes, without opening Chrome or Telegram."""

import asyncio
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from . import city_config, city_live
from .city_config import can_probe_map, share_map_pause
from .storage import TelegramStore
from .live import LiveMonitor
from .watchdog import BOT, FULL, GENERATION, RESTART, Watchdog, WorkerProgress, worker_watchdog


class PairedMapResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.first, self.second = [TelegramStore(Path(directory.name, name)) for name in ("first.db", "second.db")]
        self.paths = self.first.path, self.second.path
        self.enterContext(patch.multiple(city_config, KRASNODAR_DATABASE=self.first.path,
                                         NOVOROSSIYSK_DATABASE=self.second.path))

    def write(self, store, **fields):
        record = {**(store.live_restriction() or {}), **fields}
        with store.connection() as db:
            db.execute("UPDATE telegram_settings SET live_restriction=? WHERE slot=1", (json.dumps(record),))
        return record

    def test_leader_resumes_first_and_a_repeat_replaces_old_copy(self):
        source, follower = self.second, self.first
        source.set_live_restriction("CAPTCHA")
        original = self.write(source, recovery_attempt=2, auto_retry_at=211)
        share_map_pause(*self.paths)
        self.assertNotIn("recovery_attempt", follower.live_restriction())
        self.assertNotIn("auto_retry_at", follower.live_restriction())
        copy = self.write(follower, recovery_attempt=1, auto_retry_at=125)
        share_map_pause(*self.paths)
        self.assertEqual(follower.live_restriction(), copy)
        self.assertTrue(can_probe_map(source.path, original))
        self.assertFalse(can_probe_map(follower.path, copy))
        source.set_live_restriction("HTTP 429", retry_after="120")
        self.assertFalse(can_probe_map(source.path, original))
        self.assertFalse(can_probe_map(follower.path, copy))
        share_map_pause(*self.paths)
        latest = source.live_restriction()
        self.assertEqual(follower.live_restriction(), dict(latest, other_city=True))
        self.assertFalse(follower.clear_live_restriction(copy))
        self.assertFalse(can_probe_map(source.path, latest))
        with patch.object(city_config, "time", return_value=latest["retry_not_before"] + 1):
            self.assertTrue(can_probe_map(source.path, latest))
            self.assertFalse(can_probe_map(follower.path, follower.live_restriction()))
            self.assertTrue(source.clear_live_restriction(latest))
            share_map_pause(*self.paths)
            self.assertIsNone(source.live_restriction())
            self.assertFalse(can_probe_map(follower.path, copy))
            self.assertTrue(can_probe_map(follower.path, follower.live_restriction()))

    def test_simultaneous_stops_preserve_later_deadline_and_choose_one_leader(self):
        a = self.write(self.first, observed_at="2026-12-14T11:00:00+03:00", reason="HTTP 429",
                       retry_not_before=300, recovery_attempt=2)
        b = self.write(self.second, observed_at="2026-12-14T08:00:01Z", reason="CAPTCHA", recovery_attempt=3)
        with patch.object(city_config, "time", return_value=299):
            self.assertFalse(can_probe_map(self.first.path, a))
            self.assertFalse(can_probe_map(self.second.path, b))
            share_map_pause(*self.paths)
            for store in (self.first, self.second):
                pause = store.live_restriction()
                self.assertEqual(pause["reason"], "CAPTCHA")
                self.assertEqual(pause["retry_not_before"], 300)
                self.assertFalse(can_probe_map(store.path, pause))
        self.assertEqual(self.second.live_restriction()["recovery_attempt"], 3)
        self.assertFalse(can_probe_map(self.first.path, self.first.live_restriction()))
        self.assertTrue(can_probe_map(self.second.path, self.second.live_restriction()))
        self.second.clear_live_restriction(self.second.live_restriction())
        self.assertTrue(can_probe_map(self.first.path, self.first.live_restriction()))

    def test_explicit_denial_cannot_be_replaced_by_automatic_retry(self):
        self.first.set_live_restriction("HTTP 403")
        self.second.set_live_restriction("CAPTCHA")
        self.assertFalse(can_probe_map(self.second.path, self.second.live_restriction()))
        share_map_pause(*self.paths)
        self.assertEqual(self.first.live_restriction()["reason"], "HTTP 403")
        self.assertEqual(self.second.live_restriction()["reason"], "HTTP 403")

    def test_same_timestamp_tie_and_repeated_captcha_renewal(self):
        for store in (self.first, self.second):
            self.write(store, observed_at="2026-12-14T09:00:00Z", reason="CAPTCHA")
        self.assertTrue(can_probe_map(self.first.path, self.first.live_restriction()))
        self.assertFalse(can_probe_map(self.second.path, self.second.live_restriction()))
        share_map_pause(*self.paths)
        old = self.second.live_restriction()
        latest = self.write(self.first, observed_at="2026-12-14T09:01:00Z")
        share_map_pause(*self.paths)
        self.assertFalse(self.second.clear_live_restriction(old))
        self.assertEqual(self.second.live_restriction(), dict(latest, other_city=True))
        self.assertTrue(self.first.clear_live_restriction(latest))
        self.assertTrue(can_probe_map(self.second.path, self.second.live_restriction()))

    def test_unrelated_pilot_does_not_create_peer_and_bad_peer_blocks(self):
        self.first.set_live_restriction("CAPTCHA")
        record = self.first.live_restriction()
        unrelated = self.first.path.with_name("pilot.db")
        self.assertTrue(can_probe_map(unrelated, record))
        self.assertFalse(unrelated.exists())
        self.second.path.unlink()
        self.assertTrue(can_probe_map(self.first.path, record))
        share_map_pause(*self.paths)
        self.assertFalse(self.second.path.exists())
        self.second.path.write_bytes(b"not sqlite")
        self.assertFalse(can_probe_map(self.first.path, record))


class WatchdogResumeTests(unittest.TestCase):
    def test_map_pause_is_shared_once_without_sharing_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = [TelegramStore(Path(folder, name)) for name in ("first.db", "second.db")]
            for source, target in ((a, b), (b, a)):
                source.set_live_restriction("HTTP 429", retry_after="60")
                original = source.live_restriction()
                share_map_pause(a.path, b.path)
                self.assertEqual(target.live_restriction(), dict(original, other_city=True))
                self.assertTrue(target.clear_live_restriction(target.live_restriction()))
                share_map_pause(a.path, b.path)
                self.assertIsNone(target.live_restriction())
                self.assertEqual(source.live_restriction(), original)
                source.set_live_restriction("CAPTCHA")
                share_map_pause(a.path, b.path)
                self.assertEqual(target.live_restriction()["reason"], "CAPTCHA")
                source.clear_live_restriction(source.live_restriction())
                share_map_pause(a.path, b.path)
                self.assertIsNone(source.live_restriction())
                self.assertTrue(target.clear_live_restriction(target.live_restriction()))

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
        self.worker.pulse(BOT)  # Telegram is still serving commands during the pause.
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

    def test_map_stall_is_cancelled_by_pause_but_bot_remains_supervised(self):
        self.worker.pulse(BOT)
        self.assertEqual(self.parent.stalled(self.start + 250), "city_cycle")
        self.worker.pause()
        self.assertFalse(self.worker.restart_requested)
        self.assertIsNone(self.parent.stalled(self.start + 251))
        self.assertEqual(self.parent.stalled(self.start + 295), "telegram_loop")
        self.assertTrue(self.worker.restart_requested)
        self.worker.resume()
        self.assertFalse(self.worker.restart_requested)

    def test_control_only_start_guard_survives_attach_until_confirmed_resume(self):
        with worker_watchdog(require_pause=True) as (watchdog, env), patch.dict(os.environ, env):
            worker = WorkerProgress.attach()
            with closing(worker.shared):
                self.assertTrue(worker.require_pause)
                self.assertTrue(watchdog.paused)
                worker.resume()
                self.assertFalse(worker.require_pause)
                self.assertFalse(watchdog.paused)

    def test_control_only_child_rechecks_database_before_starting_any_scan(self):
        record = {"reason": "CAPTCHA", "observed_at": "2026-12-14T01:02:03+03:00"}
        for restriction, resume, expected in ((None, False, 2), (record, True, 2),
                                                (record, False, city_live.ManagedLiveExit.RESTRICTED)):
            handlers = Mock()
            handlers.store.live_restriction.return_value = restriction
            monitor = LiveMonitor(Mock(), None, None, Mock(), handlers, resume_live=resume)
            monitor.progress = Mock(require_pause=True)
            with patch("traffic_bot.live.asyncio.to_thread", side_effect=AssertionError("unexpected scan")):
                asyncio.run(monitor.start(Mock()))
            self.assertEqual(monitor.managed_exit, expected)
            self.assertIsNone(monitor.task)

    def test_paused_worker_timeout_requires_control_only_restart(self):
        self.worker.pause()
        worker = Mock(pid=1234)
        worker.wait.side_effect = [subprocess.TimeoutExpired("worker", 1), city_live.ManagedLiveExit.RESTRICTED]
        with (patch.object(city_live, "worker_watchdog", return_value=nullcontext((self.parent, {}))),
              patch.object(city_live.subprocess, "Popen", return_value=nullcontext(worker)),
              patch.object(city_live, "monotonic", return_value=self.start + 160)):
            self.assertEqual(city_live.run_worker([], Mock(exists=lambda: False)), city_live.RETRY_PAUSED_WORKER)

    def test_unresponsive_paused_worker_is_reaped_after_grace(self):
        self.worker.pause()
        worker = Mock(pid=1234)
        worker.wait.side_effect = [subprocess.TimeoutExpired("worker", 1) for _ in range(3)] + [1]
        stall = self.start + 160
        deadline = stall + city_live.GRACE_SECONDS
        with (patch.object(city_live, "worker_watchdog", return_value=nullcontext((self.parent, {}))),
              patch.object(city_live.subprocess, "Popen", return_value=nullcontext(worker)),
              patch.object(city_live, "monotonic", side_effect=[stall, deadline - 1, deadline, deadline + 1]),
              patch.object(city_live, "terminate_worker_tree", return_value=True) as terminate):
            self.assertEqual(city_live.run_worker([], Mock(exists=lambda: False)), city_live.RETRY_PAUSED_WORKER)
        terminate.assert_called_once_with(worker)
        self.assertEqual(worker.wait.call_count, 4)

    def test_paused_worker_exit_preserves_manual_and_terminal_outcomes(self):
        self.worker.pause()
        worker = Mock(pid=1234)
        with (patch.object(city_live, "worker_watchdog", return_value=nullcontext((self.parent, {}))),
              patch.object(city_live.subprocess, "Popen", return_value=nullcontext(worker))):
            for result in city_live.FINAL_EXIT_CODES:
                worker.wait.return_value = result
                self.assertEqual(city_live.run_worker([], Mock(exists=lambda: False)), result)
            worker.wait.return_value = 1
            self.assertEqual(city_live.run_worker([], Mock(exists=lambda: True)), city_live.ManagedLiveExit.STOPPED)
            self.assertEqual(city_live.run_worker([], Mock(exists=lambda: False)), city_live.RETRY_PAUSED_WORKER)


class SupervisorPauseTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.supervisor = city_live.pilot_supervisor(root / "test.db")
        self.db = self.enterContext(closing(sqlite3.connect(self.supervisor.database)))
        self.db.execute("CREATE TABLE telegram_settings(slot INTEGER PRIMARY KEY, live_restriction TEXT)")
        self.record = json.dumps({"reason": "HTTP 429", "observed_at": "2026-12-14T01:02:03+03:00",
                                  "retry_not_before": 2000000000})
        self.store(self.record)
        self.enterContext(patch.object(city_live, "START_DELAY", 0))
        self.launch = self.enterContext(patch.object(city_live, "run_worker"))

    def store(self, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO telegram_settings VALUES(1, ?)", (value,))

    def test_crash_restarts_only_telegram_without_replaying_resume(self):
        self.launch.side_effect = [city_live.RETRY_PAUSED_WORKER, 1, 0]
        self.assertEqual(city_live.supervise(True, supervisor=self.supervisor), 0)
        first, *retries = self.launch.call_args_list
        self.assertIn("--resume-live", first.args[0])
        self.assertFalse(first.kwargs["require_pause"])
        for retry in retries:
            self.assertNotIn("--resume-live", retry.args[0])
            self.assertTrue(retry.kwargs["require_pause"])

    def test_missing_pause_after_watchdog_signal_blocks_replacement(self):
        self.store(None)
        self.launch.return_value = city_live.RETRY_PAUSED_WORKER
        self.assertEqual(city_live.supervise(False, supervisor=self.supervisor), city_live.ManagedLiveExit.RESTRICTED)
        self.launch.assert_called_once()

    def test_only_first_manual_launch_may_delegate_missing_database_to_cli(self):
        supervisor = city_live.pilot_supervisor(self.supervisor.database.with_name("first-run.db"))
        self.launch.return_value = 1
        self.assertEqual(city_live.supervise(False, supervisor=supervisor), 2)
        self.launch.assert_called_once()
        self.assertFalse(self.launch.call_args.kwargs["require_pause"])
        self.assertFalse(supervisor.database.exists())
        self.launch.reset_mock()
        self.assertEqual(city_live.supervise(True, supervisor=supervisor), 2)
        self.launch.assert_not_called()

    def test_database_lock_on_crash_waits_locally_then_restores_only_controls(self):
        def run(*args, **kwargs):
            if self.launch.call_count == 1:
                self.db.execute("BEGIN EXCLUSIVE")
                return city_live.RETRY_PAUSED_WORKER
            return 0

        self.launch.side_effect = run
        with patch.object(city_live, "sleep", side_effect=lambda _: self.db.rollback()) as wait:
            self.assertEqual(city_live.supervise(False, supervisor=self.supervisor), 0)
        wait.assert_called_once_with(1)
        self.assertEqual(self.launch.call_count, 2)
        self.assertTrue(self.launch.call_args.kwargs["require_pause"])

    def test_stop_during_database_lock_prevents_launch(self):
        self.db.execute("BEGIN EXCLUSIVE")
        with patch.object(city_live, "sleep", side_effect=lambda _: self.supervisor.stop_file.touch()):
            self.assertEqual(city_live.supervise(False, supervisor=self.supervisor), city_live.ManagedLiveExit.STOPPED)
        self.launch.assert_not_called()

    def test_bad_or_unreadable_database_does_not_authorize_launch(self):
        for value in ("bad json", "null", "{}", '{"reason":"CAPTCHA","observed_at":1}'):
            self.store(value)
            self.assertEqual(city_live.supervise(False, supervisor=self.supervisor), 2)
        self.db.execute("DROP TABLE telegram_settings")
        self.assertEqual(city_live.supervise(False, supervisor=self.supervisor), 2)
        self.launch.assert_not_called()

    def test_pause_must_still_exist_after_backoff(self):
        self.launch.return_value = 1
        with patch.object(city_live, "saved_restriction", side_effect=[False, True, False]):
            self.assertEqual(city_live.supervise(False, supervisor=self.supervisor),
                             city_live.ManagedLiveExit.RESTRICTED)
        self.launch.assert_called_once()

    def test_ordinary_failure_restarts_map_and_stop_wins(self):
        self.store(None)

        def run(*args, **kwargs):
            if self.launch.call_count == 2:
                self.supervisor.stop_file.touch()
            return 1

        self.launch.side_effect = run
        self.assertEqual(city_live.supervise(False, supervisor=self.supervisor), city_live.ManagedLiveExit.STOPPED)
        self.assertEqual(self.launch.call_count, 2)
        self.assertFalse(any(call.kwargs["require_pause"] for call in self.launch.call_args_list))
