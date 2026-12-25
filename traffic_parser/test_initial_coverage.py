"""Cold start and legacy upgrade through the normal parser loop, without the network."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from experiments.traffic_canvas.core import CycleConfig, Frame
from experiments.traffic_canvas.probe import Detection
from experiments.traffic_canvas.state import event_store

from .__main__ import run
from .browser import ViewSnapshot
from .history import ParserState, utc_now
from .yandex import YandexMapsSource


AREA = "overview:city"


class InitialCoverageTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "parser.db"

    def observe(self, *ids, freshness="confirmed", projection=True, deferred=0, partial=False,
                invalid=False, ready=True, error=False, stale_cache=False, buffered_vector=False,
                lookup=None, **options):
        source = YandexMapsSource(Mock(), SimpleNamespace(overview=True, osm_roads=None, removal_observations=3,
                                                          camera=SimpleNamespace(zoom=12)), 1000)
        source.area_id = AREA
        source.coverage_ids = {AREA}
        source.timings.reset()
        source.deferred_candidates = deferred
        source.rejected = 0
        source.overview_card_box = (0, 0, 1, 1) if partial else None
        source.overview_card_covers = lambda *a, **k: False
        if stale_cache:
            source.confirmed_overview_markers[(1, 1)] = SimpleNamespace(identifier="old")
            source.cached_candidates = 1
        source.select_candidates = lambda hits, *a, **k: hits
        source.overview_recheck_due = lambda now: False
        source.update_removal_recheck = Mock()
        now = utc_now()
        source.snapshot = ViewSnapshot(True, camera={"overview_projection_verified": projection},
                                       application_ready=ready, data_freshness=freshness, observed_at=now)
        frame = Frame(AREA, source.name, np.zeros((4, 4), dtype=np.uint8),
                      lambda x, y: {"status": "card_error" if error else "ok", "trfev": ids[x],
                                    "card": {"title": "ДТП"}, "view_invalidated": invalid},
                      observation={"area_id": AREA, "origin": "live", "observed_at": now},
                      lookup_location=lookup, capture_map_preview=lookup is not None)
        source.frames = lambda: iter([frame])
        if buffered_vector:
            frame.observation["vector_signal"] = {"received_at": now}
            blank = Frame(AREA, source.name, np.zeros_like(frame.image), lambda *_: None)
            source.frames = lambda: iter([blank, frame])
        output, early = [], []
        run(source, lambda image: [Detection(i, 0, .9) for i in range(len(ids))] if image is frame.image else [],
            CycleConfig(), self.path, output=output.append, quiet_first_pass=True,
            on_confirmed=lambda event: early.append(event["trfev"]), **options)
        cycle = [item for item in output if item["kind"] == "cycle"][-1]
        return cycle["coverage"], early, [e["trfev"] for e in output if e["kind"] == "new_event"]

    def test_idle_boundary_worker_never_moves_the_city_camera_on_new_or_repeated_id(self):
        self.observe()
        lookup = Mock()
        with (patch("traffic_parser.__main__.CityDetailJobs") as jobs,
              patch("traffic_parser.__main__.TileDetection"),
              patch("traffic_parser.__main__.CityOverviewArchive")):
            worker = jobs.return_value
            worker.sector = None
            worker.refinement.due = False
            worker.tick.return_value = False
            for _ in range(2):
                self.observe("boundary", lookup=lookup, fast_overview_preview=lambda event: False,
                             waiting_detail_ids=set, photo_location=Mock(), sector_needs_location=lambda event: True,
                             retry_pending_details=lambda identifier: True)
            self.assertEqual(worker.tick.call_count, 2)
            self.assertEqual(worker.request_location.call_count, 2)
            lookup.assert_not_called()

    def legacy(self, with_full_frame):
        with event_store(self.path) as db:
            state = ParserState(db, None, "yandex_live")
            state.record_area(AREA, "empty", frame_at=utc_now(), full_frame=with_full_frame)
            db.execute("DROP TABLE parser_initial_coverage")

    def test_bad_passes_cannot_open_city_on_restart(self):
        for options in (dict(freshness="stale"), dict(freshness="unverified"), dict(ready=False),
                        dict(projection=False), dict(partial=True), dict(deferred=1), dict(invalid=True),
                        dict(error=True), dict(stale_cache=True)):
            with self.subTest(**options):
                self.assertEqual(self.observe("existing", **options), ([0, 1], [], []))
        self.assertEqual(self.observe(None), ([0, 1], [], []))
        self.assertEqual(self.observe("existing"), ([1, 1], [], []))
        self.assertEqual(self.observe("new"), ([1, 1], ["new"], ["new"]))
        self.assertEqual(self.observe("new"), ([1, 1], [], []))

    def test_legacy_success_alone_does_not_count_as_verified(self):
        self.legacy(False)
        self.assertEqual(self.observe("before", deferred=1), ([0, 1], [], []))
        self.assertEqual(self.observe("before"), ([1, 1], [], []))
        self.assertEqual(self.observe("after"), ([1, 1], ["after"], ["after"]))

    def test_revalidation_restores_new_confirmations_and_persists_outbox(self):
        self.observe("old")
        self.legacy(True)
        self.assertEqual(self.observe("arriving", "gone", deferred=1), ([0, 1], [], []))
        self.assertEqual(self.observe("old", "arriving"), ([1, 1], ["arriving"], []))
        self.assertEqual(self.observe(), ([1, 1], [], ["arriving"]))
        self.assertEqual(self.observe("arriving", "old"), ([1, 1], [], []))

    def test_first_complete_empty_frame_is_durable(self):
        self.assertEqual(self.observe(), ([1, 1], [], []))
        self.assertEqual(self.observe("later"), ([1, 1], ["later"], ["later"]))

    def test_initial_vector_buffer_is_silent_only_on_cold_start(self):
        self.assertEqual(self.observe("old", buffered_vector=True), ([1, 1], [], []))
        self.assertEqual(self.observe("new", buffered_vector=True), ([1, 1], ["new"], ["new"]))

    def test_legacy_revalidation_keeps_new_buffered_vector(self):
        self.legacy(True)
        self.assertEqual(self.observe("new", buffered_vector=True), ([1, 1], ["new"], ["new"]))
