"""Permission-gated Yandex Maps UI adapter. No private data interfaces."""

import math
import time
from dataclasses import asdict, replace
from itertools import cycle
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import Frame, SourceHalted
from experiments.traffic_canvas.coverage import coverage_plan
from experiments.traffic_canvas.probe import BALLOON, FIELD, decode_image, parse_card, trfev_from_url

from .browser import Measurements, click_point
from .live_profile import HOST, ROUTES, Camera, LivePermit


CARD_ERROR = {"status": "card_error", "trfev": None, "card": None}


def camera_from_url(url):
    query = parse_qs(urlsplit(url).query)
    try:
        ll, = query["ll"]
        z, = query["z"]
        lon, lat = map(float, ll.split(","))
        return Camera(lat, lon, float(z))
    except (KeyError, ValueError):
        return None


def matches_camera(actual, expected):
    return actual is not None and (
        abs(actual.latitude - expected.latitude) <= 0.000005
        and abs(actual.longitude - expected.longitude) <= 0.000005
        and abs(actual.zoom - expected.zoom) <= 0.02
    )


class FreshCardReader:
    def __init__(self, close_selector, check_access):
        self.close_selector = close_selector
        self.check_access = check_access

    def clear(self, page, timeout_ms):
        self.check_access(page)
        balloon = page.locator(BALLOON)
        if balloon.count():
            page.locator(self.close_selector).filter(visible=True).click(timeout=timeout_ms)
        balloon.wait_for(state="hidden", timeout=timeout_ms)
        page.wait_for_function("() => !new URL(location.href).searchParams.has('trfev')", timeout=timeout_ms)
        self.check_access(page)

    def read(self, page, click, timeout_ms):
        previous = trfev_from_url(page.url)
        self.clear(page, timeout_ms)
        reply = CARD_ERROR
        try:
            click()
            balloon = page.locator(BALLOON)
            balloon.locator(FIELD + "title").wait_for(state="visible", timeout=timeout_ms)
            self.check_access(page)
            card = parse_card(balloon, timeout_ms)
            if card is None:
                reply = {"status": "not_accident", "trfev": None, "card": None}
            else:
                page.wait_for_function("""previous => {
                    const ids = new URL(location.href).searchParams.getAll('trfev');
                    return ids.length === 1 && ids[0].trim() && ids[0] !== previous;
                }""", arg=previous, timeout=timeout_ms)
                url = page.url
                identifier = trfev_from_url(url)
                # Read after the URL settles and reject a second replacement during extraction.
                card = parse_card(balloon, timeout_ms)
                self.check_access(page)
                if identifier and card and identifier == trfev_from_url(page.url) and balloon.count() == 1:
                    reply = {"status": "ok", "trfev": identifier, "card": asdict(card), "event_url": url}
        except SourceHalted:
            raise
        except (PlaywrightTimeout, ValueError):
            pass
        finally:
            self.clear(page, timeout_ms)
        return reply


