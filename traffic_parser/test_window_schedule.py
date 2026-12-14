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
        self.adapter._window_actions["center"] = 100
        self.assertIsNotNone(self.group._target(100, exclude={"west", "east", "north"}))
        self.adapter.halt("HTTP 429", access_restriction="HTTP 429")
        with self.assertRaises(SourceHalted):
            self.schedule.advance()
        operation = Mock()
        with self.assertRaises(SourceHalted):
            self.adapter.perform_action(self.attach("south"), operation)
        operation.assert_not_called()

    def test_long_card_chain_releases_sector_for_a_full_frame_without_losing_unread_hit(self):
        reader = self.schedule.readers["west"]
        snapshot = SimpleNamespace(camera={"sector_name": "west"}, captured_monotonic=100)
        hit = SimpleNamespace(x=220, y=1207, score=1, width=17, height=18)
        reader.frame = SimpleNamespace(snapshot=snapshot, hits=[hit])
        reader.sightings = {(hit.x, hit.y): SimpleNamespace(checked=False, attempted_at=float("-inf"))}
        previous = dict(cardLeft=10, cardTop=5, cardWidth=130, cardHeight=90)
        with patch("traffic_parser.sector_card.time.monotonic", return_value=146):
            self.assertFalse(reader._select(previous))
            self.assertFalse(reader.busy)
            snapshot.captured_monotonic = 146
            self.assertTrue(reader._select())
            self.assertTrue(reader.unread)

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
        east.navigated_at = 60
        clock.observe("east", old, 60, 90)
        clock.observe("city", new, 100, 80)
        east.latest_city_generation = new
        self.assertIsNone(east._refresh_reason(old, 101))
        # Neither the same generation on another page nor the city PNG
        # arriving later can restart the grace indefinitely.
        clock.observe("north", new, 149, 129)
        east.latest_city_at = 165
        self.assertIsNone(east._refresh_reason(old, 174))
        self.assertEqual(east._refresh_reason(old, 175), "newer_peer")
        clock.observe("east", new, 176, 156)
        self.assertIsNone(east._refresh_reason(new, 177))
        clock.observe("city", old.replace(minute=3), 178, 80)
        self.assertEqual(east._refresh_reason(new, 179), "newer_peer")

    def test_one_version_grace_for_healthy_image_without_vectors_has_a_deadline(self):
        east = self.group.views["east"]
        old = datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc)
        east.navigated_at = 1
        east.latest_city_generation, east.latest_city_at = old.replace(minute=1), 100
        east.last_full_batch = (old.strftime("%Y.%m.%d.%H.%M.%S"), (1,))
        for clock in (self.source.layer_clock, None):
            self.source.layer_clock = clock
            self.assertIsNone(east._refresh_reason(old, 165))
            self.assertEqual(east._refresh_reason(old, 175), "behind_city")
        east.latest_city_generation = old.replace(minute=2)
        self.assertEqual(east._refresh_reason(old, 101), "behind_city")

    def phased_south(self):
        # 14 Dec, 09:10 MSK. South's PNG was 07, city 08, but south
        # already received vector 09. Time zero is 09:07:00 MSK.
        clock = self.source.layer_clock
        png = datetime(2026, 12, 14, 6, 7, tzinfo=timezone.utc)
        city = self.source.road_event_generation = png.replace(minute=8)
        for view in self.group.views.values():
            view.next_at = 9999
        south = self.group.views["south"]
        south.background.page = self.attach("south")
        south.navigated_at = 78.988
        south.current_generation = png
        south.latest_city_generation = city
        south.last_frame_at = 216.15
        south.refresh_requested_at = 210.244
        clock.observe("south", png, 82.68, 82.68)
        clock.observe("east", city, 146.94, 86.94)
        clock.observe("south", png.replace(minute=9), 200.38, 80.38)
        return south

    def test_latest_vector_holds_only_a_healthy_pending_reload_and_preserves_its_age(self):
        south = self.phased_south()
        self.assertIsNone(self.group._target(224.196))
        west = self.group.views["west"]
        west.next_at = 225
        self.assertIs(self.group._target(225), west)
        self.group._navigation_used(225, west)
        west.next_at = 9999
        self.assertIsNone(self.group._target(239.999))
        self.assertIsNone(self.group._target(240.2))
        self.assertIs(self.group._target(240.244), south)
        self.assertEqual(south.refresh_requested_at, 210.244)

    def test_earlier_forecast_boundary_recovery_and_newer_peer_end_the_wait(self):
        south = self.phased_south()
        clock = self.source.layer_clock
        south.refresh_requested_at = 240
        self.assertIsNone(self.group._target(241))
        self.assertIs(self.group._target(clock.forecast - 5), south)
        self.group.boundary_view, self.group.boundary_until = south, 245
        self.assertIs(self.group._target(242), south)
        south.unavailable_since = 245
        self.assertIs(self.group._target(246), south)
        south.unavailable_since = None
        self.assertIsNone(self.group._target(247))
        clock.observe("west", south.current_generation.replace(minute=10), 248, 68)
        self.assertIs(self.group._target(248), south)

    def test_complete_new_batch_wakes_only_one_passive_capture_before_timer(self):
        east = self.group.views["east"]
        east.navigated_at, east.next_at = 95, 105
        old, fresh = ("old", (1,)), ("new", (2,))
        east.last_full_batch = old
        east.tick = Mock(return_value=None)
        east._batch = Mock(side_effect=[(None, None, "settling"), (old, None, None),
                                        (fresh, None, None), (fresh, None, None)])
        self.source.tile_priority_pending = lambda name: name == "east"
        self.group.next_navigation = 115
        with patch("traffic_parser.window_schedule.monotonic", return_value=101):
            self.assertFalse(self.schedule._capture(idle=False))
            self.assertFalse(self.schedule._capture(idle=False))
            self.assertTrue(self.schedule._capture(idle=False))
            east.tick.assert_called_once_with(allow_action=False, allow_frame=True, stop_event=None)
            self.assertEqual(east.next_at, 101)
            east.next_at = 106  # Missed capture. The same hint cannot spin.
            self.assertFalse(self.schedule._capture(idle=False))
            self.assertEqual(east.next_at, 106)
            self.assertEqual(self.group.next_navigation, 115)

    def test_long_running_sector_waits_for_new_batch_and_cancels_unneeded_reload(self):
        clock = self.source.layer_clock
        old = datetime(2020, 1, 1, tzinfo=timezone.utc)
        new = old.replace(minute=1)
        east = self.group.views["east"]
        east.background.page = page = self.attach("east")
        east.navigated_at = 1
        east.version = old.strftime("%Y.%m.%d.%H.%M.%S")
        east.current_generation = old
        clock.observe("east", old, 60, 90)
        clock.observe("city", new, 100, 80)
        east.latest_city_generation = new
        self.assertIsNone(east._refresh_reason(old, 174))
        self.assertEqual(east._refresh_reason(old, 175), "newer_peer")
        east.refresh_requested_at = 175
        east._geometry = Mock(return_value={})
        east._batch = Mock(return_value=((new.strftime("%Y.%m.%d.%H.%M.%S"), (1,)), new, None))
        with patch("traffic_parser.sector_watch.monotonic", return_value=177):
            east.tick(allow_action=True, allow_frame=False, refresh_only=True)
        page.reload.assert_not_called()
        self.assertIsNone(east.refresh_requested_at)
        self.assertEqual(east.next_at, 177)
        self.source.road_event_generation = new
        east._capture = Mock(return_value="frame")
        # The next passive capture must not instantly queue another
        # stationary-layer reload merely because the page itself is old.
        with patch("traffic_parser.sector_watch.monotonic", return_value=178) as now:
            self.assertEqual(east.tick(allow_action=False, allow_frame=True), "frame")
            self.assertIsNone(east.refresh_requested_at)
            now.return_value = 297
            east.tick(allow_action=False, allow_frame=True)
            self.assertIsNone(east.refresh_requested_at)
            now.return_value = max(east.next_at, 300)
            east.tick(allow_action=False, allow_frame=True)
            self.assertEqual(east.refresh_requested_at, now.return_value)

    def test_load_spacing_allows_capture_card_vector_and_photo(self):
        for view in self.group.views.values():
            view.next_at = 9999
        east, west, south = (self.group.views[k] for k in ("east", "west", "south"))
        east.background.page = self.attach("east")
        east.navigated_at, east.refresh_requested_at = 1, 100
        east.tick = Mock(return_value=None)
        east.next_at = 102
        self.group._navigation_used(100, south)
        west.next_at = 100
        west.recovery_since = 1
        west.tick = Mock(side_effect=lambda **kw: self.adapter._window_actions.update(west=115))
        self.adapter.drain_vectors = Mock()
        reader = self.schedule.readers["north"] = Mock(busy=True)
        with patch("traffic_parser.window_schedule.monotonic", return_value=103) as clock:
            self.schedule.advance()
            reader.step.assert_called_once_with(allow_action=True, stop_event=None)
            self.adapter.drain_vectors.assert_called()
            self.assertTrue(self.adapter.action_ready(103, "detail"))
            self.assertTrue(self.adapter.action_ready(103))
            west.tick.assert_not_called()
            east.tick.assert_called_once_with(allow_action=False, allow_frame=True, stop_event=None)
            east.next_at = 9999
            clock.return_value = 115
            self.schedule.advance()
            west.tick.assert_called_once()
            west.next_at = 9999
            self.group.boundary_view, self.group.boundary_until = east, 200
            clock.return_value = 129.99
            self.schedule.advance()
            self.assertEqual(east.tick.call_count, 1)
            clock.return_value = 130
            self.schedule.advance()
            east.tick.assert_called_with(allow_action=True, allow_frame=False, refresh_only=True, stop_event=None)
            self.assertIsNone(south.background.page)

    def test_five_openings_staggered_even_if_first_paint_is_slow(self):
        started = []
        with patch("traffic_parser.window_schedule.monotonic", return_value=100) as clock:
            def open_view(view, **kwargs):
                started.append((view.name, clock.return_value))
                view.navigated_at = self.adapter._window_actions[view.slot] = clock.return_value
                view.background.page = self.attach(view.slot)
                view.next_at = 9999

            for view in self.group.views.values():
                view.tick = Mock(side_effect=lambda view=view, **kw: open_view(view, **kw))
            for now in range(100, 161):
                clock.return_value = now
                self.schedule.advance()
        self.assertEqual(started, list(zip(self.group.views, range(100, 161, 15))))

    def test_repeated_recovery_and_boundary_preferences_cannot_starve_other_views(self):
        center = self.group.views["center"]
        center.recovery_since = 1
        served = []
        for now in range(100, 251, 15):
            self.group.boundary_view, self.group.boundary_until = center, now + 30
            target = self.group._target(now)
            served.append(target.name)
            self.group._navigation_used(now, target)
            if target is not center:
                target.next_at = 9999
            self.assertIsNone(self.group._target(now + 14.99))
        self.assertEqual(set(served[:8]), set(self.group.views))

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

    def test_watchdog_keeps_verified_partial_west_until_its_navigation_slot(self):
        # 14 Dec, 18:12:49. The west view produced local frames with a
        # readable card, then closed at +92 s with 88 s left in backoff.
        west = self.group.views["west"]
        west.background.page = page = self.attach("west")
        page.url = self.source.profile.url
        west.navigated_at = west.waiting_for_full_since = 100
        west.partial_since, west.last_local_at, west.retry_seconds = 106, 166, 180
        with patch.object(self.adapter, "check_access") as access:
            self.assertFalse(west.recover_stalled(192))
            access.assert_called_once_with(page)
            self.assertTrue(west.stalled(192))
            self.assertIsNone(west.navigation_wait_since(279))
            west.last_local_at = 274
            self.assertFalse(west.recover_stalled(280))
            self.assertEqual(west.navigation_wait_since(280), 280)
            page.close.assert_not_called()
            # Even a stream of fresh local hints cannot suppress recovery forever.
            west.last_local_at = 338
            with patch("traffic_parser.sector_watch.monotonic", return_value=340):
                self.assertTrue(west.recover_stalled(340))
                self.assertEqual(west.next_at, 340)
            page.close.assert_called_once()

    def test_transient_dom_timeout_does_not_inherit_duration_of_partial_west(self):
        west = self.group.views["west"]
        west.background.page = page = self.attach("west")
        west.navigated_at = west.waiting_for_full_since = 100
        west.partial_since = west.unavailable_since = 102
        west.last_wait_log = 140
        west.retry_seconds = 180
        west._geometry = Mock(side_effect=[{}, None, {}])
        west.window_issue = "map_dom_timeout"
        west._batch = Mock(return_value=(None, None, "partial"))
        with patch("traffic_parser.sector_watch.monotonic", return_value=145) as now:
            west.tick(allow_action=False, allow_frame=True)
            self.assertIsNone(west.unavailable_since)
            now.return_value = 151
            west.tick(allow_action=False, allow_frame=True)
            self.assertEqual(west.unavailable_since, 151)
            self.assertEqual(west.partial_since, 102)
            now.return_value = 158
            west.tick(allow_action=False, allow_frame=True)
            self.assertIsNone(west.unavailable_since)
            self.assertEqual(west.retry_seconds, 180)
            page.close.assert_not_called()

    def test_watchdog_does_not_destroy_a_full_batch_before_capture(self):
        east = self.group.views["east"]
        east.background.page = page = self.attach("east")
        page.url = self.source.profile.url
        east.navigated_at = east.waiting_for_full_since = 100
        east.next_at = 194
        batch = ("fresh", (54,))
        east._batch = Mock(return_value=(batch, self.source.road_event_generation, None))
        with patch.object(self.adapter, "check_access"):
            self.assertFalse(east.recover_stalled(190))
            self.assertEqual(east.next_at, 190)
            self.assertEqual(east.frames, 0)
            east.next_at = 196
            self.assertFalse(east.recover_stalled(191))
            self.assertEqual(east.next_at, 196)
            page.close.assert_not_called()

    def test_partial_watchdog_leaves_new_marker_priority_without_repeat_clicks(self):
        west = self.group.views["west"]
        west.background.page = self.attach("west")
        west.navigated_at = west.waiting_for_full_since = 100
        west.partial_since, west.last_local_at, west.retry_seconds = 106, 188, 180
        west.tick = Mock(return_value=object())
        reader = self.schedule.readers["west"] = Mock(busy=False)
        with patch("traffic_parser.window_schedule.monotonic", return_value=192):
            self.assertIsNone(west.navigation_wait_since(192))
            self.assertTrue(self.schedule._capture(idle=False))
            reader.offer_pending.assert_called_once_with(west.frame_is_current, first_only=True)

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
            self.assertEqual(west.tick(allow_action=False, allow_frame=True, stop_event=None), "local")
            page.close.assert_not_called()
            self.assertEqual(west.navigation_wait_since(174), 174)
            replacement = Mock()
            replacement.is_closed.return_value = False

            def open_replacement():
                west.background.page = replacement
                return True

            west.background.open = Mock(side_effect=open_replacement)
            west._navigate = Mock()
            now.return_value = 188
            west.tick(allow_action=True, allow_frame=False, refresh_only=True)
            page.close.assert_called_once()
            west._navigate.assert_called_once_with(replacement, None)
            self.assertEqual(west.next_at, 188)
            self.assertEqual(west.retry_seconds, 120)

    def test_partial_window_recovers_naturally_while_waiting_for_its_slot(self):
        west = self.group.views["west"]
        west.background.page = page = self.attach("west")
        west.navigated_at, west.partial_since = 100, 103
        generation = self.source.road_event_generation
        west._geometry = Mock(return_value={})
        west._batch = Mock(return_value=(("new", (1,)), generation, None))
        with patch("traffic_parser.sector_watch.monotonic", return_value=140):
            self.assertEqual(west.navigation_wait_since(140), 130)
            west.tick(allow_action=True, allow_frame=False, refresh_only=True)
            self.assertIsNone(west.navigation_wait_since(140))
            self.assertEqual(west.next_at, 140)
            page.close.assert_not_called()
            page.reload.assert_not_called()
