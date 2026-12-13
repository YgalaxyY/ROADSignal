"""Verify independent action clocks and shared access protection."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

from experiments.traffic_canvas.core import SourceHalted

from .layer_clock import LayerClock
from .live_profile import LiveProfile
from .overview_archive import CityOverviewArchive
from .sector_plan import sector_profiles
from .sector_watch import SectorGroup
from .window_schedule import WindowSchedule
from .yandex import YandexMapAdapter


class WindowTests(unittest.TestCase):
    def setUp(self):
        profile = LiveProfile.load(Path(__file__).with_name("yandex-live.krasnodar-z12.toml"))
        adapter = self.adapter = YandexMapAdapter(profile)
        source = self.source = SimpleNamespace(controller=SimpleNamespace(adapter=adapter), profile=profile,
                                               layer_clock=LayerClock(), road_event_generation=datetime.now(timezone.utc),
                                               coverage_ids={"overview:city"}, tile_priority_pending=lambda _: False)
        self.group = SectorGroup(source, sector_profiles(profile, "six"), None)
        self.schedule = WindowSchedule(source, self.group, None)

    def attach(self, slot):
        page = Mock(url="about:blank")
        page.is_closed.return_value = False
        self.adapter._background_owners[slot] = object()
        setattr(self.adapter, slot + "_page", page)
        return page

    def test_clocks_follow_slots_even_when_page_replaced(self):
        city = Mock(url="about:blank")
        with patch("traffic_parser.yandex.time.monotonic", return_value=100):
            self.adapter.perform_action(city, Mock())
            for slot in ("sector", "east", "west", "center", "south", "detail"):
                page = self.attach(slot)
                self.assertTrue(self.adapter.action_ready(100, slot))
                self.adapter.perform_action(page, Mock())
                page.wait_for_timeout.assert_not_called()
                self.assertFalse(self.adapter.action_ready(114, slot))
                self.assertTrue(self.adapter.action_ready(115, slot))
        self.attach("east")
        self.assertFalse(self.adapter.action_ready(110, "east"))
        self.assertFalse(self.adapter.action_ready(110))
        self.adapter.independent_views = False
        self.assertFalse(self.adapter.action_ready(110, "another"))

    def test_busy_readers_do_not_reserve_peers_and_global_halt_stops_every_view(self):
        self.assertEqual(len(set(map(id, self.schedule.readers.values()))), 5)
        self.group.views["center"].frames = 1
        self.group._navigation_used(100, self.group.views["center"])
        self.adapter._window_actions["center"] = 100
        self.assertIsNotNone(self.group._target(100, exclude={"west", "east", "north"}))
        self.adapter.halt("HTTP 429", access_restriction="HTTP 429")
        with self.assertRaises(SourceHalted):
            self.schedule.advance()
        operation = Mock()
        with self.assertRaises(SourceHalted):
            self.adapter.perform_action(self.attach("south"), operation)
        operation.assert_not_called()

    def test_slow_center_does_not_block_initial_loads(self):
        self.assertEqual(self.group._target(100).name, "center")
        self.adapter._window_actions["center"] = 100
        self.assertEqual(self.group._target(101).name, "west")

    def test_no_second_follow_for_same_witnessed_generation(self):
        clock = self.source.layer_clock
        old = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)
        new = old.replace(minute=1)
        clock.observe("city", new, 100, 80)
        east = self.group.views["east"]
        east.navigated_at = 90
        east.latest_city_generation = new
        self.assertEqual(east._refresh_reason(old, 101), "newer_peer")
        clock.navigating("east", old, 101)
        self.assertIsNone(east._refresh_reason(old, 102))
        self.assertEqual(clock.catching_up("west", old, 102), 100)

    def test_partial_city_keeps_healthy_window_readers_until_old_version_expires(self):
        self.source.road_event_generation = None
        self.source.overview_refresh_generation = datetime.now(timezone.utc)
        self.assertTrue(self.schedule._active())
        self.source.overview_refresh_generation = datetime(2020, 1, 1, tzinfo=timezone.utc)
        self.assertFalse(self.schedule._active())

    def test_healthy_view_can_catch_up_without_reloading_on_every_peer_tile(self):
        clock = self.source.layer_clock
        old = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)
        new = old.replace(minute=1)
        east = self.group.views["east"]
        east.navigated_at = 55
        clock.observe("east", old, 60, 90)
        clock.observe("city", new, 100, 80)
        east.latest_city_generation = new
        self.assertIsNone(east._refresh_reason(old, 101))
        self.assertEqual(east._refresh_reason(old, 130), "newer_peer")
        clock.observe("east", new, 131, 111)
        self.assertIsNone(east._refresh_reason(new, 132))
        clock.observe("city", old.replace(minute=3), 133, 80)
        self.assertEqual(east._refresh_reason(new, 134), "newer_peer")

    def test_long_running_sector_waits_for_new_batch_and_cancels_unneeded_reload(self):
        clock = self.source.layer_clock
        old = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)
        new = old.replace(minute=1)
        east = self.group.views["east"]
        east.background.page = page = self.attach("east")
        east.navigated_at = 1
        east.version = old.strftime("%Y.%m.%d.%H.%M.%S")
        east.current_generation = old
        clock.observe("east", old, 60, 90)
        clock.observe("city", new, 100, 80)
        east.latest_city_generation = new
        self.assertIsNone(east._refresh_reason(old, 129))
        self.assertEqual(east._refresh_reason(old, 130), "newer_peer")
        east.refresh_requested_at = 130
        east._geometry = Mock(return_value={})
        east._batch = Mock(return_value=((new.strftime("%Y.%m.%d.%H.%M.%S"), (1,)), new, None))
        with patch("traffic_parser.sector_watch.monotonic", return_value=132):
            east.tick(allow_action=True, allow_frame=False, refresh_only=True)
        page.reload.assert_not_called()
        self.assertIsNone(east.refresh_requested_at)
        self.assertEqual(east.next_at, 132)

    def test_optional_reload_spacing_does_not_block_missing_window_or_capture(self):
        for view in self.group.views.values():
            view.next_at = 9999
        east, west, south = (self.group.views[k] for k in ("east", "west", "south"))
        east.background.page = self.attach("east")
        east.navigated_at, east.refresh_requested_at = 1, 100
        east.tick = Mock(return_value=None)
        east.next_at = 102
        self.schedule.next_routine_reload = 110
        west.next_at = 100
        west.tick = Mock()
        with patch("traffic_parser.window_schedule.monotonic", return_value=103) as clock:
            self.schedule.advance()
            west.tick.assert_called_once()
            east.tick.assert_called_once_with(allow_action=False, allow_frame=True, stop_event=None)
            east.next_at = west.next_at = 9999
            clock.return_value = 110
            self.schedule.advance()
            east.tick.assert_called_with(allow_action=True, allow_frame=False, refresh_only=True, stop_event=None)
            self.schedule.next_routine_reload = 169
            clock.return_value = 161
            self.schedule.advance()
            self.assertEqual(east.tick.call_count, 3)
            self.assertIsNone(south.background.page)

    def test_full_frame_health_and_local_recovery_are_independent(self):
        view = self.group.views["south"]
        view.background.page = page = self.attach("south")
        peer = self.attach("east")
        view.navigated_at = 90
        view.current_generation = self.source.road_event_generation
        version = view.version = view.current_generation.strftime("%Y.%m.%d.%H.%M.%S")
        captured = view.current_generation.isoformat()
        view._record_frame(100, captured, (version, (2,)), 0, 0)
        stats = SimpleNamespace(loaded=20, state="complete", version=version, revision=(2,))
        self.adapter.south_road_event_tiles.inspect = Mock(return_value=stats)
        self.assertEqual(view.health(101), {"state": "full", "version": version, "last_full_at": captured,
                                            "loaded": 20, "required": 20})
        stats.state, stats.loaded = "partial", 15
        self.assertEqual(view.health(102)["state"], "partial")
        self.assertEqual(view.health(102)["last_full_at"], captured)
        view.navigated_at = 184
        self.assertFalse(view.recover_stalled(189))
        self.assertEqual(view.health(190)["state"], "stalled")
        with patch("traffic_parser.sector_watch.monotonic", return_value=190):
            self.assertTrue(view.recover_stalled(190))
        self.assertEqual(view.health(191)["state"], "recovering")
        self.assertEqual(view.next_at, 214)
        self.assertFalse(view.recover_stalled(191))
        page.close.assert_called_once()
        peer.close.assert_not_called()

    def test_watchdog_cannot_restart_a_restricted_map(self):
        north = self.group.views["north"]
        north.background.page = page = self.attach("sector")
        north.navigated_at = north.waiting_for_full_since = 100
        self.adapter.halt("CAPTCHA", access_restriction="CAPTCHA")
        with self.assertRaises(SourceHalted):
            north.recover_stalled(200)
        page.close.assert_not_called()
        self.assertIsNone(north.recovery_since)

    def test_district_health_age_tracks_full_frame_not_a_partial_observation(self):
        view = self.group.views["west"]
        view.navigated_at = 100
        view.current_generation = datetime(2020, 1, 1, tzinfo=timezone.utc)
        version = view.version = "2020.01.01.00.00.00"
        view._record_frame(100, view.current_generation.isoformat(), (version, (1,)), 0, 0)
        stats = SimpleNamespace(loaded=45, state="complete", version=version, revision=(1,))
        self.adapter.west_road_event_tiles.inspect = Mock(return_value=stats)
        with patch("traffic_parser.sector_watch.monotonic", return_value=101):
            health = self.group.health()
        self.assertEqual(set(health), set(self.group.views))
        self.assertEqual(health["west"]["state"], "stale")
        self.assertEqual(health["east"]["state"], "starting")

    def test_south_archive_only_accepts_verified_frames_and_omits_urls(self):
        generation = self.source.road_event_generation
        snapshot = SimpleNamespace(camera={"zoom": 14, "overview_projection_verified": True,
                                           "url": "https://example.invalid/?secret=offline-key"},
                                   png=b"frame", observed_at=generation.isoformat(), captured_monotonic=10,
                                   application_ready=True, data_freshness="confirmed")
        with tempfile.TemporaryDirectory() as tmp:
            archive = CityOverviewArchive(Path(tmp) / "parser.db", sector="south")
            try:
                archive.observe(snapshot, "south", generation, {"state": "partial"}, (), ())
                self.assertIsNone(archive.previous)
                archive.observe(snapshot, "south", generation, {"state": "complete"}, (), ())
            finally:
                archive.close()
            path, = archive.directory.glob("city-*-z14.zip")
            self.assertLessEqual(path.stat().st_size, archive.max_bytes)
            with ZipFile(path) as saved:
                self.assertNotIn(b"offline-key", saved.read("frame.json"))

    def test_partial_window_keeps_local_reads_until_the_retry_is_due(self):
        west = self.group.views["west"]
        west.background.page = page = self.attach("west")
        west.navigated_at, west.partial_since, west.last_wait_log = 100, 103, 128
        west.retry_seconds = 60
        generation = self.source.road_event_generation
        tiles = frozenset(list(west.required)[:42])
        self.adapter.west_road_event_tiles = Mock()
        self.adapter.west_road_event_tiles.completed_tiles.return_value = tiles
        west._geometry = Mock(return_value={})
        west._batch = Mock(side_effect=lambda local=None: (("v", (1,)), generation, None)
                           if local else (None, None, "partial"))
        west._capture = Mock(return_value="local")
        with patch("traffic_parser.sector_watch.monotonic", return_value=129) as now:
            self.assertEqual(west.tick(allow_action=False, allow_frame=True, stop_event=None), "local")
            self.assertEqual(west._capture.call_args.kwargs["local_tiles"], tiles)
            self.assertIs(west.background.page, page)
            self.assertIsNone(west.current_generation)
            self.assertEqual(west.frames, 0)
            now.return_value = 158
            west.last_wait_log = 157
            west.tick(allow_action=False, allow_frame=True, stop_event=None)
            self.assertEqual(west.next_at, 160)
            page.close.assert_not_called()
            self.adapter._window_actions["west"] = 159
            now.return_value = 160
            self.assertEqual(west.tick(allow_action=False, allow_frame=True, stop_event=None), "local")
            page.close.assert_not_called()
            self.adapter._window_actions["east"] = 173
            now.return_value = 174
            west.tick(allow_action=False, allow_frame=True, stop_event=None)
            page.close.assert_called_once()
            self.assertEqual(west.next_at, 174)
            self.assertEqual(west.retry_seconds, 120)