class YandexMapAdapter:
    def __init__(self, profile):
        self.profile = profile
        self.permit = None
        self.blocked = False
        self.last_navigation = None
        self.target = profile.camera
        self.card_reader = FreshCardReader(profile.close_selector, self.check_access)

    def validate_permit(self, permit):
        if not isinstance(permit, LivePermit) or permit.url != self.profile.url or not permit.basis.strip():
            raise SourceHalted("Профиль не разрешён для автоматизированного доступа.")
        self.permit = permit

    @staticmethod
    def allowed_page(url):
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc == HOST and parts.path.rstrip("/") in ROUTES

    def configure_context(self, context):
        def guard(route):
            request = route.request
            if request.is_navigation_request() and not self.allowed_page(request.url):
                try:
                    main_frame = request.frame.parent_frame is None
                except PlaywrightError:
                    main_frame = True
                if main_frame:
                    self.blocked = True
                    route.abort()
                    return
            route.continue_()

        context.route("**/*", guard)

    def check_access(self, page):
        selector = self.profile.blocked_selector
        if (self.blocked or not self.allowed_page(page.url)
                or (selector and page.locator(selector).filter(visible=True).count())):
            self.blocked = True
            raise SourceHalted("Карта перенаправила страницу или показала ограничение. Автоматический доступ остановлен.")

    def open(self, page, timeout_ms):
        return page.locator(self.profile.map_selector)

    def navigate(self, operation, *args):
        if self.last_navigation is not None:
            remaining = self.profile.min_interval_ms / 1000 - (time.monotonic() - self.last_navigation)
            if remaining > 0:
                time.sleep(remaining)
        self.last_navigation = time.monotonic()
        try:
            return operation(*args, wait_until="domcontentloaded")
        except PlaywrightError:
            if self.blocked:
                raise SourceHalted("Остановка после перенаправления за пределы разрешённой карты.") from None
            raise

    def set_view(self, page, camera):
        if self.permit is None or self.blocked:
            raise SourceHalted("Автоматизированный доступ не разрешён или остановлен.")
        self.target = camera
        if page.url != "about:blank":
            self.check_access(page)
        current = camera_from_url(page.url)
        if matches_camera(current, camera) and not trfev_from_url(page.url):
            response = self.navigate(page.reload) if self.profile.refresh == "reload" else None
        else:
            query = urlencode({"ll": f"{camera.longitude:.8f},{camera.latitude:.8f}", "z": camera.zoom})
            response = self.navigate(page.goto, f"{self.profile.url}?{query}")
        self.check_access(page)
        if response and response.status in (401, 403, 429, 451):
            self.blocked = True
            raise SourceHalted(f"Ограничение доступа HTTP {response.status}. Повторы остановлены.")
        if response and response.status >= 400:
            raise PlaywrightError(f"Карта недоступна. HTTP {response.status}.")

    def ready(self, page):
        selectors = (self.profile.ready_selector, self.profile.layer_enabled_selector, self.profile.flat_selector)
        return all(page.locator(selector).filter(visible=True).count() == 1 for selector in selectors)

    def wait_ready(self, page, timeout_ms):
        self.check_access(page)
        for selector in (self.profile.ready_selector, self.profile.layer_enabled_selector, self.profile.flat_selector):
            try:
                page.locator(selector).wait_for(state="visible", timeout=timeout_ms)
            finally:
                self.check_access(page)

    def inspect(self, page):
        self.check_access(page)
        current = camera_from_url(page.url)
        viewport = page.viewport_size
        box = page.locator(self.profile.map_selector).bounding_box()
        available = matches_camera(current, self.target) and bool(box and viewport) and self.ready(page)
        camera = {
            "center": {"latitude": current.latitude, "longitude": current.longitude} if current else None,
            "zoom": current.zoom if current else None, "viewport": viewport,
            "region": {"width": round(box["width"]), "height": round(box["height"])} if box else None,
            "device_pixel_ratio": page.evaluate("() => window.devicePixelRatio"),
            "flat": available,
            "readiness": "ready" if available else "camera_or_layer_unverified",
        }
        return available, camera, current

    def read_card(self, page, region, x, y, timeout_ms):
        def click():
            box = region.bounding_box(timeout=timeout_ms)
            if box is None:
                raise ValueError("Область карты исчезла перед кликом.")
            point = click_point(box, page.viewport_size, x, y)
            # Stop if a sidebar or overlay outside the map intercepts this pixel.
            if not region.evaluate("(el, p) => el.contains(document.elementFromPoint(...p))", point):
                raise ValueError("Точка перекрыта элементом вне карты.")
            page.mouse.click(*point)

        return self.card_reader.read(page, click, timeout_ms)


