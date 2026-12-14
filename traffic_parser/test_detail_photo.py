"""Local scheduler checks. The browser boundary is fake, the queue is in-memory SQLite."""

import unittest
from dataclasses import asdict
from datetime import datetime, timezone
from threading import Event
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from experiments.traffic_canvas.core import SourceHalted
from experiments.traffic_canvas.state import event_store

from .detail_jobs import CityDetailJobs
from .detail_preview import DetailStep
from .history import ParserState
from .road_event_tiles import RoadEventCoverage
from .yandex import YandexMapAdapter, YandexMapsSource


class DetailPhotoTests(unittest.TestCase):
    def setUp(self):
        profile = SimpleNamespace(camera=None, close_selector=None, min_interval_ms=15_000,
                                  frame_interval_ms=2_000, osm_roads=None)
        self.adapter = YandexMapAdapter(profile)
        self.adapter.check_access = lambda page: self.adapter.check_halted()
        self.adapter.drain_vectors = Mock()
        controller = SimpleNamespace(adapter=self.adapter, reload_required=False,
                                     page=SimpleNamespace(is_closed=lambda: False))
        source = self.source = YandexMapsSource(controller, profile, 1000)
        source.timings.reset()
        source.area_id = "pilot"  # between frames, before the next overview is verified
        source.coverage_ids = {"overview:city"}
        source.road_event_batch = ("tiles", 1)
        self.vectors = {"matched"}
        source.tile_detection = SimpleNamespace(
            vectors=SimpleNamespace(photo_candidates=self.vectors.copy), pending=Mock(return_value=False))
        self.db = self.enterContext(event_store(":memory:"))
        self.state = ParserState(self.db, source.timings, "yandex_live")
        self.state.register({
            "trfev": "matched", "source": "yandex_live", "origin": "live", "confirmed": True,
            "observation_valid": True, "area_id": "overview:city", "card": {},
            "event_url": "https://yandex.com/maps/35/krasnodar/traffic/?trfev=matched",
            "location": {"address": None, "method": "map_overview_projection", "accuracy": "approximate",
                         "coordinates": {"latitude": 45.03, "longitude": 38.98}, "accuracy_m": 800},
        })
        self.assertTrue(self.state.queue_detail_preview("matched"))
        self.receipts = {"matched"}
        self.jobs = CityDetailJobs(source, self.state, self.receipts.copy, lambda e, loc: asdict(loc), None)
        self.addCleanup(self.jobs.close)
        self.window = SimpleNamespace(url="about:blank", is_closed=lambda: False,
                                      goto=Mock(return_value=None), close=Mock())

        def open_window():
            self.jobs.stepper.page = self.adapter.detail_page = self.window
            return True

        self.jobs.stepper.open = Mock(side_effect=open_window)

    def test_receipt_gets_first_shared_slot_before_routine_work(self):
        self.receipts.clear()
        self.jobs.service_before_capture()
        self.jobs.stepper.open.assert_not_called()
        self.receipts.add("matched")
        self.adapter.last_action = monotonic()
        self.jobs.service_before_capture()
        self.jobs.stepper.open.assert_not_called()
        self.adapter.last_action -= 16
        self.source.unread_overview_positions.add((10, 20))
        self.source.follow_sector_before_maintenance = lambda now: True
        self.jobs.service_before_capture(first_read_waiting=True)
        self.window.goto.assert_called_once()
        self.assertIn("trfev=matched", self.window.goto.call_args.args[0])
        self.assertIn("z=16", self.window.goto.call_args.args[0])
        self.assertEqual(self.jobs.attempt, 1)
        self.assertTrue(self.adapter.drain_vectors.called)
        self.jobs.service_before_capture()
        self.window.goto.assert_called_once()

    def test_continuous_hints_leave_one_slot_without_discarding_first_reads(self):
        self.source.tile_detection.pending.return_value = True
        self.jobs.service_before_capture()
        self.jobs.stepper.open.assert_not_called()
        self.jobs.photo_selected_at -= 31
        self.jobs.service_before_capture()
        self.window.goto.assert_called_once()
        self.assertTrue(self.source.tile_priority_pending())

    def test_recovery_and_access_stop_override_deadline(self):
        self.source.incomplete_recheck_at = monotonic()
        self.assertFalse(self.jobs._service_confirmed_photo(monotonic(), old_city_pins=False))
        self.jobs.photo_selected_at -= 60
        self.assertFalse(self.jobs._service_confirmed_photo(monotonic(), old_city_pins=False))
        self.source.incomplete_recheck_at = None
        self.adapter.halt("HTTP 429")
        with self.assertRaises(SourceHalted):
            self.jobs.service_before_capture()
        self.jobs.stepper.open.assert_not_called()

    def test_idle_budget_checks_same_card_without_second_navigation(self):
        self.jobs.service_before_capture()
        self.jobs.next_idle_capture = 0
        self.window.url = self.window.goto.call_args.args[0]
        with patch.object(self.jobs.stepper, "_capture", return_value=DetailStep("waiting")) as capture:
            self.assertFalse(self.source.service_photo_idle(monotonic() + 0.1))
            self.source.tile_detection.pending.return_value = True
            self.assertFalse(self.source.service_photo_idle(monotonic() + 1.5))
            self.source.tile_detection.pending.return_value = False
            self.assertTrue(self.source.service_photo_idle(monotonic() + 1.5))
            capture.assert_called_once()
        self.window.goto.assert_called_once()
        self.receipts.clear()
        self.jobs.next_idle_capture = 0
        self.assertFalse(self.source.service_photo_idle(monotonic() + 1.5))
        self.assertIsNone(self.source.service_photo_idle)

    def test_other_id_cannot_start_photo(self):
        self.receipts.clear()
        self.receipts.add("different")
        self.jobs.service_before_capture()
        self.jobs.stepper.open.assert_not_called()

    def _open_photo(self):
        self.jobs.service_before_capture()
        self.jobs.next_idle_capture = 0
        self.window.url = self.window.goto.call_args.args[0]
        geometry = {"width": 100, "height": 100, "anchorX": 50, "anchorY": 50,
                    "card": {"address": None, "shown_time": None, "description": None}}
        self.enterContext(patch("traffic_parser.detail_preview.read_card_geometry", return_value=geometry))
        return self.adapter.detail_road_event_tiles

    def test_idle_frame_encoded_then_stored_on_normal_cycle(self):
        from .__main__ import DEFAULT_TEMPLATE

        tiles = self._open_photo()
        version = datetime.now(timezone.utc).strftime("%Y.%m.%d.%H.%M.%S")
        tiles.inspect = Mock(return_value=RoadEventCoverage(
            "complete", 1, 1, 0, 0, (1,), monotonic() - 3, version))
        stop = Event()
        self.source.profile.refresh, self.source.profile.grid = "in_place", None
        self.source.road_event_required = {"tile"}
        self.source.tile_detection.poll = lambda: None
        self.source.tile_detection.has_images = lambda: False
        self.source._next_road_event_layer = lambda page: None
        self.source.controller.page.context = SimpleNamespace(wait_for_event=lambda *args, **kwargs: stop.set())
        with patch("traffic_parser.detail_preview.capture_card_png", return_value=DEFAULT_TEMPLATE.read_bytes()):
            self.source.wait_between_views(1.5, stop, wake_on_layer=True)
        self.jobs.stepper.photo.job.result(timeout=3)
        self.assertTrue(self.jobs.tick(full=False, observed_ids=(), removed_ids=()))
        row = self.db.execute("SELECT kind, image FROM parser_map_previews WHERE trfev='matched'").fetchone()
        self.assertEqual(row[0], "detail")
        self.assertTrue(row[1].startswith(b"\xff\xd8"))
        self.assertIsNone(self.source.service_photo_idle)
        self.window.goto.assert_called_once()

    def test_old_layer_timeout_keeps_retry_relative_to_navigation(self):
        started = time()
        with patch("traffic_parser.history.time", return_value=started):
            self._open_photo()
        self.jobs.stepper.navigated_at -= 41
        self.jobs.stepper.last_wait = "tiles_before_confirmed_view"
        with patch("traffic_parser.history.time", return_value=started + 41):
            self.assertTrue(self.source.service_photo_idle(monotonic() + 1.5))
            self.assertIsNone(self.state.next_detail_preview("overview:city", self.receipts, self.vectors))
        self.assertEqual(self.db.execute(
            "SELECT attempts, next_attempt_at, last_result FROM parser_detail_jobs").fetchone(),
            (1, started + 60, "timeout:tiles_before_confirmed_view"))
        with patch("traffic_parser.history.time", return_value=started + 60):
            self.assertEqual(self.state.next_detail_preview("overview:city", self.receipts, self.vectors)["trfev"],
                             "matched")
        self.window.goto.assert_called_once()

    def test_terminal_tile_failure_releases_window_without_publishing(self):
        tiles = self._open_photo()
        tiles.inspect = Mock(return_value=RoadEventCoverage("partial", 1, 0, 0, 1))
        self.assertTrue(self.source.service_photo_idle(monotonic() + 1.5))
        required, since = self.jobs.stepper.failed_tiles
        self.jobs.stepper.failed_tiles = required, since - 9
        self.jobs.next_idle_capture = 0
        self.assertTrue(self.source.service_photo_idle(monotonic() + 1.5))
        self.assertIsNone(self.source.service_photo_idle)
        self.assertIsNone(self.db.execute("SELECT image FROM parser_map_previews").fetchone())
        self.assertEqual(self.db.execute("SELECT last_result FROM parser_detail_jobs").fetchone(),
                         ("local_tile_transfer_failed",))
        self.window.goto.assert_called_once()
