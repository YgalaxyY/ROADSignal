"""Adapters for the existing local Canvas fixture."""

import math
from dataclasses import replace

from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.core import Frame
from experiments.traffic_canvas.coverage import point_from_pixel, project, projected_location
from experiments.traffic_canvas.probe import decode_image, load_scene, read_card_at

from .browser import Measurements, resolve_location


class SceneAdapter:
    """Navigation, readiness, camera and card actions specific to the fixture."""

    def __init__(self, theme="light"):
        self.theme = theme

    def open(self, page, timeout_ms):
        return load_scene(page, timeout_ms)

    def set_view(self, page, patch):
        view = patch.get("view", {}) | {"theme": self.theme}
        page.evaluate("patch => { void applyFrame(patch); }", patch | {"view": view})

    def wait_ready(self, page, timeout_ms):
        page.wait_for_function("""() => {
            const status = document.querySelector('#map-status');
            return status && ['', 'Карта недоступна'].includes(status.textContent);
        }""", timeout=timeout_ms)

    def inspect(self, page):
        # The pixel origin and scale below belong to the fixture projection.
        state = page.evaluate("""() => ({
            available: document.querySelector('#map-status').textContent === '',
            view: {...view},
            region: {width: map.width, height: map.height},
            viewport: {width: innerWidth, height: innerHeight},
            devicePixelRatio,
            visualScale: visualViewport.scale,
        })""")
        view, region = state["view"], state["region"]
        camera = {
            "center": point_from_pixel(view, region["width"] / 2, region["height"] / 2),
            "zoom": 15 + math.log2(view["scale"]), "theme": view["theme"], "flat": True,
            "projection": "fixture_only", "rotation": 0, "tilt": 0,
            "region": region, "viewport": state["viewport"],
            "device_pixel_ratio": state["devicePixelRatio"], "visual_scale": state["visualScale"],
        }
        return state["available"], camera, view

    def estimate(self, view, x, y):
        return projected_location(view, x, y)

    def read_card(self, page, canvas, x, y, timeout_ms):
        return read_card_at(page, canvas, x, y, timeout_ms)


class BrowserSource:
    name = "local_canvas"

    def __init__(self, controller, definitions, card_timeout_ms, *, verified_location=None, estimate=None,
                 detail_detector=None):
        self.controller = controller
        self.definitions = iter(definitions)
        self.card_timeout_ms = card_timeout_ms
        self.verified_location = verified_location
        self.estimate = estimate
        self.detail_detector = detail_detector
        self.timings = Measurements()

    def frames(self):
        self.timings.reset()
        self.candidates = []
        self.rejected = 0
        self.detail_checks = 0
        definition = next(self.definitions, None)
        name = definition["name"] if definition else "steady"
        patch = definition["patch"] if definition else {}
        self.area_id = definition.get("area_id", "canvas") if definition else "canvas"
        snapshot = self.controller.capture(patch, self.timings, reset=name == "restart")
        self.snapshot = snapshot
        image = None
        if snapshot.available:
            try:
                image = self.timings.measure("decode", decode_image, snapshot.png)
                region = snapshot.camera["region"]
                if image.shape != (region["height"], region["width"]):
                    raise ValueError("Снимок и размеры области карты расходятся.")
            except ValueError:
                image = None
                self.controller.reload_required = True
                self.snapshot = replace(snapshot, available=False, error="InvalidImage", source_state="error")
        detail_points = {}

        def read_card(x, y):
            def guarded_read():
                if self.controller.camera_matches(snapshot):
                    reply = self.controller.read_card(x, y, self.card_timeout_ms)
                    if self.controller.camera_matches(snapshot):
                        if reply["status"] != "card_error" or self.detail_detector is None:
                            return reply
                        self.detail_checks += 1
                        detail, point = self.timings.measure("detail", self.read_detail, snapshot, patch, x, y)
                        if point is not None:
                            detail_points[x, y] = point
                        return detail
                return {"status": "card_error", "trfev": None, "card": None}

            result = self.timings.measure("card", guarded_read)
            if result["status"] == "not_accident":
                self.rejected += 1
            return result

        def locate(x, y):
            view, px, py = detail_points.get((x, y), (snapshot.view, x, y))
            estimate = None
            if self.estimate is not None and view is not None:
                estimate = lambda *_: self.estimate(view, px, py)
            return self.timings.measure(
                "location", resolve_location, x, y, verified=self.verified_location, estimate=estimate,
            )

        yield Frame(name, self.name, image, read_card, locate, observation={
            "observed_at": snapshot.observed_at, "area_id": self.area_id, "origin": "synthetic",
        })

    def read_detail(self, overview, patch, x, y):
        failure = {"status": "card_error", "trfev": None, "card": None}
        point = point_from_pixel(overview.view, x, y)
        world_x, world_y = project(point["longitude"], point["latitude"])
        region = overview.camera["region"]
        cx, cy = region["width"] / 2, region["height"] / 2
        scale = overview.view["scale"] * 1.25
        controls = {key: patch[key] for key in ("available", "cardDelayMs", "occlusions") if key in patch}
        target = overview.view | {"x": world_x - cx / scale, "y": world_y - cy / scale, "scale": scale}
        reply, ref = failure, None
        try:
            detail = self.controller.capture(controls | {"view": target}, self.timings)
            if detail.available:
                hits = self.detail_detector(decode_image(detail.png))
                nearby = [hit for hit in hits if math.hypot(hit.x - cx, hit.y - cy) <= 8]
                if len(nearby) == 1 and self.controller.camera_matches(detail):
                    hit = nearby[0]
                    overlaps = any(other is not hit and math.hypot(other.x - hit.x, other.y - hit.y)
                                   <= max(other.width or 0, hit.width or 0) / 2 for other in hits)
                    if not overlaps:
                        reply = self.controller.read_card(hit.x, hit.y, self.card_timeout_ms)
                        if self.controller.camera_matches(detail) and reply["status"] == "ok":
                            ref = detail.view, hit.x, hit.y
                        elif reply["status"] == "ok":
                            reply = failure
        except (PlaywrightError, ValueError):
            reply, ref = failure, None
        finally:
            restored = self.controller.capture(controls | {"view": overview.view}, self.timings)
        if not restored.available or not self.controller.camera_matches(overview):
            self.controller.reload_required = True
            return failure, None
        return reply, ref
