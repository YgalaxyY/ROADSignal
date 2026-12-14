"""Replay local browser callbacks with a temporary in-memory database."""

import time
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from experiments.traffic_canvas.core import Processor
from experiments.traffic_canvas.state import event_store
from experiments.traffic_canvas.probe import Location

from .browser import Measurements
from .detail_preview import DetailPreviewStepper, _required_tiles
from .geo import PairedLocation, restore_location, vector_margin_m, verified_overview_location
from .history import ParserState
from .layer_clock import LayerClock
from .live_profile import Camera, LiveProfile
from .road_event_tiles import ROAD_EVENT_TILE_HOST, RoadEventTile, RoadEventTiles, TileTiming
from .road_event_vector import VectorAccident
from .sector_refine import SectorRefinement
from .tile_detection import PAD, SIDE, _Camera
from .vector_alerts import VectorAlerts, tile_point
from .yandex import YandexMapsSource


class LayerClockTests(unittest.TestCase):
    def setUp(self):
        self.clock = LayerClock()
        self.png = datetime(2026, 12, 14, 12, 2, tzinfo=timezone.utc)
        for i in range(3):
            self.clock.observe("city", self.png.replace(minute=i), 80 + i * 60, 80)

    def test_regular_check_waits_for_next_batch_instead_of_spending_its_only_slot_early(self):
        # A check at 245 would lock out the predicted receipt at 260 until 275.
        self.assertEqual(self.clock.city_deadline(self.png, 230, 245, 15), 257.5)
        self.clock.navigating("city", self.png, 258)
        self.assertEqual(self.clock.city_deadline(self.png, 288, 259, 15), 288)

    def test_peer_arrival_and_irregular_period_override_city_plan(self):
        self.assertEqual(self.clock.city_deadline(self.png, 210, 210, 15), 240)
        self.clock.observe("west", self.png.replace(minute=3), 250, 70)
        self.assertEqual(self.clock.city_deadline(self.png, 260, 251, 15), 250)
        self.assertIsNone(self.clock.city_target(self.png))
        delayed = self.png.replace(minute=5)
        self.clock.observe("city", delayed, 380, 80)
        self.assertEqual(self.clock.city_deadline(delayed, 410, 390, 15), 410)

    def parked_source(self):
        profile = SimpleNamespace(overview=True, refresh="in_place", grid=None, osm_roads=None,
                                  min_interval_ms=15000, frame_interval_ms=2000)
        ctrl = Mock(reload_required=False)
        ctrl.adapter.action_ready.return_value = True
        source = YandexMapsSource(ctrl, profile, 1000, early_overview_refresh=True, direct_overview_reads=True)
        source.layer_clock = self.clock
        source.overview_refresh_generation = source.road_event_generation = self.png
        source.stale_recheck_at = 230
        source.snapshot = Mock(captured_monotonic=244)
        source.road_event_batch = ("city", (1,))
        source.overview_card_box = {"x": 1}
        source.parked_overview_card = dict(switches=0, position=(100, 100), clean_overview=dict(
            batch=source.road_event_batch, captured_at=225, unread_sightings={}))
        source.clear_parked_overview_card = Mock()
        source.refresh_from_parked_overview = Mock(return_value=False)
        return source

    def test_wait_for_one_navigation_only_and_reveal_hidden_hits_immediately(self):
        source = self.parked_source()
        with patch("traffic_parser.yandex.time.monotonic", return_value=245) as now:
            source.select_candidates([], None, None, paced=True)
            source.clear_parked_overview_card.assert_not_called()
            source.parked_unread_positions = Mock(return_value={(12, 25)})
            source.select_candidates([], None, None, paced=True)
            source.clear_parked_overview_card.assert_called_once()
            source = self.parked_source()
            now.return_value = 258
            source.select_candidates([], None, None, paced=True)
            source.refresh_from_parked_overview.assert_called_once_with(258)

    def test_keep_card_never_hides_a_new_batch_or_delays_a_due_removal(self):
        source = self.parked_source()
        source.removal_recheck_at = 251
        self.assertFalse(source.keep_card_until_refresh(245, 15))
        source.removal_recheck_at = None
        source.road_event_batch = ("city", (2,))
        self.assertFalse(source.keep_card_until_refresh(245, 15))