class YandexMapsSource:
    name = "yandex_live"

    def __init__(self, controller, profile, card_timeout_ms, detail_detector=None):
        self.controller = controller
        self.profile = profile
        self.card_timeout_ms = card_timeout_ms
        self.detail_detector = detail_detector
        self.timings = Measurements()
        self.areas = None
        self.grid_size = None

    def locate(self, snapshot, x, y):
        for calibration in self.profile.calibrations:
            if point := calibration.locate(snapshot.camera, x, y):
                return point
        return None

    def frames(self):
        self.timings.reset()
        self.candidates = []
        self.rejected = self.detail_checks = 0
        self.area_id, camera = next(self.areas) if self.areas is not None else ("pilot", self.profile.camera)
        overview = self.snapshot = self.controller.capture(camera, self.timings)
        image = None
        if overview.available:
            try:
                image = self.timings.measure("decode", decode_image, overview.png)
                box = overview.camera["capture_box_css"]
                if any(abs(dim - box[key]) > 1 for dim, key in zip(image.shape[::-1], ("width", "height"))):
                    raise ValueError("Размер снимка не совпадает с CSS-областью карты.")
                overview.camera["region"] = dict(zip(("width", "height"), image.shape[::-1]))
            except ValueError:
                image = None
                self.controller.reload_required = True
                self.snapshot = replace(overview, available=False, source_state="error", error="InvalidImage")
        if image is not None and self.areas is not None and image.shape[::-1] != self.grid_size:
            image = None
            self.areas = None
            self.snapshot = replace(overview, available=False, source_state="error", error="GridGeometryChanged")
        if image is not None and self.areas is None and self.profile.grid is not None:
            self.grid_size = image.shape[::-1]
            grid = coverage_plan(self.profile.grid, camera.zoom, self.profile.overlap, image.shape[::-1])
            self.areas = cycle((cell["area_id"], Camera(**cell["center"], zoom=camera.zoom)) for cell in grid)

        def read_card(x, y):
            try:
                reply = self.timings.measure("card", self.read_overview, overview, x, y)
                self.rejected += reply["status"] == "not_accident"
                return reply
            except PlaywrightError:
                self.controller.reload_required = True
                return CARD_ERROR

        def locate(x, y):
            return self.timings.measure("location", self.locate, overview, x, y)

        yield Frame(self.area_id, self.name, image, read_card, locate, observation={
            "observed_at": self.snapshot.observed_at, "area_id": self.area_id, "origin": "live",
        })

    def read_overview(self, overview, x, y):
        if not self.controller.camera_matches(overview):
            return CARD_ERROR
        reply = self.controller.read_card(x, y, self.card_timeout_ms)
        if reply["status"] == "card_error":
            # A late DOM response from this click must not be reused for the next candidate.
            self.controller.reload_required = True
            return reply
        if not self.controller.camera_matches(overview):
            # An automatic map pan invalidates all other positions from this snapshot.
            self.controller.reload_required = True
            return CARD_ERROR
        if (reply["status"] != "ok" or self.detail_detector is None or self.profile.detail_zoom is None
                or reply["card"].get("coordinates")):
            return reply
        point = self.locate(overview, x, y)
        if point is None:
            return reply
        self.detail_checks += 1
        return self.timings.measure("detail", self.read_detail, overview, point, reply)

    def read_detail(self, overview, point, original):
        coords = point.coordinates
        target = Camera(coords.latitude, coords.longitude, self.profile.detail_zoom)
        improved = original
        try:
            detail = self.controller.capture(target, self.timings)
            if detail.available:
                image = decode_image(detail.png)
                cx, cy = image.shape[1] / 2, image.shape[0] / 2
                hits = [hit for hit in self.detail_detector(image) if math.hypot(hit.x - cx, hit.y - cy) <= 24]
                if len(hits) == 1 and self.controller.camera_matches(detail):
                    reply = self.controller.read_card(hits[0].x, hits[0].y, self.card_timeout_ms)
                    if (reply["status"] == "ok" and reply["trfev"] == original["trfev"]
                            and self.controller.camera_matches(detail)):
                        improved = {**reply, "card": original["card"] | {
                            key: value for key, value in reply["card"].items() if value is not None
                        }}
        except SourceHalted:
            raise
        except (PlaywrightError, ValueError):
            pass
        restored = self.controller.capture(overview.view, self.timings)
        if not restored.available or not self.controller.camera_matches(overview):
            self.controller.reload_required = True
        return improved
