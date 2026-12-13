"""Replay local browser callbacks. No map, database or Telegram connection."""

import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from .live_profile import LiveProfile
from .road_event_tiles import ROAD_EVENT_TILE_HOST, RoadEventTile, RoadEventTiles, TileTiming
from .road_event_vector import VectorAccident
from .tile_detection import PAD, SIDE, _Camera
from .vector_alerts import VectorAlerts


class TileTimingTests(unittest.TestCase):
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
