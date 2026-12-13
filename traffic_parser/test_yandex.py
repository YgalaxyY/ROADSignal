"""Exercise the web adapter with Playwright fixtures and a loopback HTTP server."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import cv2 as cv
import numpy as np
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import CycleConfig, DetectorConfig, SourceHalted
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import Coordinates, Detection, Location, decode_image, scaled_templates, trfev_from_url
from experiments.traffic_canvas.state import event_store

from .__main__ import emit_text, main, run, run_browser_check
from .browser import Measurements, ViewSnapshot, click_point, open_controller
from .geo import Calibration
from .live_profile import Camera, LiveProfile
from .yandex import YandexMapAdapter, YandexMapsSource, camera_from_url


LOCAL_DOM = """<!doctype html><meta charset="utf-8">
<style>[hidden] {display:none} #area { margin-left:90px; width:200px; height:140px;
background:#ccc; border:3px solid black }</style>
<div id="area" data-ready data-layer data-flat></div>
<article class="traffic-road-event-balloon" hidden>
  <div class="traffic-road-event-content-view__title">ДТП</div>
  <div class="traffic-road-event-content-view__description"></div>
  <button id="dismiss">×</button>
</article>
<script>
const area = document.querySelector('#area');
const card = document.querySelector('article');
function id(value) {
  const url = new URL(location.href);
  if (value) url.searchParams.set('trfev', value); else url.searchParams.delete('trfev');
  history.replaceState(null, '', url);
}
function show(value) {
  card.querySelector('div:nth-child(2)').textContent = value;
  id(value);
  card.hidden = false;
}
document.querySelector('#dismiss').onclick = () => { card.hidden = true; id(null); };
area.onclick = event => {
  const box = area.getBoundingClientRect();
  window.hit = [event.clientX - box.x, event.clientY - box.y];
  setTimeout(() => show(window.stale ? 'old' : 'fresh'), 30);
};
</script>"""

OBSERVED_DOM = """<!doctype html><meta charset="utf-8">
<body class="_app_ready _vector_ready _map_ready">
<style>
body { margin:0 }
.map-container { position:absolute; left:420px; top:96px; width:calc(100vw - 440px); height:146px }
ymaps, canvas { display:block; width:100%; height:100% }
</style>
<div role="checkbox" aria-checked="true">Дорожные события</div>
<button class="map-tilt-rotate-control__tilt">3D</button>
<aside id="place-card"><button aria-label="Закрыть" onclick="this.parentElement.remove()">×</button>
Станция метро</aside>
<div class="map-container"><ymaps class="ymaps3x0--map"><ymaps class="ymaps3x0--main-engine-container">
<canvas></canvas></ymaps></ymaps></div>
<script>
const map = document.querySelector('.map-container');
const canvas = map.querySelector('canvas');
let marks = [{x:80, y:65, title:'ДТП', id:'fixture-trfev'}];
window.cardTrace = [];
function paint() {
  canvas.width = map.clientWidth;
  canvas.height = map.clientHeight;
  const brush = canvas.getContext('2d');
  brush.fillStyle = 'white';
  brush.fillRect(0, 0, canvas.width, canvas.height);
  for (const mark of marks) {
    if (mark.rgba) {
      const pixels = new ImageData(new Uint8ClampedArray(mark.rgba), mark.width, mark.height);
      brush.putImageData(pixels, mark.x - Math.floor(mark.width / 2), mark.y - Math.floor(mark.height / 2));
    } else {
      brush.fillStyle = 'black';
      brush.fillRect(mark.x - 4, mark.y - 4, 8, 8);
    }
  }
}
function setId(value) {
  const url = new URL(location.href);
  if (value) url.searchParams.set('trfev', value); else url.searchParams.delete('trfev');
  history.replaceState(null, '', url);
}
paint();
map.onclick = event => {
  const box = map.getBoundingClientRect();
  window.hit = [event.clientX - box.x, event.clientY - box.y];
  const mark = marks.find(m => Math.abs(window.hit[0] - m.x) <= 3 && Math.abs(window.hit[1] - m.y) <= 3);
  if (!mark) return;
  window.cardTrace.push(['click', mark.id, window.hit,
    !document.querySelector('.traffic-road-event-balloon') && !new URL(location.href).searchParams.has('trfev')]);
  document.body.insertAdjacentHTML('beforeend', `
    <article class="traffic-road-event-balloon">
      <div class="traffic-road-event-balloon__close"><button aria-label="Закрыть">×</button></div>
      <div class="traffic-road-event-content-view__title"></div>
    </article>`);
  const card = document.querySelector('.traffic-road-event-balloon');
  card.querySelector('.traffic-road-event-content-view__title').textContent = mark.title;
  card.querySelector('button').onclick = () => {
    card.remove();
    setId(null);
    window.cardTrace.push(['close', mark.id]);
  };
  setId(mark.id);
};
</script>"""


def profile():
    return LiveProfile(
        "https://yandex.ru/maps/35/krasnodar/probki/", Camera(45.03, 39.03, 15), Path("unused.png"),
        "#area", "[data-ready]", "[data-layer]", "#dismiss", "[data-flat]", min_interval_ms=1,
    )


def pilot_fixture(directory):
    example = Path(__file__).with_name("yandex-live.example.toml").read_text(encoding="utf-8")
    config = directory / "pilot.toml"
    config.write_text(example.replace('template = ""', 'template = "fixture.png"')
                      .replace("min_interval_ms = 0", "min_interval_ms = 1"), encoding="utf-8")
    image = np.random.default_rng(7).integers(0, 256, (18, 17), dtype=np.uint8)
    (directory / "fixture.png").write_bytes(cv.imencode(".png", image)[1].tobytes())
    return config, image


def intercept(controller, adapter, status=200, *, document=LOCAL_DOM, headers=None):
    requests = []

    def offline_response(route):
        requests.append(route.request.url)
        code = status(len(requests)) if callable(status) else status
        route.fulfill(status=code, headers=headers, content_type="text/html", body=document)

    # More-specific route is fulfilled locally. The context denies any other HTTP or WebSocket request.
    controller.context.route(adapter.profile.url.rstrip("/") + "/**", offline_response)
    adapter.configure_context(controller.context)
    adapter.validate_permit(adapter.profile.authorize())
    return requests


class YandexAdapterTests(unittest.TestCase):
    def open_browser(self, adapter):
        return open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 600, 420, 1300,
                               adapter=adapter, device_pixel_ratio=2)

    def test_live_without_valid_profile_does_not_open_browser(self):
        with patch.object(sys, "argv", ["traffic_parser", "--source", "live", "--live-profile", "unused.toml"]), \
                patch("traffic_parser.__main__.open_controller") as browser, patch("sys.stderr"):
            self.assertEqual(main(), 1)
        browser.assert_not_called()
        self.assertIsNone(camera_from_url("https://yandex.ru/maps/?ll=39,45&ll=38,44&z=16"))
        self.assertEqual(click_point({"x": 76, "y": 55, "width": 211, "height": 97},
                                     {"width": 500, "height": 300}, 48, 27), (124, 82))

    def test_diagnostic_pilot_validates_scope_before_opening_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config, _ = pilot_fixture(directory)
            config.write_text(config.read_text(encoding="utf-8")
                              .replace('template = "fixture.png"', '')
                              .replace("min_interval_ms = 1", "min_interval_ms = 0"),
                              encoding="utf-8")
            state = directory / "existing.db"
            state.write_bytes(b"existing state")
            base = ["traffic_parser", "--source", "live", "--live-profile", str(config), "--diagnostic-pilot"]
            with (patch("traffic_parser.__main__.open_controller") as browser,
                  patch("traffic_parser.__main__.emit") as emit, patch("sys.stderr")):
                with patch.object(sys, "argv", base):
                    self.assertEqual(main(), 1)
                base += ["--interval-ms", "15000"]
                with patch.object(sys, "argv", base + ["--check-config", "--continuous"]):
                    self.assertEqual(main(), 1)
                with patch.object(sys, "argv", base + ["--check-config", "--state", str(state)]):
                    self.assertEqual(main(), 1)
                with patch.object(sys, "argv", base + ["--check-config", "--diagnostics", str(directory / "frames")]):
                    self.assertEqual(main(), 1)
                with patch.object(sys, "argv", base + ["--check-config"]):
                    self.assertEqual(main(), 0)
            browser.assert_not_called()
            self.assertEqual(state.read_bytes(), b"existing state")
            record = emit.call_args.args[0]
            self.assertEqual((record["source"], record["cycles"], record["state"], record["local_interval_ms"]),
                             ("yandex_browser_check", 1, None, 15_000))
            self.assertFalse(record["network_used"])

    def test_browser_check_opens_one_view_and_cannot_capture_or_read_cards(self):
        setup = replace(profile(), min_interval_ms=15_000, layer_enabled_selector='#traffic-switch[aria-checked="true"]',
                        layer_disabled_selector='#traffic-switch[aria-checked="false"]')
        document = LOCAL_DOM + (
            '<button id="traffic-switch" aria-checked="false" '
            'onclick="this.setAttribute(\'aria-checked\', \'true\')">Дорожные события</button>'
        )
        adapter = YandexMapAdapter(setup)
        with self.open_browser(adapter) as browser:
            requests = intercept(browser, adapter, document=document)
            adapter.validate_permit(setup.view_permit())
            result = Mock()
            with patch("playwright.sync_api.Page.wait_for_timeout", autospec=True) as pause:
                self.assertEqual(run_browser_check(browser, result, 0), 0)
            pause.assert_called_once()
            self.assertLessEqual(pause.call_args.args[-1], 15_000)
            status = result.call_args.args[0]
            self.assertEqual((status["http_status"], status["frames_captured"], status["cards_read"]), (200, 0, 0))
            self.assertTrue(status["application_ready"] and status["layer_enabled"] and status["flat"])
            stats = Measurements()
            stats.reset()
            with self.assertRaises(SourceHalted):
                browser.capture(setup.camera, stats)
            with self.assertRaises(SourceHalted):
                browser.read_card(80, 65, 200)
            self.assertEqual(run_browser_check(browser, result, 0), 1)
            self.assertEqual(len(requests), 1)

    def test_explicit_page_check_keeps_headed_and_never_enters_event_processing(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, _ = pilot_fixture(Path(tmp))
            config.write_text(config.read_text(encoding="utf-8").replace('template = "fixture.png"', '')
                              .replace("min_interval_ms = 1", "min_interval_ms = 0"), encoding="utf-8")
            argv = ["traffic_parser", "--source", "live", "--check-page", "--live-profile", str(config),
                    "--channel", "chrome", "--headed", "--interval-ms", "15000"]
            with (patch("traffic_parser.__main__.open_controller", return_value=nullcontext(None)) as browser,
                  patch("traffic_parser.__main__.run_browser_check", return_value=0) as check,
                  patch("traffic_parser.__main__.event_store") as store,
                  patch("traffic_parser.__main__.decode_image") as decode,
                  patch("traffic_parser.__main__.run_diagnostic_pilot") as read_events,
                  patch("sys.stderr")):
                with patch.object(sys, "argv", argv):
                    self.assertEqual(main(), 0)
            browser.assert_called_once()
            self.assertEqual(browser.call_args.args[0], "chrome")
            self.assertFalse(browser.call_args.kwargs["headless"])
            self.assertTrue(browser.call_args.kwargs["live_permit"].view_only)
            check.assert_called_once()
            store.assert_not_called()
            decode.assert_not_called()
            read_events.assert_not_called()

    def test_diagnostic_pilot_reads_all_candidates_without_exporting_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config, image = pilot_fixture(directory)
            setup = LiveProfile.load(config)
            adapter = YandexMapAdapter(setup)
            with open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 700, 420, 1300,
                                 adapter=adapter, device_pixel_ratio=1) as browser:
                requests = intercept(browser, adapter, document=OBSERVED_DOM)
                stats = Measurements()
                stats.reset()
                self.assertTrue(browser.capture(setup.camera, stats).available)
                rgba = cv.cvtColor(image, cv.COLOR_GRAY2RGBA).ravel().tolist()
                marks = [{"id": identifier, "title": "ДТП", "x": x, "y": y, "width": 17,
                          "height": 18, "rgba": rgba}
                         for x, y, identifier in [(65, 45, "fixture-id-a"), (150, 95, "fixture-id-b")]]
                browser.page.evaluate("(data) => { marks = data; paint(); }", marks)
                args = ["traffic_parser", "--source", "live", "--live-profile", str(config), "--diagnostic-pilot",
                        "--card-timeout-ms", "400"]
                records = []
                with (patch.object(sys, "argv", args),
                      patch("traffic_parser.__main__.open_controller", return_value=nullcontext(browser)),
                      patch("traffic_parser.__main__.event_store", wraps=event_store) as store,
                      patch("traffic_parser.__main__.emit", side_effect=records.append)):
                    self.assertEqual(main(), 0)
                store.assert_called_once_with(":memory:")
                self.assertEqual(len(requests), 1)
                self.assertEqual([entry[0] for entry in browser.page.evaluate("window.cardTrace")],
                                 ["click", "close"] * 4)
            events = [row for row in records if row["kind"] == "diagnostic_event"]
            self.assertEqual(len(events), 2)
            event = events[0]
            self.assertTrue(event["card_confirmed"] and event["trfev_read"] and event["event_url_read"])
            self.assertNotIn("trfev", event)
            self.assertNotIn("event_url", event)
            self.assertNotIn("fixture-id", str(records))
            self.assertEqual([row["reobserved"] for row in records if row["kind"] == "cycle"], [0, 2])
            self.assertTrue(records[-1]["repeat_verified"])
            self.assertFalse(records[-1]["state_on_disk"])

    def test_live_profile_configures_detector_without_changing_local_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, image = pilot_fixture(Path(tmp))
            base = ["traffic_parser", "--source", "live", "--live-profile", str(config), "--check-config"]
            with (patch.object(DetectorConfig, "detector", autospec=True, side_effect=DetectorConfig.detector) as build,
                  patch("traffic_parser.__main__.open_controller") as browser,
                  patch("traffic_parser.__main__.emit") as emit):
                with patch.object(sys, "argv", base):
                    self.assertEqual(main(), 0)
                expected_scales = (.75, .875, 1.0, 1.125, 1.25, 1.5)
                settings, templates = build.call_args.args
                self.assertEqual(settings, DetectorConfig(.70, expected_scales))
                np.testing.assert_array_equal(templates[0], image)
                output = emit.call_args.args[0]
                self.assertEqual((output["threshold"], output["scales"]), (.70, expected_scales))
                self.assertFalse(output["network_used"])
                with patch.object(sys, "argv", base + ["--threshold", "0.8", "--scale", "1"]):
                    self.assertEqual(main(), 0)
                self.assertEqual(build.call_args.args[0], DetectorConfig(.8, (1.0,)))
                with patch.object(sys, "argv", ["traffic_parser", "--source", "local", "--check-config"]):
                    self.assertEqual(main(), 0)
                self.assertEqual(build.call_args.args[0].threshold, .85)
            browser.assert_not_called()

    def test_continuous_pilot_detects_new_accident_without_reloading_the_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config, image = pilot_fixture(directory)
            config.write_text(config.read_text(encoding="utf-8").replace(
                "https://yandex.ru/maps/35/krasnodar/probki/", "https://yandex.com/maps/35/krasnodar/traffic/",
            ), encoding="utf-8")
            setup = LiveProfile.load(config)
            adapter = YandexMapAdapter(setup)
            document = OBSERVED_DOM.replace(
                'aria-checked="true">Дорожные события',
                'aria-checked="false" onclick="this.setAttribute(\'aria-checked\', \'true\')">Traffic alerts',
            ).replace(
                '<div class="traffic-road-event-content-view__title"></div>',
                '<div class="traffic-road-event-content-view__title"></div>'
                '<div class="traffic-road-event-content-view__address">Тестовая улица</div>'
                '<div class="traffic-road-event-content-view__description">Right lane</div>'
                '<div class="traffic-road-event-content-view__time">8:15 AM</div>',
            )
            detector = setup.detector_config.detector([decode_image(setup.template.read_bytes())])
            marks = []
            for x, y, scale, title, identifier in (
                (60, 40, .75, "ДТП", "accident-a"),
                (130, 110, 1.0, "Road work", "works"),
                (210, 70, 1.5, "Accident", "accident-b"),
            ):
                pixels, = scaled_templates([image], (scale,))
                height, width = pixels.shape
                marks.append({"id": identifier, "title": title, "x": x, "y": y,
                              "width": width, "height": height,
                              "rgba": cv.cvtColor(pixels, cv.COLOR_GRAY2RGBA).ravel().tolist()})
            with open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 700, 420, 1300,
                                 adapter=adapter, theme="light", device_pixel_ratio=1) as browser:
                requests = intercept(browser, adapter, document=document)
                stats = Measurements()
                stats.reset()
                self.assertTrue(browser.capture(setup.camera, stats).available)
                browser.page.evaluate("(data) => { marks = data; paint(); }", marks[:2])
                records = []
                stop = Event()
                db = directory / "state.db"
                source = YandexMapsSource(browser, setup, 400)

                def record(row):
                    records.append(row)
                    if row["kind"] == "cycle" and row["cycle"] == 1:
                        browser.page.evaluate("(mark) => { marks.push(mark); paint(); }", marks[2])
                    if row["kind"] == "cycle" and row["cycle"] == 3:
                        stop.set()

                summary = run(source, detector, CycleConfig(None, setup.min_interval_ms), db,
                              output=record, stop_event=stop)
                self.assertEqual((summary["candidates"], summary["new"], summary["duplicates"]), (8, 2, 3))
                self.assertEqual(summary["read_errors"], 0)
                self.assertEqual([row["new"] for row in records if row["kind"] == "cycle"], [1, 1, 0])
                event = next(row for row in records if row["kind"] == "new_event" and row["trfev"] == "accident-b")
                self.assertEqual((event["card"]["title"], event["card"]["description"], event["card"]["shown_time"]),
                                 ("Accident", "Right lane", "8:15 AM"))
                self.assertEqual(event["card"]["address"], "Тестовая улица")
                self.assertTrue(event["event_url"].startswith(setup.url))
                self.assertEqual(trfev_from_url(event["event_url"]), "accident-b")
                with redirect_stdout(io.StringIO()) as output:
                    emit_text(event)
                self.assertIn("Место · Тестовая улица", output.getvalue())
                self.assertIn(f"Открыть на карте · {event['event_url']}", output.getvalue())
                for cycle in (row for row in records if row["kind"] == "cycle"):
                    self.assertEqual(cycle["rejected"], 1)
                    self.assertEqual(cycle["camera"]["device_pixel_ratio"], 1)
                    self.assertEqual(cycle["camera"]["capture_box_css"]["x"], 420)
                    detected = sorted((c["x"], c["y"], c["width"], c["height"]) for c in cycle["candidates"])
                    expected = [(60, 40, 13, 14), (130, 110, 17, 18)]
                    if cycle["cycle"] > 1:
                        expected.append((210, 70, 26, 27))
                    self.assertEqual(detected, expected)
                trace = browser.page.evaluate("window.cardTrace")
                self.assertEqual(len(trace), 16)
                for before, after in zip(trace[::2], trace[1::2], strict=True):
                    action, identifier, coordinates, clean = before
                    self.assertEqual((action, after, clean), ("click", ["close", identifier], True))
                    mark = next(mark for mark in marks if mark["id"] == identifier)
                    self.assertEqual(coordinates, [mark["x"], mark["y"]])
                self.assertTrue(browser.page.locator("#place-card").is_visible())
                self.assertEqual(len(requests), 1)

                browser.page.evaluate("(data) => { marks = data; paint(); }", [marks[0] | {"id": None}])
                missing = run(source, detector, CycleConfig(1), db, output=records.append)
                self.assertEqual((missing["candidates"], missing["new"], missing["read_errors"]), (1, 0, 1))
                self.assertEqual(browser.page.locator(".traffic-road-event-balloon").count(), 0)
                self.assertIsNone(trfev_from_url(browser.page.url))
                with closing(sqlite3.connect(db)) as state:
                    saved = state.execute("SELECT trfev FROM parser_events ORDER BY trfev").fetchall()
                self.assertEqual(saved, [("accident-a",), ("accident-b",)])

    def test_sidebar_offset_dpr_and_stale_card(self):
        adapter = YandexMapAdapter(profile())
        stats = Measurements()
        stats.reset()
        with self.open_browser(adapter) as browser:
            intercept(browser, adapter)
            frame = browser.capture(adapter.profile.camera, stats)
            self.assertTrue(frame.available)
            self.assertEqual(frame.camera["device_pixel_ratio"], 2)
            self.assertEqual(frame.camera["region"], {"width": 206, "height": 146})
            browser.page.evaluate("show('old'); area.style.marginLeft = '160px';")
            self.assertTrue(browser.camera_matches(frame))
            result = browser.read_card(80, 65, 400)
            self.assertEqual(result["trfev"], "fresh")
            self.assertEqual(result["card"]["description"], "fresh")
            self.assertEqual(browser.page.evaluate("window.hit"), [80, 65])
            self.assertFalse(browser.page.locator("article").is_visible())
            browser.page.evaluate("show('old'); window.stale = true;")
            self.assertEqual(browser.read_card(80, 65, 220)["status"], "card_error")
            self.assertFalse(browser.page.locator("article").is_visible())
            browser.page.set_viewport_size({"width": 520, "height": 420})
            self.assertFalse(browser.camera_matches(frame))

    def test_observed_selectors_with_place_card_and_cropped_css_click(self):
        example = Path(__file__).with_name("yandex-live.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "fixture.toml"
            config.write_text(example.replace('template = ""', 'template = "unused.png"')
                              .replace("min_interval_ms = 0", "min_interval_ms = 1"), encoding="utf-8")
            setup = LiveProfile.load(config)
        adapter = YandexMapAdapter(setup)
        stats = Measurements()
        stats.reset()
        with open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 700, 420, 1300,
                             adapter=adapter, device_pixel_ratio=1.153846) as browser:
            requests = intercept(browser, adapter, document=OBSERVED_DOM)
            snapshot = browser.capture(setup.camera, stats)
            self.assertTrue(snapshot.available)
            self.assertEqual(snapshot.data_freshness, "unverified")
            self.assertAlmostEqual(snapshot.camera["device_pixel_ratio"], 1.153846, places=5)
            self.assertEqual(snapshot.camera["capture_box_css"]["x"], 420)
            self.assertEqual(snapshot.camera["capture_box_css"]["y"], 96)
            page = browser.page
            for selector in (setup.map_selector, setup.ready_selector, setup.layer_enabled_selector,
                             setup.flat_selector):
                self.assertEqual(page.locator(selector).count(), 1)
            page.locator('[role="checkbox"]').evaluate("(el) => el.setAttribute('aria-checked', 'false')")
            self.assertEqual(page.locator(setup.layer_enabled_selector).count(), 0)
            self.assertEqual(page.locator(setup.ready_selector).count(), 1)
            self.assertFalse(adapter.ready(page))
            available, camera, _ = adapter.inspect(page)
            self.assertFalse(available)
            self.assertTrue(camera["application_ready"])
            page.locator('[role="checkbox"]').evaluate("(el) => el.setAttribute('aria-checked', 'true')")
            page.locator(setup.flat_selector).evaluate("(el) => el.classList.add('_tilted')")
            self.assertFalse(adapter.ready(page))
            page.locator("._tilted").evaluate("(el) => el.classList.remove('_tilted')")
            self.assertTrue(adapter.ready(page))
            for viewport_width, expected_crop_width in ((700, 260), (760, 320)):
                with self.subTest(viewport_width=viewport_width):
                    if viewport_width != 700:
                        page.set_viewport_size({"width": viewport_width, "height": 420})
                        self.assertFalse(browser.camera_matches(snapshot))
                        page.evaluate("paint()")
                    snapshot = browser.capture(setup.camera, stats)
                    self.assertTrue(snapshot.available)
                    frame = decode_image(snapshot.png)
                    self.assertEqual(frame.shape, (146, expected_crop_width))
                    self.assertEqual(frame[65, 80], 0)
                    self.assertEqual(frame[65, 90], 255)
                    page.mouse.click(500, 161)
                    self.assertEqual(page.locator('button[aria-label="Закрыть"]').count(), 2)
                    self.assertEqual(page.locator(setup.close_selector).count(), 1)
                    adapter.card_reader.clear(page, 400)
                    self.assertTrue(page.locator("#place-card").is_visible())
                    self.assertEqual(browser.read_card(80, 65, 400)["trfev"], "fixture-trfev")
                    self.assertEqual(page.evaluate("window.hit"), [80, 65])
                    self.assertEqual(page.locator(".traffic-road-event-balloon").count(), 0)
                    self.assertEqual(page.locator(setup.close_selector).count(), 0)
                    self.assertNotIn("trfev=", page.url)
                    self.assertTrue(page.locator("#place-card").is_visible())
            self.assertEqual(len(requests), 1)

    def test_full_source_records_once_with_unknown_location(self):
        adapter = YandexMapAdapter(profile())
        with tempfile.TemporaryDirectory() as temp, self.open_browser(adapter) as browser:
            requests = intercept(browser, adapter)
            records = []
            source = YandexMapsSource(browser, adapter.profile, 350)
            summary = run(source, lambda _: [Detection(80, 65, .97)], CycleConfig(2),
                          Path(temp) / "state.db", output=records.append)
        self.assertEqual(len(requests), 1)
        self.assertEqual((summary["new"], summary["duplicates"]), (1, 1))
        cycles = [record for record in records if record["kind"] == "cycle"]
        self.assertEqual([row["data_freshness"] for row in cycles], ["unverified", "unverified"])
        self.assertTrue(all(row["application_ready"] and row["frame_available"] for row in cycles))
        event = next(row for row in records if row["kind"] == "new_event")
        self.assertEqual(event["trfev"], "fresh")
        self.assertIsNone(event["location"])

    def test_full_source_accepts_screenshot_enclosing_fractional_css_edges(self):
        document = OBSERVED_DOM.replace("top:96px", "top:95.75px").replace("height:146px", "height:145.75px")
        with tempfile.TemporaryDirectory() as temp:
            path, _ = pilot_fixture(Path(temp))
            setup = LiveProfile.load(path)
            adapter = YandexMapAdapter(setup)
            with open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 700, 420, 1300, adapter=adapter) as browser:
                requests = intercept(browser, adapter, document=document)
                source = YandexMapsSource(browser, setup, 400)
                frame, = source.frames()
                self.assertEqual(len(requests), 1)
        self.assertEqual(frame.image.shape, (147, 260))
        self.assertTrue(source.snapshot.available)
        self.assertEqual(source.snapshot.camera["capture_box_css"]["height"], 145.75)

    def test_rate_limit_stops_and_does_not_retry(self):
        adapter = YandexMapAdapter(profile())
        stats = Measurements()
        stats.reset()
        with self.open_browser(adapter) as browser:
            requests = intercept(browser, adapter, status=429, headers={"Retry-After": "120"})
            for _ in range(2):
                with self.assertRaises(SourceHalted):
                    browser.capture(adapter.profile.camera, stats)
            self.assertEqual(len(requests), 1)
            self.assertEqual(adapter.http_restriction, {
                "status": 429, "host": "yandex.ru", "resource_type": "document",
                "main_document": True, "retry_after": "120",
            })
            self.assertEqual(adapter.restriction_context, {"view": "city", "trigger": "http_main"})

    def test_restriction_context_precedes_halt_and_does_not_log_urls(self):
        adapter = YandexMapAdapter(profile())
        adapter.east_page, adapter.west_page = Mock(), Mock()
        session = Mock()
        session.send.return_value = {"frameTree": {"frame": {"id": "main"}}}
        adapter.guard_document_session(adapter.east_page, session)
        guard = session.on.call_args.args[1]
        original_halt = adapter.halt
        expected = {"view": "east", "trigger": "main_frame"}

        def verify_halt(*args, **kwargs):
            self.assertEqual(adapter.restriction_context, expected)
            original_halt(*args, **kwargs)

        with patch.object(adapter, "halt", side_effect=verify_halt), self.assertLogs("traffic_parser.yandex") as logs:
            guard({"frameId": "main", "requestId": "one",
                   "request": {"url": "https://yandex.ru/showcaptcha?key=offline-secret"}})
            session.send.assert_called_with("Fetch.failRequest", {"requestId": "one", "errorReason": "BlockedByClient"})
            adapter.guard_navigation("https://yandex.ru/captcha", False, adapter.west_page)
        self.assertEqual(adapter.restriction_context, expected)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("view=east trigger=main_frame", logs.output[0])
        self.assertNotIn("offline-secret", logs.output[0])

    def test_restriction_context_follows_response_frame_and_ignores_external_403(self):
        adapter = YandexMapAdapter(profile())
        adapter.sector_page = Mock()
        request = Mock(resource_type="fetch")
        request.frame.page = adapter.sector_page
        request.is_navigation_request.return_value = False
        adapter.observe_response(Mock(request=request, status=403, url="https://third-party.invalid/", headers={}))
        self.assertFalse(adapter.blocked)
        self.assertFalse(adapter.restriction_context)
        adapter.observe_response(Mock(request=request, status=429, url="https://yandex.ru/",
                                      headers={"retry-after": "120"}))
        self.assertEqual(adapter.restriction_context, {"view": "north", "trigger": "http_resource"})
        self.assertEqual(adapter.http_restriction["retry_after"], "120")

    def test_blocked_navigation_is_not_reported_as_temporary_error(self):
        adapter = YandexMapAdapter(profile())

        def cancelled(*_, **__):
            adapter.blocked = True
            raise PlaywrightError("navigation aborted")

        with self.assertRaises(SourceHalted):
            adapter.navigate(Mock(url="about:blank"), cancelled)

    def test_browser_check_separates_transport_exceptions_from_http_without_logging_exception_text(self):
        adapter = YandexMapAdapter(profile())
        browser = Mock(adapter=adapter)
        for error, kind, reason in (
            (PlaywrightTimeout("timeout at ?private=offline-secret"), "TimeoutError", "TimeoutError"),
            (PlaywrightError("net::ERR_EMPTY_RESPONSE at ?private=offline-secret"),
             "PlaywrightError", "net::ERR_EMPTY_RESPONSE"),
        ):
            with self.subTest(kind=kind), patch.object(adapter, "open_public_view", side_effect=error):
                output = Mock()
                self.assertEqual(run_browser_check(browser, output, 0), 1)
                record = output.call_args.args[0]
                self.assertEqual((record["error_kind"], record["reason"], record["http_status"]), (kind, reason, None))
                self.assertNotIn("offline-secret", json.dumps(record))

    def test_loopback_redirect_chain_and_http_errors_are_reported_without_query_parameters(self):
        start = "/maps/35/krasnodar/probki/"
        finish = "/maps/35/krasnodar/traffic/"
        target, status = finish, 200
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                parsed = urlsplit(self.path)
                requests.append(parsed.path)
                if parsed.path == start:
                    self.send_response(302)
                    self.send_header("Location", f"{target}?{parsed.query}&private=offline-secret")
                elif parsed.path == "/ancillary":
                    self.send_response(403)
                    self.send_header("Access-Control-Allow-Origin", "*")
                else:
                    self.send_response(status if parsed.path == finish else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                if parsed.path == finish and status == 200:
                    self.wfile.write(LOCAL_DOM.encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                port = server.server_port
                setup = replace(profile(), url=f"http://127.0.0.1:{port}{start}", min_interval_ms=15_000)
                for target, status, expected, error in (
                    (finish, 200, [302, 200], None),
                    ("/outside", 200, [302], "SourceHalted"),
                    (finish, 429, [302, 429], "SourceHalted"),
                    (finish, 503, [302, 503], "http_response"),
                ):
                    with self.subTest(target=target, status=status):
                        requests.clear()
                        adapter = YandexMapAdapter(setup)
                        # Admit only two routes on the test server. The production allowlist stays HTTPS-only.
                        adapter.allowed_page = lambda url: urlsplit(url).netloc == f"127.0.0.1:{port}" and (
                            urlsplit(url).path in (start, finish)
                        )
                        result = Mock()
                        with open_controller(os.environ.get("PARSER_TEST_CHANNEL"), 600, 420, 1300, adapter=adapter,
                                             live_permit=setup.view_permit()) as browser:
                            self.assertEqual(run_browser_check(browser, result, 0), int(error is not None))
                            record = result.call_args.args[0]
                            self.assertEqual(record.get("error_kind"), error)
                            self.assertNotIn("offline-secret", json.dumps(record))
                            self.assertEqual([row["status"] for row in record["network"]["document_responses"]], expected)
                            self.assertEqual(record["http_status"], expected[-1] if len(expected) > 1 else None)
                            if target == "/outside":
                                self.assertNotIn("/outside", requests)
                                self.assertEqual(record["network"]["blocked_request"]["reason"], "outside_map_scope")
                            elif status == 429:
                                self.assertTrue(record["access_restriction"]["main_document"])
                                with self.assertRaises(SourceHalted):
                                    adapter.open_public_view(browser.page)
                                self.assertEqual(requests.count(finish), 1)
                            elif status == 200:
                                self.assertEqual(browser.page.evaluate("url => fetch(url).then(r => r.status)",
                                                 f"http://localhost:{port}/ancillary?private=offline-secret"), 403)
                                adapter.check_access(browser.page)
                                failures = adapter.network_report()["resource_http_errors"]
                                self.assertIn({"host": "localhost", "map_path": None,
                                               "status": 403, "resource_type": "fetch"}, failures)
                                browser.page.evaluate("""url => {
                                    const link = document.createElement('a');
                                    link.href = url;
                                    link.target = '_blank';
                                    link.textContent = 'Open popup';
                                    document.body.prepend(link);
                                }""", f"http://127.0.0.1:{port}{finish}?popup=1")
                                with browser.context.expect_event("requestfailed", lambda request: "popup=1" in request.url):
                                    browser.page.get_by_text("Open popup").click()
                                self.assertEqual(adapter.blocked_request["reason"], "unexpected_page")
                                self.assertEqual(requests.count(finish), 1)
            finally:
                server.shutdown()
                worker.join()

    def test_http_restrictions_on_background_responses_stop_before_the_next_action(self):
        for status in (401, 403, 429, 451):
            with self.subTest(status=status):
                adapter = YandexMapAdapter(profile())
                stats = Measurements()
                stats.reset()
                with self.open_browser(adapter) as browser:
                    url = "https://yandex.ru/audit-fixture"
                    browser.context.route(url, lambda route: route.fulfill(status=status, body=""))
                    requests = intercept(browser, adapter)
                    self.assertTrue(browser.capture(adapter.profile.camera, stats).available)
                    self.assertEqual(browser.page.evaluate("(url) => fetch(url).then(r => r.status)", url), status)
                    with self.assertRaisesRegex(SourceHalted, f"HTTP {status}"):
                        browser.read_card(80, 65, 100)
                    with self.assertRaisesRegex(SourceHalted, f"HTTP {status}"):
                        browser.capture(adapter.profile.camera, stats, reset=True)
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(adapter.http_restriction["resource_type"], "fetch")
                    self.assertFalse(adapter.http_restriction["main_document"])

    def test_captcha_on_map_page_or_child_frame_halts_without_retry(self):
        for inline in (True, False):
            with self.subTest(inline=inline):
                setup = replace(profile(), blocked_selector="#audit-challenge" if inline else None)
                adapter = YandexMapAdapter(setup)
                stats = Measurements()
                stats.reset()
                challenge = ('<h1 id="audit-challenge">CAPTCHA</h1>' if inline
                             else '<iframe src="https://yandex.ru/showcaptcha"></iframe>')
                with self.open_browser(adapter) as browser:
                    requests = intercept(browser, adapter, document=LOCAL_DOM + challenge)
                    with self.assertRaisesRegex(SourceHalted, "CAPTCHA"):
                        browser.capture(setup.camera, stats)
                    with self.assertRaisesRegex(SourceHalted, "CAPTCHA"):
                        browser.capture(setup.camera, stats)
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(adapter.access_restriction,
                                     "Явное ограничение на странице" if inline else "CAPTCHA")
                    self.assertEqual(adapter.restriction_context,
                                     {"view": "city", "trigger": "visible" if inline else "child_frame"})

    def test_navigation_and_card_actions_share_the_profile_interval(self):
        adapter = YandexMapAdapter(replace(profile(), min_interval_ms=100))
        page = Mock(url=adapter.profile.url)
        times = []
        now = 0.0

        def pause(milliseconds):
            nonlocal now
            now += milliseconds / 1000

        def action(*_, **__):
            nonlocal now
            times.append(now)
            now += .060

        page.wait_for_timeout.side_effect = pause
        with patch("traffic_parser.yandex.time.monotonic", side_effect=lambda: now):
            adapter.navigate(page, action)
            adapter.perform_action(page, action)
            adapter.perform_action(page, action)
        self.assertEqual(len(times), 3)
        for first, second in zip(times, times[1:]):
            self.assertGreaterEqual(second - first + 1e-9, .160)

    def test_grid_moves_to_next_area_after_a_transient_error(self):
        setup = replace(profile(), grid=Bounds(39.024, 45.027, 39.035, 45.034))
        adapter = YandexMapAdapter(setup)
        with tempfile.TemporaryDirectory() as temp, self.open_browser(adapter) as browser:
            # The pilot camera measures the usable map rectangle. Only then can
            # frames() compute the three distinct grid cameras in this fixture.
            requests = intercept(browser, adapter, status=lambda count: 503 if count == 3 else 200)
            records = []
            source = YandexMapsSource(browser, setup, 350)
            summary = run(source, lambda _: [Detection(80, 65, .97)], CycleConfig(3),
                          Path(temp) / "state.db", output=records.append)
        cameras = [camera_from_url(url) for url in requests]
        self.assertEqual(len(cameras), 4)
        self.assertEqual(cameras[0], setup.camera)
        self.assertNotIn(None, cameras)
        self.assertEqual(len(set(cameras)), 4)
        self.assertEqual((summary["new"], summary["duplicates"], summary["unavailable"]), (1, 1, 1))
        cycles = [record for record in records if record["kind"] == "cycle"]
        self.assertEqual([record["status"] for record in cycles], ["events", "unavailable", "events"])
        self.assertEqual(cycles[1]["source_error"], "HTTP 503")
        self.assertEqual(len({record["area_id"] for record in cycles}), 3)

    def test_failed_read_invalidates_other_candidates_in_same_page(self):
        controller = Mock(reload_required=False)
        controller.camera_matches.side_effect = lambda frame: not controller.reload_required
        controller.read_card.return_value = {"status": "card_error", "trfev": None, "card": None}
        setup = profile()
        source = YandexMapsSource(controller, setup, 350)
        overview = ViewSnapshot(True, camera={
            "center": {"latitude": setup.camera.latitude, "longitude": setup.camera.longitude},
            "zoom": setup.camera.zoom, "capture_box_css": {"x": 98, "y": 8, "width": 206, "height": 146},
        }, view=setup.camera)
        for x in (10, 20):
            self.assertEqual(source.read_overview(overview, x, 20)["status"], "card_error")
        self.assertTrue(controller.reload_required)
        controller.read_card.assert_called_once_with(10, 20, 350, snapshot=overview, keep_open=None, previous_reply=None)

    def test_camera_shift_during_pacing_invalidates_the_candidate_before_click(self):
        setup = profile()
        adapter = YandexMapAdapter(setup)
        with self.open_browser(adapter) as browser:
            intercept(browser, adapter)
            source = YandexMapsSource(browser, setup, 350)
            frame = next(source.frames())
            self.assertIsNotNone(frame.image)
            shifted = """() => {
                const url = new URL(location.href);
                url.searchParams.set('ll', '39.1,45.1');
                history.replaceState(null, '', url);
            }"""
            browser.page.evaluate("""() => area.addEventListener('click', () => {
                const url = new URL(location.href);
                url.searchParams.set('ll', '39.03,45.03');
                history.replaceState(null, '', url);
            })""")
            adapter.profile = replace(setup, min_interval_ms=1000)
            with (patch("traffic_parser.yandex.time.monotonic", return_value=100),
                  patch.object(browser.page, "wait_for_timeout",
                               side_effect=lambda _: browser.page.evaluate(shifted)) as wait):
                adapter.last_action = 100
                self.assertEqual(frame.read_card(80, 65)["status"], "card_error")
                wait.assert_called_once()
            self.assertIsNone(browser.page.evaluate("window.hit"))
            self.assertTrue(browser.reload_required)

    def test_detail_cannot_replace_the_overview_with_another_id(self):
        setup = replace(profile(), detail_zoom=16)
        point = Location(None, Coordinates(45.03, 39.03), "calibrated_affine", "approximate", 5)
        controller = Mock()
        view = ViewSnapshot(True, {}, setup.camera, b"png")
        controller.capture.side_effect = [view, view]
        controller.camera_matches.return_value = True
        original = {"status": "ok", "trfev": "first", "card": {"description": "baseline"}}
        controller.read_card.return_value = {"status": "ok", "trfev": "second", "card": {"description": "wrong"}}
        source = YandexMapsSource(controller, setup, 350, lambda _: [Detection(100, 70, .99)])
        source.timings.reset()
        with patch("traffic_parser.yandex.decode_image", return_value=Mock(shape=(140, 200))):
            self.assertEqual(source.read_detail(view, point, original), original)
        self.assertEqual(controller.capture.call_count, 2)
        self.assertEqual(controller.capture.call_args.args[0], setup.camera)


class CalibrationTests(unittest.TestCase):
    def test_requires_matching_camera_geometry_hull_and_independent_check(self):
        def point(x, y):
            return [x, y, 45.03 - y * 0.00001, 39.03 + x * 0.000015]

        calibration = Calibration.fit(
            [45.03, 39.03], 15, [200, 140], [600, 420], 2, [85, 12],
            [point(10, 10), point(180, 10), point(10, 120), point(180, 120)],
            [point(100, 70)], 10,
        )
        camera = {"flat": True, "rotation": 0, "center": {"latitude": 45.03, "longitude": 39.03}, "zoom": 15,
                  "region": {"width": 200, "height": 140}, "viewport": {"width": 600, "height": 420},
                  "device_pixel_ratio": 2, "capture_box_css": {"x": 85, "y": 12}}
        located = calibration.locate(camera, 100, 70)
        self.assertEqual(located.accuracy, "approximate")
        self.assertIsNone(located.accuracy_m)
        self.assertAlmostEqual(located.coordinates.latitude, point(100, 70)[2])
        self.assertIsNone(calibration.locate(camera | {"rotation": 45}, 100, 70))
        self.assertIsNone(calibration.locate(camera | {"rotation": None}, 100, 70))
        self.assertIsNone(calibration.locate(camera | {"zoom": 16}, 100, 70))
        self.assertIsNone(calibration.locate(camera | {"capture_box_css": {"x": 90, "y": 12}}, 100, 70))
        self.assertIsNone(calibration.locate(camera, 195, 135))
        with self.assertRaises(ValueError):
            Calibration.fit([45.03, 39.03], 15, [200, 140], [600, 420], 2, [85, 12],
                            [point(10, 10), point(180, 10), point(10, 120)], [point(10, 10)], 10)
