"""Integration checks against the existing Canvas page in Chromium."""

import io
import json
import os
import tempfile
import sqlite3
import sys
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from experiments.traffic_canvas.core import CycleConfig, DetectorConfig, Frame, normalize_event
from experiments.traffic_canvas.coverage import pixel_from_point, point_from_pixel
from experiments.traffic_canvas.probe import Coordinates, Detection, Location, decode_image, trfev_from_url
from experiments.traffic_canvas.stand import seeded_scenario
from experiments.traffic_canvas.state import event_store

from .__main__ import DEFAULT_TEMPLATE, emit_text, main, prepare_pilot, run
from .browser import Measurements, ViewSnapshot, open_controller, resolve_location
from .canvas import BrowserSource
from .history import ParserState
from .sources import PILOT, pilot_steps


class BrowserParserTests(unittest.TestCase):
    def test_console_event_reports_only_supported_location_and_details(self):
        event = {
            "kind": "new_event",
            "card": {"title": "Accident", "description": "Правый ряд.", "shown_time": "09:38"},
            "location": None,
            "event_url": "https://yandex.com/maps/35/krasnodar/traffic/?trfev=fixture",
        }
        with redirect_stdout(io.StringIO()) as output:
            emit_text(event)
            emit_text(event | {"location": {"address": "Тестовая улица", "accuracy": "approximate"}})
        self.assertEqual(output.getvalue().splitlines(), [
            "Accident", "Место · точное место неизвестно", "Правый ряд.", "Время на карте · 09:38",
            "Открыть на карте · https://yandex.com/maps/35/krasnodar/traffic/?trfev=fixture",
            "Accident", "Место · Тестовая улица (приблизительно)", "Правый ряд.", "Время на карте · 09:38",
            "Открыть на карте · https://yandex.com/maps/35/krasnodar/traffic/?trfev=fixture",
        ])

    def open_browser(self, diagnostics=False):
        return open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 1280, 720, 1300, diagnostics)

    def test_camera_card_type_disappearance_and_restore(self):
        timings = Measurements()
        timings.reset()
        accident = {"id": "T", "kind": "accident", "x": 138, "y": 170,
                    "description": "Описание", "time": "Время", "source": "Источник"}
        work = {"id": "W", "kind": "roadworks", "x": 350, "y": 90}
        with self.open_browser() as browser:
            snap = browser.capture({"replace": True, "upsert": [accident, work]}, timings)
            self.assertTrue(snap.available)
            self.assertEqual(snap.camera["viewport"], {"width": 1280, "height": 720})
            self.assertEqual(snap.camera["region"], {"width": 640, "height": 360})
            self.assertEqual(decode_image(snap.png).shape, (360, 640))
            self.assertEqual(snap.camera["visual_scale"], 1)
            self.assertEqual(snap.camera["device_pixel_ratio"], 1)
            self.assertEqual(snap.camera["theme"], "light")
            self.assertTrue(snap.camera["flat"])
            self.assertEqual(snap.camera["zoom"], 15)
            reply = browser.read_card(138, 170, 350)
            self.assertEqual(reply["trfev"], "T")
            self.assertEqual(reply["card"]["title"], "ДТП")
            self.assertEqual(reply["card"]["description"], "Описание")
            self.assertEqual(reply["card"]["shown_time"], "Время")
            self.assertEqual(reply["card"]["source"], "Источник")
            self.assertIsNone(trfev_from_url(browser.page.url))
            self.assertEqual(browser.read_card(350, 90, 350)["status"], "not_accident")

            # The icon was visible in the captured frame, then disappears before the click.
            browser.adapter.set_view(browser.page, {"remove": ["T"]})
            self.assertEqual(browser.read_card(138, 170, 200)["status"], "card_error")
            self.assertFalse(browser.page.locator("#card").is_visible())
            self.assertIsNone(trfev_from_url(browser.page.url))
            next_view = {"x": 20, "y": 10, "scale": 1.25, "theme": "dark"}
            moved = browser.capture({"view": next_view, "upsert": [accident]}, timings)
            self.assertNotEqual(moved.camera["center"], snap.camera["center"])
            self.assertGreater(moved.camera["zoom"], snap.camera["zoom"])
            self.assertEqual(moved.camera["theme"], "light")
            self.assertEqual(browser.read_card(148, 200, 350)["trfev"], "T")
            last_page = browser.page
        self.assertTrue(last_page.is_closed())

    def test_unavailable_and_timeout_are_distinct_from_empty_and_recover(self):
        detector = DetectorConfig().detector([decode_image(DEFAULT_TEMPLATE.read_bytes())])
        steps = [
            {"name": "empty", "patch": {"replace": True}},
            {"name": "timeout", "patch": {"replace": True, "loadDelayMs": 2400}},
            {"name": "recovered", "patch": {"replace": True}},
            {"name": "outage", "patch": {"available": False}},
        ]
        with tempfile.TemporaryDirectory() as folder, self.open_browser() as browser:
            records = []
            source = BrowserSource(browser, steps, 320)
            run(source, detector, CycleConfig(len(steps)), Path(folder) / "events.db", output=records.append)
            cycles = [item for item in records if item["kind"] == "cycle"]
            self.assertEqual([item["status"] for item in cycles], ["empty", "unavailable", "empty", "unavailable"])
            self.assertEqual(cycles[1]["source_error"], "TimeoutError")
            self.assertIn("navigation", cycles[2]["ms"])
            self.assertIsNone(cycles[3]["source_error"])

    def test_scenario_archives_events_and_never_registers_them_twice(self):
        detector = DetectorConfig().detector([decode_image(DEFAULT_TEMPLATE.read_bytes())])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_path = root / "events.db"
            for attempt, expected in [(1, 4), (2, 0)]:
                records = []
                images = root / "images" if attempt == 1 else None
                with self.open_browser(bool(images)) as controller:
                    source = BrowserSource(controller, seeded_scenario(47), 320, estimate=controller.adapter.estimate)
                    summary = run(source, detector, CycleConfig(12), db_path, images, records.append)
                self.assertEqual(summary["new"], expected)
                self.assertEqual(summary["unavailable"], 1)
                self.assertEqual(summary["read_errors"], 1)
                self.assertEqual(summary["delivery_errors"], 0)
                recovery = next(item for item in records if item.get("frame") == "recovered-and-batch")
                self.assertEqual(recovery["confirmed"], 2)
                self.assertTrue({"readiness", "capture", "detect", "card", "location", "sqlite"} <= recovery["ms"].keys())
            with event_store(db_path) as database:
                events = {key: json.loads(payload) for key, payload in database.execute(
                    "SELECT trfev, payload FROM parser_events"
                )}
            self.assertEqual(set(events), set("ABDE"))
            self.assertEqual(events["A"]["location"]["method"], "card_description")
            self.assertEqual(events["E"]["location"]["method"], "simulated_projection")
            self.assertIsNone(events["E"]["card"]["description"])
            self.assertTrue((root / "images" / "0001-candidates.png").is_file())
            self.assertTrue((root / "images" / "0010-raw.png").is_file())

    def test_location_providers_preserve_priority_and_unknown(self):
        reference = Location(None, Coordinates(45, 39), "control", "verified")

        def unexpected(*_):
            self.fail("A lower-priority source was consulted")

        self.assertIs(resolve_location(1, 1, verified=lambda *_: reference, estimate=unexpected), reference)
        self.assertIs(resolve_location(1, 1, verified=lambda *_: None, estimate=lambda *_: reference), reference)
        self.assertIsNone(resolve_location(1, 1))
        normalized = normalize_event({"trfev": "T", "card": {"coordinates": {"latitude": 45, "longitude": 39}}}, unexpected)
        self.assertEqual(normalized["location"]["method"], "card_description")

    def test_css_click_with_scroll_offset_dpr_and_viewport_change(self):
        steps = seeded_scenario(47)
        with open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 1280, 720, 1300,
                             theme="dark", device_pixel_ratio=2) as controller:
            source = BrowserSource(controller, steps, 320)
            frame, = source.frames()
            camera = source.snapshot.camera
            self.assertEqual(camera["device_pixel_ratio"], 2)
            self.assertEqual(camera["theme"], "dark")
            self.assertEqual(frame.image.shape, (360, 640))
            controller.page.evaluate("map.style.marginLeft = '180px'; map.style.marginTop = '500px';")
            self.assertEqual(frame.read_card(145, 107)["trfev"], "A")
            controller.page.set_viewport_size({"width": 1080, "height": 650})
            self.assertEqual(frame.read_card(145, 107)["status"], "card_error")
            renewed, = source.frames()
            self.assertEqual(renewed.read_card(145, 107)["trfev"], "A")
            self.assertEqual(source.snapshot.camera["capture_box_css"]["width"], 640)

    def test_detail_redetects_and_restores_and_rejects_ambiguity(self):
        detector = DetectorConfig().detector([decode_image(DEFAULT_TEMPLATE.read_bytes())])
        failure = {"status": "card_error", "trfev": None, "card": None}
        with self.open_browser() as controller:
            source = BrowserSource(controller, seeded_scenario(47), 320, detail_detector=detector)
            frame, = source.frames()
            overview = source.snapshot
            real_read = controller.read_card

            def forced_overview_failure(x, y, timeout):
                return failure if (x, y) == (145, 107) else real_read(x, y, timeout)

            with patch.object(controller, "read_card", side_effect=forced_overview_failure) as read:
                self.assertEqual(frame.read_card(145, 107)["trfev"], "A")
                self.assertEqual(read.call_count, 2)
                self.assertNotEqual(read.call_args.args[:2], (145, 107))
            self.assertTrue(controller.camera_matches(overview))
            source.detail_detector = lambda _: [Detection(320, 180, .99), Detection(325, 180, .98)]
            with patch.object(controller, "read_card", return_value=failure) as read:
                self.assertEqual(frame.read_card(145, 107)["status"], "card_error")
                self.assertEqual(read.call_count, 1)
            self.assertTrue(controller.camera_matches(overview))

    def test_fixture_projection_inverse_at_panned_zoom(self):
        view = {"x": 5101234.75, "y": 3012321.5, "scale": 2.75}
        point = point_from_pixel(view, 512.75, 159.25)
        x, y = pixel_from_point(view, point)
        self.assertAlmostEqual(x, 512.75, places=6)
        self.assertAlmostEqual(y, 159.25, places=6)

    def test_detector_rejects_flat_template_before_capture(self):
        with self.assertRaisesRegex(ValueError, "контраст"):
            DetectorConfig().detector([np.zeros((20, 20), np.uint8)])

    def test_history_and_id_roll_back_together_then_retain_known_details(self):
        timings = Measurements()
        timings.reset()
        with tempfile.TemporaryDirectory() as folder, event_store(Path(folder) / "state.db") as db:
            state = ParserState(db, timings, "local_canvas")
            event = {"trfev": "X", "card": {"description": "Первое описание", "shown_time": "10:28"},
                     "location": None}
            db.execute("CREATE TRIGGER fail_history BEFORE INSERT ON parser_events "
                       "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                state.register(event)
            self.assertEqual(db.execute("SELECT count(*) FROM seen_events").fetchone(), (0,))
            self.assertEqual(state.pending(), [])
            db.execute("DROP TRIGGER fail_history")
            self.assertTrue(state.register(event))
            self.assertFalse(state.register({"trfev": "X", "card": {"description": "Обновление", "shown_time": None},
                                             "location": None}))
            payload, observations = db.execute("SELECT payload, observations FROM parser_events").fetchone()
            self.assertEqual(observations, 2)
            self.assertEqual(json.loads(payload)["card"], {"description": "Обновление", "shown_time": "10:28"})
            self.assertEqual(len(state.pending()), 1)
            with self.assertRaises(ValueError):
                ParserState(db, timings, "real_capture")

    def test_pilot_resume_uses_current_pass_and_retries_failed_window(self):
        steps = pilot_steps(PILOT, 15, 0.25)
        self.assertGreater(len(steps), 1)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pilot.db"
            prepare_pilot(path, steps, False)
            with event_store(path) as db:
                state = ParserState(db, None, "local_pilot")
                for step in steps:
                    state.record_area(step["area_id"], "empty")
            prepare_pilot(path, steps, False)
            with event_store(path) as db:
                state = ParserState(db, None, "local_pilot")
                state.record_area(steps[0]["area_id"], "events")
                state.record_area(steps[1]["area_id"], "unavailable")
            self.assertEqual(prepare_pilot(path, steps, True), steps[1:])

    def test_quiet_first_pass_waits_for_coverage_and_remembers_it_on_restart(self):
        def observe(path, area, identifier):
            source = Mock()
            source.name = "yandex_live"
            source.area_id = area
            source.coverage_ids = {"west", "east"}
            source.timings = Measurements()
            source.timings.reset()
            source.rejected = 0
            source.candidates = []
            source.detail_checks = 0
            image = None if identifier is None else np.zeros((4, 4), dtype=np.uint8)
            source.snapshot = ViewSnapshot(available=image is not None)
            frame = Frame(area, source.name, image, lambda *_: {
                "status": "ok", "trfev": identifier, "card": {"title": "ДТП"},
            })
            source.frames.return_value = iter([frame])
            records = []
            run(source, lambda _: [Detection(1, 1, .9)], CycleConfig(), path, output=records.append,
                quiet_first_pass=True)
            return [record["trfev"] for record in records if record["kind"] == "new_event"]

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "quiet.db"
            self.assertEqual(observe(path, "west", "baseline-west"), [])
            self.assertEqual(observe(path, "east", None), [])
            self.assertEqual(observe(path, "west", "during-incomplete-pass"), [])
            self.assertEqual(observe(path, "east", "baseline-east"), [])
            self.assertEqual(observe(path, "west", "baseline-west"), [])
            self.assertEqual(observe(path, "east", "new-after-pass"), ["new-after-pass"])
            self.assertEqual(observe(path, "east", "new-after-pass"), [])

    def test_continuous_run_has_bounded_backoff_and_stops_when_source_fails(self):
        controller = Mock()
        controller.capture.return_value = ViewSnapshot(False, error="TimeoutError", source_state="loading")
        with tempfile.TemporaryDirectory() as folder, patch("traffic_parser.__main__.time.sleep") as sleep:
            output = []
            source = BrowserSource(controller, (), 320)
            result = run(source, lambda _: self.fail("No frame is available"), CycleConfig(None, 10),
                         Path(folder) / "state.db", output=output.append, max_errors=3)
        self.assertEqual(result["cycles"], 3)
        self.assertEqual(result["stop_reason"], "source_unavailable")
        self.assertEqual(result["last_success_at"], None)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0])

    def test_cli_stops_after_five_total_card_read_failures_on_available_frames(self):
        controller = Mock()
        controller.capture.return_value = ViewSnapshot(
            True, {"region": {"width": 16, "height": 12}}, png=b"fixture", source_state="ready",
        )
        controller.read_card.return_value = {"status": "card_error", "trfev": None, "card": None}
        with tempfile.TemporaryDirectory() as folder:
            args = ["traffic_parser", "--cycles", "6", "--interval-ms", "0",
                    "--state", str(Path(folder) / "state.db")]
            with (patch.object(sys, "argv", args),
                  patch("traffic_parser.__main__.open_controller", return_value=nullcontext(controller)),
                  patch("traffic_parser.canvas.decode_image", return_value=np.zeros((12, 16), dtype=np.uint8)),
                  patch.object(DetectorConfig, "detector", return_value=lambda _: [Detection(4, 5, .9)]),
                  patch("traffic_parser.__main__.time.sleep") as sleep,
                  patch("builtins.print") as output):
                code = main()
        self.assertEqual(code, 1)
        summary = json.loads(output.call_args.args[0])
        self.assertEqual((summary["cycles"], summary["read_errors"], summary["unavailable"]), (5, 5, 0))
        self.assertEqual(summary["consecutive_read_failures"], 5)
        self.assertEqual(summary["stop_reason"], "card_read_failed")
        self.assertIsNone(summary["last_success_at"])
        self.assertIsNotNone(summary["last_successful_frame_at"])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0, 2.0, 4.0])

    def test_partial_and_empty_cycles_reset_consecutive_failures(self):
        controller = Mock()
        controller.capture.return_value = ViewSnapshot(
            True, {"region": {"width": 16, "height": 12}}, png=b"fixture",
            source_state="ready", application_ready=True,
        )
        error = {"status": "card_error"}
        confirmed = {"status": "ok", "trfev": "incident", "card": {"title": "ДТП"}}
        controller.read_card.side_effect = [error, error, confirmed, error, error]
        first, second = Detection(4, 5, .9), Detection(12, 5, .8)
        detector = Mock(side_effect=[[first], [first, second], [], [first], [first]])
        with (tempfile.TemporaryDirectory() as folder,
              patch("traffic_parser.canvas.decode_image", return_value=np.zeros((12, 16), dtype=np.uint8)),
              patch("traffic_parser.__main__.time.sleep")):
            records = []
            result = run(BrowserSource(controller, (), 320), detector, CycleConfig(5, 0),
                         Path(folder) / "state.db", output=records.append, max_errors=2)
        cycles = [row for row in records if row["kind"] == "cycle"]
        self.assertEqual([row["status"] for row in cycles], ["read_error", "degraded", "empty", "read_error", "read_error"])
        self.assertEqual([row["consecutive_failed_cycles"] for row in cycles], [1, 0, 0, 1, 2])
        self.assertEqual(result["new"], 1)
        self.assertTrue(all(row["application_ready"] and row["frame_available"] for row in cycles))
        self.assertEqual(result["stop_reason"], "card_read_failed")