class TileTimingTests(unittest.TestCase):
    def test_selected_card_can_use_current_matching_close_up_only(self):
        source = Mock()
        stepper = DetailPreviewStepper(source, location_only=True)
        tracker = self.tracker = RoadEventTiles()
        stepper.adapter.detail_road_event_tiles = tracker
        key = RoadEventTile(39870, 23620, 16)
        hit = VectorAccident("selected", 128, 128, None)
        point = tile_point(key, hit)
        camera = Camera(point.latitude, point.longitude, 16)
        geometry = dict(width=1200, height=800, anchorX=600, anchorY=400, card={"address": None})
        tracker.detail_vectors = _required_tiles(geometry, camera)
        self.assertIn(key, tracker.detail_vectors)
        stepper.navigated_at = time.monotonic()
        response = self.transfer(key)
        stepper.adapter.detail_page = stepper.page = response.request.frame.page
        stepper.target = SimpleNamespace(identifier="selected", location=Location(
            None, point, "map_overview_projection", "approximate", 800))
        stepper.layer_probe = ("complete", 1, 1, self.version)

        def proof(*items, anchor=600):
            stepper.decoded_detail.clear()
            with patch("traffic_parser.detail_preview.decode_events", return_value=items):
                return stepper._detail_vector(dict(geometry, anchorX=anchor), camera, time.monotonic() + 1)

        result = proof(hit)
        self.assertEqual(result[2].method, "map_detail_vector")
        self.assertEqual(result[2].accuracy_m, 30)
        self.assertEqual(proof(hit, anchor=620)[2].accuracy_m, 100)
        self.assertAlmostEqual(result[3], 0, places=1)
        self.assertIsNone(proof(VectorAccident("neighbour", 128, 128, None)))
        self.assertIsNone(proof(hit, hit))
        self.assertIsNotNone(proof(hit, VectorAccident("selected", 128, 128, "lane", 1)))
        self.assertIsNone(proof(hit, VectorAccident("selected", 128, 130, "lane", 1)))
        self.assertIsNone(proof(hit, anchor=652))
        stepper.layer_probe = ("complete", 1, 1, "other")
        self.assertIsNone(proof(hit))
        stepper.layer_probe = ("complete", 1, 1, self.version)
        tracker.reset()
        self.assertIsNone(proof(hit))

    def test_pair_requires_two_matching_selected_card_anchors_and_scales(self):
        stepper = DetailPreviewStepper(Mock(), location_only=True)
        stepper.target = SimpleNamespace(identifier="selected")
        stepper.layer_probe = ("complete", 1, 1, self.version)
        point = tile_point(RoadEventTile(39870, 23620, 16), VectorAccident("selected", 128, 128, None))
        location = Location(None, point, "map_detail_vector", "approximate", 30)
        def verify(z, offset):
            return stepper._corroborate_detail(Camera(point.latitude, point.longitude, z), location, offset)
        self.assertIs(verify(17, 1), location)
        self.assertIs(verify(16, 1), location)
        self.assertIs(verify(17, 7), location)
        stepper.target.identifier = "neighbour"
        self.assertIs(verify(17, 1), location)
        stepper.target.identifier = "selected"
        pair = verify(17, 1)
        self.assertIsInstance(pair, PairedLocation)
        self.assertEqual(restore_location(asdict(pair)), pair)
        stepper._reset_capture()
        stepper.layer_probe = ("complete", 1, 1, self.version)
        self.assertIs(verify(17, 1), location)

    def test_close_up_checks_pixels_after_offering_same_vector_once_per_revision(self):
        source = Mock()
        stepper = DetailPreviewStepper(source, location_only=True)
        camera = Camera(45.1, 38.98, 17)
        stepper.target = SimpleNamespace(identifier="selected", card={}, coarse=False)
        stepper._actual_camera = Mock(return_value=camera)
        stepper._projection_matches = Mock(return_value=True)
        stepper._fresh_tiles = Mock(return_value=1)
        stepper.layer_probe = ("complete", 1, 1, "current")
        proof = (Mock(), Mock(), Mock(), 1)
        stepper._detail_vector = Mock(return_value=proof)
        geometry = dict(width=1200, height=800, left=0, top=0, anchorX=600, anchorY=400,
                        card={"address": None, "shown_time": None})
        with (patch("traffic_parser.detail_preview.read_card_geometry", return_value=geometry),
              patch("traffic_parser.detail_preview.capture_card_png", return_value=b"x") as ordinary,
              patch("traffic_parser.detail_preview._capture_marker_clip", return_value=b"x") as unobscured,
              patch("traffic_parser.detail_preview.decode_image"),
              patch("traffic_parser.detail_preview._matched_hit", return_value=None)):
            def sample():
                return stepper._capture(time.monotonic() + 1, None, None)

            self.assertIs(sample().location, proof[2])
            self.assertEqual([sample().state for _ in range(3)], ["waiting"] * 3)
            self.assertEqual(sample().reason, "selected_marker_unverified_z17")
            self.assertEqual((ordinary.call_count, unobscured.call_count), (2, 2))
            self.assertEqual(stepper._detail_vector.call_count, 1)
            stepper._fresh_tiles.return_value = 2
            self.assertIs(sample().location, proof[2])

    def setUp(self):
        profile = LiveProfile.load(Path(__file__).with_name("yandex-live.krasnodar-z12.toml"))
        self.tracker = RoadEventTiles()
        self.tracker.watch_vectors = True
        self.view = _Camera("city", self.tracker, profile, Mock())
        self.key = RoadEventTile(int(self.view.cx // SIDE), int(self.view.cy // SIDE), 12)
        self.version = datetime.now(timezone.utc).strftime("%Y.%m.%d.%H.%M.%S")
        source = Mock(profile=profile, coverage_ids={"overview:city"})
        source.controller.adapter._tiles_for_page.return_value = self.tracker
        self.processor = Mock()
        self.alerts = VectorAlerts(source, Mock(), self.processor, lambda: True, lambda _: True, Mock())
        self.alerts.state.has_seen.return_value = False

    def transfer(self, key, *, image=None, timing=None, status=200, failed=False, mime=None):
        request = Mock(resource_type="fetch" if image is None else "image", timing=timing,
                       url=f"https://{ROAD_EVENT_TILE_HOST}/2.x/tiles?l=trfe&x={key.x}&y={key.y}"
                           f"&z={key.z}&v={self.version}&secret=not-for-logs")
        request.frame.page.is_closed.return_value = False
        self.tracker.request_started(request)
        mime = mime or ("application/x-protobuf" if image is None else "image/png")
        response = Mock(request=request, status=status, headers={"content-type": mime}, from_service_worker=False)
        response.body.return_value = b"\x08\x08" if image is None else cv.imencode(".png", image)[1].tobytes()
        self.tracker.response_received(response)
        if failed:
            self.tracker.request_failed(request)
        else:
            self.tracker.request_finished(request)
        return response

    def observe_vectors(self, *events):
        self.transfer(self.key)
        with patch("traffic_parser.vector_alerts.decode_events", return_value=events):
            self.alerts.receive(self.view)
        self.alerts.flush()

    def test_precision_requires_a_consistent_point_and_exact_id(self):
        self.assertEqual([vector_margin_m(z, 45.03) for z in range(11, 16)], [136, 68, 34, 30, 30])
        self.alerts.source.name = "yandex_live"
        self.observe_vectors(VectorAccident("id", 100, 120, None), VectorAccident("id", 100, 120, None, 1))
        self.processor.record_detail_card.assert_called_once()
        reply, source, observation, location, _ = self.processor.record_detail_card.call_args.args
        self.assertEqual(location.accuracy_m, 68)
        self.assertEqual(observation["vector_signal"]["point"], reply["overview_point"])
        event = dict(reply, **observation, source=source, confirmed=True, observation_valid=True)
        self.assertEqual(verified_overview_location(event)["accuracy_m"], 68)
        view = event["map_observation"]
        for invalid in (dict(trfev="other"), dict(map_observation={"vector": True}),
                        dict(overview_point=dict(event["overview_point"], longitude=39.1)),
                        dict(data_freshness="stale"), dict(map_observation=dict(view, zoom=13))):
            self.assertEqual(verified_overview_location({**event, **invalid})["accuracy_m"], 800)

    def test_conflicting_points_keep_photo_signal_and_require_coarse_checks(self):
        hit = VectorAccident("id", 128, 128, None)
        other = VectorAccident("id", 130, 128, None, 1)
        self.alerts.accept = lambda event: event["overview_point"]["longitude"] <= tile_point(self.key, hit).longitude
        self.observe_vectors(hit, other)
        self.processor.record_detail_card.assert_not_called()
        self.assertEqual(self.alerts.photo_candidates(), {"id"})
        self.alerts.accept = lambda event: True
        self.observe_vectors(hit, other)
        self.processor.record_detail_card.assert_called_once()
        self.assertEqual(self.processor.record_detail_card.call_args.args[3].accuracy_m, 800)
        self.assertNotIn("vector_point", self.processor.record_detail_card.call_args.args[0]["map_observation"])

    def waiting_card(self, *, sector=False):
        timings = Measurements()
        timings.reset()
        state = ParserState(self.enterContext(event_store(":memory:")), timings, "yandex_live")
        hit = VectorAccident("id", 128, 128, None)
        point = asdict(tile_point(self.key, hit))
        earlier = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        state.register(dict(
            trfev=hit.identifier, source="yandex_live", origin="live", observation_valid=True,
            confirmed=True, confirmed_at=earlier, observed_at=earlier, data_freshness="confirmed",
            overview_point=point, road_event_generation=earlier, area_id="overview:city",
            map_observation={"detail_only": True, "needs_overview_location": True, "sector": "west"}
                            if sector else {},
            location=dict(method="map_overview_projection", coordinates=point, accuracy_m=800),
            card=dict(title="ДТП", shown_time="2 минуты назад", description="Левый ряд"),
        ))
        self.alerts.state = state
        self.alerts.source.name = "yandex_live"
        self.alerts.source.road_event_generation = None
        self.alerts.pending = state.active_event
        self.alerts.accept = lambda e: e["location"]["accuracy_m"] <= 70
        self.alerts.on_refined = Mock()
        self.alerts.processor = Processor(Mock(), state, Mock(), on_confirmed=self.alerts.on_refined,
                                          fast_overview_preview=self.alerts.accept)
        return state, hit

    def test_fresh_vector_refines_a_waiting_city_card_once_without_resetting_card_time(self):
        state, hit = self.waiting_card()
        prior = state.active_event(hit.identifier)
        self.observe_vectors(hit)
        refined = state.active_event(hit.identifier)
        self.assertEqual(refined["location"]["accuracy_m"], 68)
        self.assertEqual(refined["location"]["coordinates"], refined["vector_signal"]["point"])
        self.assertEqual(refined["card"]["shown_time"], prior["card"]["shown_time"])
        self.assertEqual(refined["card_time_read_at"], prior["card_time_read_at"])
        self.assertEqual(refined["confirmed_at"], prior["confirmed_at"])
        self.assertEqual(verified_overview_location(refined)["accuracy_m"], 68)
        self.observe_vectors(hit)
        self.alerts.on_refined.assert_called_once_with(refined)
        self.alerts.detail_jobs.note_sector_confirmation.assert_called_once_with(hit.identifier)

    def test_refined_sector_card_already_published_by_processor_is_not_replayed(self):
        state, hit = self.waiting_card(sector=True)
        self.observe_vectors(hit)
        self.assertEqual(state.active_event("id")["location"]["accuracy_m"], 68)
        self.alerts.on_refined.assert_called_once()
        self.alerts.detail_jobs.note_sector_confirmation.assert_called_once_with(hit.identifier)

    def test_rejected_vector_is_not_a_new_sighting_or_delivery(self):
        state, hit = self.waiting_card()
        original = state.active_event("id")
        self.alerts.accept = lambda event: False
        self.alerts.rejection = lambda key, event: "outside_live_boundary"
        self.observe_vectors(hit)
        current = state.active_event("id")
        check = current.pop("boundary_check")
        self.assertEqual(check["reason"], "outside_live_boundary")
        self.assertEqual(check["proof"]["trfev"], "id")
        self.assertEqual(check["radius_m"], 68)
        self.assertEqual(original, current)
        self.alerts.on_refined.assert_not_called()
        self.assertFalse(state.note_boundary_check(current, check))
        self.alerts.accept = lambda event: True
        self.version = (datetime.now(timezone.utc) - timedelta(seconds=1)).strftime("%Y.%m.%d.%H.%M.%S")
        self.observe_vectors(hit)
        self.alerts.on_refined.assert_not_called()

    def test_no_revival_from_old_vector_removed_or_non_pending_id(self):
        state, hit = self.waiting_card()
        self.alerts.source.road_event_generation = datetime.now(timezone.utc) + timedelta(seconds=1)
        self.observe_vectors(hit)
        self.alerts.source.road_event_generation = None
        self.alerts.pending = lambda _: None
        self.observe_vectors(hit)
        self.alerts.pending = state.active_event
        self.observe_vectors(VectorAccident("id", 190, 128, None))
        self.assertEqual(state.active_event("id")["location"]["accuracy_m"], 800)
        with state.database:
            state.database.execute("UPDATE parser_events SET status='REMOVED' WHERE trfev='id'")
        self.observe_vectors(hit)
        self.assertIsNone(state.active_event("id"))
        self.alerts.on_refined.assert_not_called()

    def test_verified_startup_city_keeps_current_signal_through_queue_handoff(self):
        self.alerts.source.controller.adapter.grid_projection_verified = True
        self.transfer(self.key)
        finished = self.tracker.ready_vectors[self.key][2].finished_monotonic
        self.alerts.ready = lambda: False
        with patch("traffic_parser.vector_alerts.monotonic", return_value=finished + 29.77), \
                patch("traffic_parser.vector_alerts.decode_events", return_value=[VectorAccident("id", 128, 128, None)]):
            self.alerts.receive(self.view)
            self.alerts.flush()
        self.processor.record_detail_card.assert_not_called()
        self.alerts.ready = lambda: True
        with patch("traffic_parser.vector_alerts.monotonic", return_value=finished + 30.03):
            self.alerts.flush()
            self.alerts.flush()
        self.processor.record_detail_card.assert_called_once()

    def test_projection_handoff_is_bounded_and_only_for_first_verified_city_layer(self):
        first = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.alerts.initial_city_layer = first
        adapter = self.alerts.source.controller.adapter
        slot = ("city", self.key)
        with patch("traffic_parser.vector_alerts.monotonic", return_value=100):
            adapter.grid_projection_verified = False
            self.assertFalse(self.alerts._fresh(slot, first, 69))
            adapter.grid_projection_verified = True
            self.assertTrue(self.alerts._fresh(slot, first, 69))
            self.assertFalse(self.alerts._fresh(slot, first, 64))
            self.assertFalse(self.alerts._fresh(("west", self.key), first, 69))
            self.assertFalse(self.alerts._fresh(slot, first + timedelta(seconds=1), 69))
            self.alerts.last_layer["city"] = first + timedelta(seconds=1)
            self.assertFalse(self.alerts._fresh(slot, first, 69))

    def test_browser_timing_reaches_each_id_and_is_distinct_from_callbacks(self):
        start = int(time.time()) - 1
        timing = dict(startTime=start * 1000, requestStart=10, responseStart=25, responseEnd=125)
        events = [VectorAccident(f"event-{i}", 128, 128, None, i) for i in range(2)]
        response = self.transfer(self.key, timing=timing)
        with patch("traffic_parser.vector_alerts.decode_events", return_value=events), \
                self.assertLogs("traffic_parser.vector_alerts", "INFO") as logs:
            self.alerts.receive(self.view)
            self.alerts.flush()
        response.body.assert_called_once()
        self.assertNotIn("not-for-logs", str(logs.output))
        self.assertIn("timing_source=browser", logs.output[0])
        self.assertEqual(self.processor.record_detail_card.call_count, len(events))
        for i, call in enumerate(self.processor.record_detail_card.call_args_list):
            signal = call.args[2]["vector_signal"]
            self.assertEqual(call.args[0]["trfev"], events[i].identifier)
            self.assertEqual(signal["feature_index"], i)
            self.assertEqual(signal["tile"], f"12/{self.key.x}/{self.key.y}")
            self.assertEqual(signal["timing_source"], "browser")
            for name, offset in (("request_started_at", 0), ("request_sent_at", .010),
                                 ("response_started_at", .025), ("response_finished_at", .125)):
                self.assertEqual(datetime.fromisoformat(signal[name]).timestamp(), start + offset)
            stamps = [datetime.fromisoformat(signal[name]) for name in (
                "response_finished_at", "headers_received_at", "received_at", "read_started_at",
                "decode_started_at", "decoded_at")]
            self.assertEqual(stamps, sorted(stamps))
            self.assertEqual(signal["received_at"], call.args[2]["observed_at"])

    def test_rejected_vector_is_telemetry_only_after_matching_valid_card(self):
        state = ParserState(self.enterContext(event_store(":memory:")), None, "yandex_live")
        self.alerts.state = state
        self.alerts.accept = lambda _: False
        # Model an earlier callback explicitly. On Windows two reads can
        # occupy one clock tick with different rounding to microseconds.
        with patch("traffic_parser.road_event_tiles.time.time", return_value=time.time() - 1):
            self.transfer(self.key)
        with patch("traffic_parser.vector_alerts.decode_events", return_value=[VectorAccident("id", 128, 128, None)]):
            self.alerts.receive(self.view)
            self.alerts.flush()
        self.processor.record_detail_card.assert_not_called()
        self.assertFalse(state.has_seen("id"))
        self.assertIsNone(state.active_event("id"))
        event = dict(trfev="other", origin="live", source="yandex_live", confirmed=True,
                     observation_valid=True, card={}, location=None)
        state.record_observation(dict(event))
        self.assertNotIn("initial_vector_signal", state.active_event("other"))
        event["trfev"] = "id"
        state.record_observation(event)
        self.assertNotIn("initial_vector_signal", event)
        stored = state.active_event("id")
        self.assertNotIn("vector_signal", stored)
        self.assertEqual(stored["initial_vector_signal"]["view"], "city")
        self.assertLessEqual(stored["initial_vector_signal"]["received_at"], stored["first_seen_at"])
        state.record_observation(dict(event))
        self.assertEqual(state.active_event("id")["initial_vector_signal"], stored["initial_vector_signal"])

    def test_uncertain_vector_starts_one_location_check_without_a_photo_or_visible_icon(self):
        state, hit = self.waiting_card()
        self.alerts.accept = lambda _: False
        self.alerts.processor.fast_overview_preview = self.alerts.accept
        self.alerts.rejection = lambda *_: "live_boundary_uncertain"
        self.alerts.source.area_id = "overview:city"
        uncertain = VectorAccident("edge", hit.x, hit.y, None)
        self.observe_vectors(uncertain)
        waiting = state.active_event("edge")
        self.assertTrue(waiting["map_observation"]["needs_overview_location"])
        self.alerts.detail_jobs.request_location.assert_called_once_with(waiting)
        self.alerts.detail_jobs.note_sector_confirmation.assert_not_called()
        refinement = SectorRefinement(self.alerts.source, lambda _: True, state=state)
        self.assertTrue(refinement.offer(waiting))
        self.assertFalse(refinement.offer(dict(waiting, trfev="other")))
        self.observe_vectors(uncertain)
        self.alerts.detail_jobs.request_location.assert_called_once()
        self.alerts.rejection = lambda *_: "outside_live_boundary"
        self.observe_vectors(VectorAccident("outside", hit.x, hit.y, None))
        self.assertIsNone(state.active_event("outside"))

    def test_pending_signal_buffer_is_bounded_and_expires_without_extending(self):
        state = ParserState(self.enterContext(event_store(":memory:")), None, "yandex_live")
        signal = {"received_at": "2026-12-13T20:59:07+00:00"}
        with patch("traffic_parser.history.MAX_PENDING_SIGNALS", 1), patch(
                "traffic_parser.history.monotonic", side_effect=[0, 1, 800, 902]):
            state.remember_initial_vector("other", signal)
            state.remember_initial_vector("id", signal)
            self.assertEqual(list(state._pending_signals), ["id"])
            state.remember_initial_vector("id", signal)
            state.record_observation(dict(trfev="id", origin="live", source="yandex_live", confirmed=True,
                                          observation_valid=True, card={}, location=None))
        self.assertNotIn("initial_vector_signal", state.active_event("id"))

    def test_partial_or_incoherent_timing_uses_callbacks(self):
        start = (time.time() - 1) * 1000
        for timing in (None, {}, dict(startTime=start, responseStart=20, responseEnd=-1),
                       dict(startTime=start, responseStart=20, responseEnd=5)):
            sample = TileTiming.capture(Mock(timing=timing), 1, 1.5, 2)
            self.assertEqual(sample.source, "callbacks")
            self.assertNotIn("request_sent_at", sample.fields())
            self.assertEqual(sample.started, sample.received - 1)
            self.assertEqual(sample.first_byte, sample.received - .5)

    def test_empty_and_failed_tiles_are_counted_without_per_tile_logs(self):
        with self.assertLogs("traffic_parser", "INFO") as logs:
            for key in sorted(self.tracker.watch_images)[:3]:
                self.transfer(key)
                self.alerts.receive(self.view)
            for params in ({"failed": True}, {"mime": "text/html"}, {"status": 204}, {"status": 500}):
                self.transfer(self.key, **params).body.assert_not_called()
            self.transfer(self.key)
            self.transfer(self.key)
            self.tracker.reset()
            self.view.report(1)
            self.view.report(2)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("vector_layer view=city", logs.output[0])
        self.assertIn("timing_source=callbacks", logs.output[0])
        self.assertEqual(self.tracker.vector_counts, dict(started=9, empty=3, failed=1, unexpected_type=1,
                                                         http_error=1, no_content=1, superseded=1, abandoned=1))
        self.assertFalse(self.alerts.waiting)
        self.assertFalse(self.tracker.ready_vectors)
        self.assertFalse(self.tracker.completed_tiles(self.tracker.watch_images))

    def test_seam_rechecked_when_unchanged_half_arrives_last(self):
        left, right = self.key, RoadEventTile(self.key.x + 1, self.key.y, 12)
        a = np.full((SIDE, SIDE), 242, dtype=np.uint8)
        b = a.copy()
        b[128, 0] = 14

        def detector(patch):
            row = patch[PAD + 128]
            if (row[PAD - 1], row[PAD]) == (12, 14):
                return [SimpleNamespace(x=PAD, y=PAD + 128), SimpleNamespace(x=PAD + 90, y=PAD + 60)]
            return []

        def load(version):
            self.version = version
            for key, pixels in ((left, a), (right, b)):
                self.transfer(key, image=pixels)
                self.view.advance()

        self.view.detector.side_effect = detector
        load("first")
        self.assertFalse(self.view.hints)
        a[128, -1] = 12
        with self.assertLogs("traffic_parser.tile_detection", "INFO") as logs:
            load("second")
        self.assertIn("timing_source=callbacks", logs.output[0])
        self.assertIn("reused=True", logs.output[0])
        self.assertEqual(len(self.view.hints[right].points), 1)
        self.assertEqual(self.view.hints[right].points[0][0], right.x * SIDE - self.view.cx)
        self.view.detector.reset_mock()
        load("third")
        self.view.detector.assert_not_called()
        self.assertFalse(self.view.hints)
        a[128, 128] = 50
        load("fourth")
        # A change in the left tile's interior cannot affect the right one.
        self.view.detector.assert_called_once()
