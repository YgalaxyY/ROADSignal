"""Cooperative, low-priority capture of a confirmed incident's public map card."""

import logging
import math
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

import cv2 as cv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import SourceHalted
from experiments.traffic_canvas.coverage import Bounds, project, unproject
from experiments.traffic_canvas.probe import ACCIDENT_TITLES, BALLOON, FIELD, Coordinates, Location, decode_image, trfev_from_url

from .geo import (PAIRED_DETAIL_MARGIN_M, PairedLocation, detail_pair_points, distance_m,
                  restore_location, verified_overview_location)
from .live_profile import REGIONAL_MAP_HOST, Camera, is_city_traffic_page
from .road_event_tiles import tiles_covering
from .road_event_vector import decode_events
from .vector_alerts import tile_point
from .yandex import (
    CENTER_TOLERANCE_CSS, DETAIL_PROJECTION_MARGIN_M, ROAD_EVENT_MAX_AGE, ROAD_EVENT_RENDER_SETTLE_SECONDS,
    camera_from_url, encode_map_preview, matches_camera,
)


LOG = logging.getLogger(__name__)
MAX_STEP_MS = 850
MAX_SETUP_SECONDS = 25
MAX_JOB_SECONDS = 20
PHOTO_JOB_SECONDS = 40
FAILED_TILE_GRACE_SECONDS = 8
ANCHOR_EDGE_CSS = 28
ANCHOR_MATCH_CSS = 22
LOCAL_TILE_RADIUS_M = 65
# Tighten the boundary check only when the selected card anchor agrees
# with the unique, same-ID point from the same z16/17 layer.
DETAIL_ANCHOR_AGREEMENT_M = 10
DETAIL_VECTOR_MARGIN_M = 30
KRASNODAR_TIME = timezone(timedelta(hours=3))
RELATIVE_CARD_DAY = re.compile(r"\b(?:сегодня|вчера|today|yesterday|bugün|dün)\b", re.I)
RELATIVE_CARD_AGE = re.compile(r"\b(?:назад|ago|önce)\b", re.I)


@dataclass(frozen=True)
class DetailStep:
    state: str
    preview: bytes | None = None
    location: Location | None = None
    reason: str | None = None
    card_time: tuple[str, str] | None = None


@dataclass(frozen=True)
class _Photo:
    job: Future
    geometry: dict
    camera: Camera
    projection: bool
    submitted_at: float
    card_time: tuple[str, str] | None = None


def _matched_hit(detector, image, geometry, clip=None):
    expected = clip or geometry
    if abs(image.shape[0] - expected["height"]) > 1 or abs(image.shape[1] - expected["width"]) > 1:
        return None
    anchor_x, anchor_y = geometry["anchorX"], geometry["anchorY"]
    radius = 2 * ANCHOR_MATCH_CSS
    left, top = max(0, int(anchor_x) - radius), max(0, int(anchor_y) - radius)
    region = image if clip is not None else image[top:int(anchor_y) + radius + 1, left:int(anchor_x) + radius + 1]
    hits = [hit for hit in detector(region)
            if math.hypot(hit.x + left - anchor_x, hit.y + top - anchor_y) <= ANCHOR_MATCH_CSS]
    return replace(hits[0], x=hits[0].x + left, y=hits[0].y + top) if len(hits) == 1 else None


def _prepare_photo(png, geometry, detector, coarse, scan_neighbors):
    """CPU only. The detector closes over read-only templates, never a browser or database."""
    started = time.monotonic()
    image = decode_image(png) if detector is not None and (coarse or scan_neighbors) else None
    hit = _matched_hit(detector, image, geometry) if coarse and image is not None else None
    preview = encode_map_preview(png, hit)
    nearby = ()
    if (preview and scan_neighbors and image is not None
            and image.shape == (round(geometry["height"]), round(geometry["width"]))):
        try:
            nearby = detector(image)
        except (TypeError, ValueError, cv.error) as error:
            LOG.info("background_marker_neighbor_unavailable error=%s", type(error).__name__)
    return preview, hit, nearby, time.monotonic() - started


@dataclass(frozen=True)
class _Target:
    identifier: str
    url: str
    camera: Camera
    location: Location
    coarse: bool
    card: dict
    card_read_at: str | None


def _target(event, *, recenter=False, retry_z16=False):
    identifier = event["trfev"]
    source_url = event.get("event_url")
    if not identifier or not isinstance(source_url, str):
        return None
    parts = urlsplit(source_url)
    if not is_city_traffic_page(parts) or trfev_from_url(source_url) != identifier:
        return None
    card = event.get("card") or {}
    stored = event.get("location") or {}
    if point := stored.get("coordinates"):
        location = restore_location(stored)
    elif point := card.get("coordinates"):
        location = Location(card.get("address"), Coordinates(**point), "card_description", "unknown")
    elif overview := verified_overview_location(event):
        location = Location(None, Coordinates(**overview["coordinates"]), "map_overview_projection", "approximate",
                            overview["accuracy_m"])
    else:
        return None
    point = location.coordinates
    coarse = (location.method == "map_overview_projection" or location.accuracy == "unknown"
              or (location.accuracy_m is not None and location.accuracy_m > 100))
    zoom = 17 if not coarse or (recenter and location.method == "public_card_footprint") else 16
    if recenter and retry_z16:
        zoom = 16
    camera = Camera(point.latitude, point.longitude, zoom)
    url = parts._replace(query=urlencode({"ll": f"{point.longitude:.8f},{point.latitude:.8f}",
                                         "z": zoom, "trfev": identifier}), fragment="").geturl()
    return _Target(identifier, url, camera, location, coarse, card, event.get("card_time_read_at"))


def _remaining_ms(deadline):
    return max(1, int((deadline - time.monotonic()) * 1_000))


def _required_tiles(geometry, camera):
    x, y = project(camera.longitude, camera.latitude)
    width, height = geometry["width"], geometry["height"]
    scale = 2 ** (camera.zoom - 15)
    anchor = unproject(x + (geometry["anchorX"] - width / 2) / scale,
                       y + (geometry["anchorY"] - height / 2) / scale)
    return _nearby_tiles(anchor["latitude"], anchor["longitude"], round(camera.zoom), LOCAL_TILE_RADIUS_M)


def _nearby_tiles(latitude, longitude, zoom, radius):
    lat_margin = radius / 110_000
    lon_margin = lat_margin / math.cos(math.radians(latitude))
    return tiles_covering(Bounds(longitude - lon_margin, latitude - lat_margin,
                                  longitude + lon_margin, latitude + lat_margin), zoom)


def _same_card_details(target, current):
    for field in ("description", "shown_time"):
        expected = target.card.get(field)
        if expected and " ".join(expected.split()).casefold() != (current[field] or "").casefold():
            return False
    shown_time = target.card.get("shown_time") or current["shown_time"]
    if not shown_time:
        return True
    if RELATIVE_CARD_AGE.search(shown_time):
        return False
    if not RELATIVE_CARD_DAY.search(shown_time):
        return True
    if not target.card.get("shown_time") or not target.card_read_at:
        return False
    read_at = datetime.fromisoformat(target.card_read_at)
    return (read_at.utcoffset() is not None
            and read_at.astimezone(KRASNODAR_TIME).date() == datetime.now(KRASNODAR_TIME).date())


_CARD_VIEW = r"""({mapSelector, cardSelector, field, readySelector, layerSelector,
                  flatSelector, titles, regional, edge, expected}) => {
    const visibility = document.visibilityState;
    const issue = name => ({issue: name, visibility});
    const ids = new URL(location.href).searchParams.getAll('trfev');
    if (ids.length !== 1 || ids[0] !== expected) return issue('public_id');
    const visible = el => {
        const r = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return r.width && r.height && style.visibility === 'visible' && style.display !== 'none';
    };
    const visibleMatches = selector => [...document.querySelectorAll(selector)].filter(visible);
    const maps = visibleMatches(mapSelector);
    const cards = visibleMatches(cardSelector);
    if (maps.length !== 1 || visibleMatches(readySelector).length !== 1) return issue('map_not_ready');
    if (cards.length !== 1) return issue('card_not_visible');
    const checked = visibleMatches('[role="checkbox"][aria-checked="true"]').filter(el =>
        /^(Дорожные события|Road events|Traffic alerts|Yol uyarıları)$/i.test(el.textContent.trim()));
    if (checked.length !== 1 && (!layerSelector || visibleMatches(layerSelector).length !== 1))
        return issue('traffic_layer_control');
    if (visibleMatches(flatSelector).length !== 1 && (!regional ||
        visibleMatches('.map-tilt-rotate-control__tilt').length)) return issue('map_not_flat');
    const card = cards[0];
    const text = suffix => card.querySelector(field + suffix)?.innerText.trim().replace(/\s+/g, ' ') || null;
    const title = text('title');
    const description = text('description'), shownTime = text('time'), address = text('address');
    if (!titles.includes(title?.toLowerCase()) || !(description || shownTime || address))
        return issue('accident_fields_missing');
    const map = maps[0];
    const b = map.getBoundingClientRect();
    const c = card.getBoundingClientRect();
    const anchorX = (c.left + c.right) / 2;
    const anchorY = c.bottom;
    if (b.left < -0.5 || b.top < -0.5 || b.right > innerWidth + 0.5 || b.bottom > innerHeight + 0.5 ||
        c.left < b.left || c.right > b.right || c.top < b.top || c.bottom > b.bottom - edge ||
        anchorX <= b.left + edge || anchorX >= b.right - edge ||
        !map.contains(document.elementFromPoint(anchorX, anchorY + 4))) return issue('card_outside_map');
    return {width: b.width, height: b.height, left: b.left, top: b.top,
            anchorX: anchorX - b.left, anchorY: anchorY - b.top,
            cardLeft: c.left - b.left, cardTop: c.top - b.top, cardWidth: c.width, cardHeight: c.height,
            card: {title, description, shown_time: shownTime, address},
            href: location.href, viewportWidth: innerWidth, viewportHeight: innerHeight,
            dpr: devicePixelRatio, visibility};
}"""


def matches_css_box(box, expected):
    return all(math.isclose(box[key], expected[key], rel_tol=0, abs_tol=0.01)
               for key in ("x", "y", "width", "height"))


def matches_dpr(actual, expected):
    return math.isclose(actual, expected, rel_tol=0, abs_tol=0.000001)


def read_card_geometry(adapter, page, camera, identifier, deadline, *, poll=True, probe=None):
    adapter.check_access(page)
    location = urlsplit(page.url)
    if not is_city_traffic_page(location):
        if probe is not None:
            probe["issue"] = "public_map_route"
        return None
    if not matches_camera(camera_from_url(page.url), camera):
        if probe is not None:
            probe["issue"] = "camera_changed"
        return None
    profile = adapter.profile
    selector = profile.layer_enabled_selector
    timeout = _remaining_ms(deadline)
    args = {
        "mapSelector": profile.map_selector, "cardSelector": BALLOON.removesuffix(":visible"),
        "field": FIELD, "readySelector": profile.ready_selector,
        "layerSelector": selector if selector and ":" not in selector else None,
        "flatSelector": profile.flat_selector, "titles": sorted(ACCIDENT_TITLES),
        "regional": (location.hostname == REGIONAL_MAP_HOST and not profile.calibrations
                     and profile.verified_window is None), "edge": ANCHOR_EDGE_CSS, "expected": identifier,
    }
    try:
        if poll:
            result = page.wait_for_function(
                f"arg => {{const view = ({_CARD_VIEW})(arg); return !view.issue && view;}}",
                arg=args, polling=50, timeout=timeout,
            )
            try:
                geometry = result.json_value()
            finally:
                with suppress(PlaywrightError):
                    result.dispose()
        else:
            geometry = page.locator("body").evaluate(f"(_, arg) => ({_CARD_VIEW})(arg)", args,
                                                     timeout=min(timeout, 50))
    except PlaywrightTimeout:
        adapter.check_halted()
        if probe is not None:
            probe["issue"] = "dom_timeout"
        return None
    if probe is not None:
        probe.update({key: geometry.get(key) for key in ("issue", "visibility", "viewportWidth", "viewportHeight", "dpr")})
    if geometry.get("issue"):
        return None
    if (not is_city_traffic_page(urlsplit(geometry["href"]))
            or not matches_camera(camera_from_url(geometry["href"]), camera)):
        return None
    return geometry


def capture_card_png(page, region, deadline, *, clip=None):
    card = page.locator(BALLOON)
    source = card.get_by_text(re.compile(r"^(Источник|Source|Kaynak)\s*:", re.I))
    options = {"scale": "css", "timeout": _remaining_ms(deadline),
               "mask": [source, card.locator(f"{FIELD}source, {FIELD}source-link, a")], "mask_color": "#ffffff"}
    return page.screenshot(clip=clip, **options) if clip is not None else region.screenshot(**options)


def _capture_marker_clip(page, clip, deadline):
    # Only for internal ID/position checks. Leave the alert photo, controls,
    # access prompts, and the card's layout and hit area untouched.
    selector = BALLOON.removesuffix(":visible")
    return page.screenshot(clip=clip, scale="css", timeout=_remaining_ms(deadline),
                           style=f"{selector} {{ opacity: 0 !important; transition: none !important; }}")


class BackgroundMapPage:
    """Own one registered public-map slot without selecting it in the browser."""

    def __init__(self, controller, *, slot="detail", separate_window=False):
        self.controller = controller
        self.adapter = controller.adapter
        self.slot = slot
        self.separate_window = separate_window
        self.page = None
        self.region = None
        self.session = None
        self.target_id = None
        self.existing_pages = ()

    def close(self):
        if self.page is not None:
            with suppress(PlaywrightError):
                self.page.close()
        elif self.session is not None and self.target_id is not None:
            with suppress(PlaywrightError):
                self.session.send("Target.closeTarget", {"targetId": self.target_id})
        if self.session is not None:
            with suppress(PlaywrightError):
                self.session.detach()
        self.adapter.release_background_slot(self.slot, self)
        self.page = self.region = self.session = self.target_id = None
        self.existing_pages = ()

    def open(self):
        self.adapter.require_event_access()
        context = self.controller.context
        primary = self.controller.page
        if primary is None or primary.is_closed() or context.browser is None:
            return False
        if not self.adapter.reserve_background_slot(self.slot, self):
            return False
        metadata = context.new_cdp_session(primary)
        try:
            context_id = metadata.send("Target.getTargetInfo")["targetInfo"].get("browserContextId")
        finally:
            metadata.detach()
        if not context_id:
            self.adapter.release_background_slot(self.slot, self)
            return False
        self.existing_pages = tuple(context.pages)
        self.session = context.browser.new_browser_cdp_session()
        options = {"url": "about:blank", "browserContextId": context_id, "background": True}
        if self.slot == "sector" or self.separate_window:
            # Separate windows keep their own map surfaces active in the shared browser.
            options.update(newWindow=True, background=False)
        try:
            with context.expect_page(timeout=MAX_STEP_MS):
                self.target_id = self.session.send("Target.createTarget", options)["targetId"]
            self.attach()
        except PlaywrightError:
            self.close()
            raise
        if self.page is None:
            self.close()
            return False
        return True

    def attach(self):
        context = self.controller.context
        for page in context.pages:
            if page in self.existing_pages or page.is_closed() or page.url != "about:blank":
                continue
            session = context.new_cdp_session(page)
            if session.send("Target.getTargetInfo")["targetInfo"]["targetId"] != self.target_id:
                session.detach()
                continue
            self.adapter.register_background_page(self.slot, self, page, session)
            self.page = page
            self.region = page.locator(self.adapter.profile.map_selector)
            return


class DetailPreviewStepper(BackgroundMapPage):
    """Advance one secondary-page step on the same thread that owns the primary parser."""

    def __init__(self, source, neighbor_reader=None, *, location_only=False):
        super().__init__(source.controller, separate_window=True)
        self.source = source
        self.neighbor_reader = neighbor_reader
        self.location_only = location_only
        self.generation_floor = None
        self.neighbor_pending = False
        self.target = None
        self.started_at = None
        self.navigated_at = None
        self.encoder = None
        self.photo = None
        self.discarded = None
        self._reset_capture()

    def _reset_capture(self):
        self.projection = None
        self.confirmed_location = None
        self.location_sampled = False
        self.photo_timed_out = False
        self.pending_anchor = None
        self.obscured_anchor = None
        self.offered_vector = None
        self.first_detail_point = None
        self.missed_anchor = None
        self.passive_steps = 0
        self.last_wait = None
        self.probe = {}
        self.layer_probe = None
        self.failed_tiles = None
        self.decoded_detail = {}
        self.camera_shift = None
        self.actual_zoom = None
        self.attempt = None
        self.viewport_prepared = False

    @property
    def navigation_prepared(self):
        if self.page is None:
            # The scheduler can reserve the next action without opening an empty window.
            return self.target is not None and self.navigated_at is None
        if self.location_only:
            if self.target is None or self.page is None or self.page.is_closed() or self.navigated_at is not None:
                return False
            url = self.page.url
            # A recenter keeps the same verified public card in the same registered tab.
            return (self.viewport_prepared if url == "about:blank" else
                    is_city_traffic_page(urlsplit(url)) and trfev_from_url(url) == self.target.identifier)
        return (self.viewport_prepared and self.page is not None and not self.page.is_closed()
                and self.page.url == "about:blank" and self.navigated_at is None and not self._expired())

    def retarget_prepared(self, event):
        if self.location_only or not self.navigation_prepared:
            return False
        target = _target(event)
        if target is None:
            return False
        self.target = target
        self.started_at = time.monotonic()
        self.last_wait = "navigation_slot"
        return True

    def prepare(self, event, *, retry_z16=False):
        """Validate the exact public link without occupying a map slot or opening a window."""
        if self.target is None:
            self.target = _target(event, recenter=self.location_only, retry_z16=retry_z16)
            self.started_at = time.monotonic()
            if self.source.snapshot is not None:
                self.projection = self.source.snapshot.camera
            self.last_wait = "navigation_slot"
        return self.target is not None and self.target.identifier == event["trfev"]

    def close(self):
        if self.photo is not None:
            # A removed ID can expire during OpenCV work. Never publish its
            # result or enqueue another frame behind a still running one.
            if not self.photo.job.cancel() and not self.photo.job.done():
                self.discarded = self.photo.job
            self.photo = None
        if self.neighbor_reader is not None:
            self.neighbor_reader.reset()
        if self.location_only and self.page is not None and self.adapter.detail_page is self.page:
            self.adapter.detail_road_event_tiles.detail_vectors = frozenset()
        super().close()
        self.target = self.started_at = self.navigated_at = None
        self.generation_floor = None
        self.neighbor_pending = False
        self._reset_capture()

    def shutdown_encoder(self):
        if self.encoder is not None:
            self.encoder.shutdown(wait=False, cancel_futures=True)
            self.encoder = None

    def _fresh_tiles(self, geometry, camera):
        required = _required_tiles(geometry, camera)
        coverage = self.adapter.detail_road_event_tiles.inspect(required)
        self.layer_probe = (coverage.state, coverage.loaded, coverage.required, coverage.version)
        # A terminated tile transfer with no pending replacement cannot
        # justify an image. Give the page time to retry, then let another
        # delivered ID use the window instead of occupying it for 40 s.
        if not self.location_only and coverage.failed and not coverage.pending:
            if self.failed_tiles is None or self.failed_tiles[0] != required:
                self.failed_tiles = required, time.monotonic()
        else:
            self.failed_tiles = None
        if (coverage.state != "complete" or coverage.version is None or coverage.revision is None
                or coverage.finished_at is None):
            self.last_wait = f"tiles_{coverage.state}"
            return None
        loaded_at = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        if not timedelta() <= datetime.now(timezone.utc) - loaded_at <= ROAD_EVENT_MAX_AGE:
            self.last_wait = "tiles_stale"
            return None
        city_generation = self.source.road_event_generation if self.location_only else None
        if ((self.generation_floor is not None and loaded_at < self.generation_floor)
                or (city_generation is not None and loaded_at < city_generation)):
            self.last_wait = "tiles_before_confirmed_view"
            return None
        if time.monotonic() - coverage.finished_at < ROAD_EVENT_RENDER_SETTLE_SECONDS:
            self.last_wait = "tiles_settling"
            return None
        return coverage.revision

    def _wait(self, reason):
        self.last_wait = reason or self.last_wait
        return DetailStep("waiting", reason=self.last_wait)

    def _actual_camera(self):
        expected = self.target.camera
        current = camera_from_url(self.page.url)
        self.actual_zoom = current.zoom if current is not None else None
        if current is None or abs(current.zoom - expected.zoom) > 0.02:
            return None
        shift = distance_m((expected.latitude, expected.longitude), (current.latitude, current.longitude))
        self.camera_shift = round(shift, 2)
        if self.location_only:
            return current if matches_camera(current, expected) else None
        target_radius = max(DETAIL_PROJECTION_MARGIN_M, self.target.location.accuracy_m or 0)
        return current if shift <= target_radius else None

    def _projection_matches(self, geometry):
        expected = self.projection
        if self.location_only and self.source.snapshot is not None:
            expected = self.source.snapshot.camera
        if not expected or not expected.get("overview_projection_verified"):
            return False
        box = {"width": geometry["width"], "height": geometry["height"],
               "x": geometry["left"], "y": geometry["top"]}
        return (matches_dpr(geometry["dpr"], expected["device_pixel_ratio"])
                and matches_css_box(box, expected["capture_box_css"])
                and {"width": geometry["viewportWidth"], "height": geometry["viewportHeight"]} == expected["viewport"])

    def _pin_location(self, geometry, camera, hit):
        # A footprint may guide a second camera or label an existing alert.
        # Only a verified centered icon qualifies a boundary notification.
        px, py = (hit.x, hit.y) if hit is not None else (geometry["anchorX"], geometry["anchorY"])
        offset = math.hypot(px - geometry["width"] / 2, py - geometry["height"] / 2)
        if hit is not None and offset <= CENTER_TOLERANCE_CSS:
            tip_offset = math.hypot(geometry["anchorX"] - geometry["width"] / 2,
                                    geometry["anchorY"] - geometry["height"] / 2)
            location = self.source.centered_location(camera, max(offset, tip_offset), None)
        else:
            x, y = project(camera.longitude, camera.latitude)
            scale = 2 ** (camera.zoom - 15)
            coords = unproject(x + (px - geometry["width"] / 2) / scale,
                               y + (py - geometry["height"] / 2) / scale)
            pin = Camera(coords["latitude"], coords["longitude"], camera.zoom)
            place = self.source.centered_location(pin, 0, None)
            location = replace(place, method="map_detail_projection", accuracy_m=DETAIL_PROJECTION_MARGIN_M)
            if hit is None:
                meters_per_pixel = math.tau * 6_378_137 * math.cos(math.radians(pin.latitude)) / (256 * 2 ** pin.zoom)
                footprint = math.hypot(geometry["cardWidth"] / 2, geometry["cardHeight"]) + ANCHOR_EDGE_CSS
                radius = max(DETAIL_PROJECTION_MARGIN_M, math.ceil(footprint * meters_per_pixel))
                if radius >= (self.target.location.accuracy_m or 0):
                    return None
                # The UI resolves an explicitly approximate landmark around this point.
                location = replace(location, method="public_card_footprint", address=None, accuracy_m=radius)
        previous = self.target.location.coordinates
        refined = location.coordinates
        radius = max(DETAIL_PROJECTION_MARGIN_M, self.target.location.accuracy_m or 0)
        if distance_m((previous.latitude, previous.longitude), (refined.latitude, refined.longitude)) > radius:
            return None
        return replace(location, address=geometry["card"]["address"] or location.address)

    def _detail_vector(self, geometry, camera, deadline):
        """Check the selected card against the typed point on the very same detail layer."""
        tiles = self.adapter.detail_road_event_tiles
        if (camera.zoom not in (16, 17) or self.adapter.detail_page is not self.page
                or not self.layer_probe or not self.layer_probe[3]):
            return None
        matches = []
        for key in _required_tiles(geometry, camera):
            transfer = tiles.ready_vectors.get(key)
            if not transfer or transfer[0] != self.layer_probe[3]:
                continue
            _, response, timing = transfer
            request = response.request
            if (timing.finished_monotonic < self.navigated_at or not tiles.vector_current(key, request)
                    or request.frame.page is not self.page):
                continue
            if time.monotonic() >= deadline:
                return None
            cached = self.decoded_detail.get(key)
            if cached is None or cached[0] is not request:
                try:
                    hits = tuple(item for item in decode_events(response.body()) if item.identifier == self.target.identifier)
                except (PlaywrightError, ValueError):
                    self.adapter.check_halted()
                    hits = ()
                self.adapter.check_halted()
                self.decoded_detail[key] = (request, hits)
            matches.extend((key, request, item) for item in self.decoded_detail[key][1])
        # A multi-lane feature can repeat within one response. Only collapse
        # distinct feature indices at the exact same tile point for this ID.
        if not matches:
            return None
        key, request, item = matches[0]
        if (len({hit.feature_index for _, _, hit in matches}) != len(matches)
                or any(k != key or req is not request or (hit.x, hit.y) != (item.x, item.y)
                       for k, req, hit in matches[1:])):
            return None
        point = tile_point(key, item)
        x, y = project(camera.longitude, camera.latitude)
        scale = 2 ** (camera.zoom - 15)
        anchor = unproject(x + (geometry["anchorX"] - geometry["width"] / 2) / scale,
                           y + (geometry["anchorY"] - geometry["height"] / 2) / scale)
        offset = distance_m((point.latitude, point.longitude), (anchor["latitude"], anchor["longitude"]))
        original = self.target.location
        if (offset > LOCAL_TILE_RADIUS_M or distance_m(
                (point.latitude, point.longitude), (original.coordinates.latitude, original.coordinates.longitude)
        ) > max(DETAIL_PROJECTION_MARGIN_M, original.accuracy_m or 0)):
            return None
        margin = DETAIL_VECTOR_MARGIN_M if offset <= DETAIL_ANCHOR_AGREEMENT_M else DETAIL_PROJECTION_MARGIN_M
        location = Location(geometry["card"]["address"], point, "map_detail_vector", "approximate", margin)
        return key, request, location, offset

    def _corroborate_detail(self, camera, location, offset):
        # Called only after two reads of the selected public card and a
        # recheck of the same fresh, complete layer on its registered page.
        if not isinstance(location, Location) or location.method != "map_detail_vector":
            return location
        proof = dict(trfev=self.target.identifier, zoom=camera.zoom, point=asdict(location.coordinates),
                     anchor_offset_m=offset, version=self.layer_probe[3])
        if camera.zoom == 16:
            self.first_detail_point = proof
        elif camera.zoom == 17 and self.first_detail_point:
            pair = dict(z16=self.first_detail_point, z17=proof)
            if detail_pair_points(self.target.identifier, pair) is not None:
                LOG.info("detail_pair_verified trfev=%s radius_m=%d", self.target.identifier, PAIRED_DETAIL_MARGIN_M)
                return PairedLocation(location.address, location.coordinates, location.method,
                                      location.accuracy, PAIRED_DETAIL_MARGIN_M, detail_pair=pair)
        return location

    def _publish_location(self, location, on_location):
        if location is not None and location != self.confirmed_location and on_location is not None:
            if on_location(location):
                self.confirmed_location = location

    def _start_photo(self, png, geometry, camera, projection, captured_at):
        # Both card reads agreed on the ID and fields. Timestamp this read
        # before the asynchronous encoder can delay collection of its result.
        shown = geometry["card"].get("shown_time")
        card_time = (shown, datetime.now(timezone.utc).isoformat()) if shown else None
        self.adapter.check_access(self.page)
        neighbors = False
        if self.neighbor_reader is not None:
            try:
                neighbors = self.neighbor_reader.prepare(
                    page=self.page, region=self.region, camera=camera, parent_id=self.target.identifier,
                    parent_card=geometry["card"], geometry=geometry,
                )
            except (PlaywrightError, KeyError, TypeError, ValueError) as error:
                self.adapter.check_halted()
                LOG.info("background_marker_neighbor_unavailable error=%s", type(error).__name__)
        submitted_at = time.monotonic()
        try:
            if self.encoder is None:
                self.encoder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="roadsignal-photo")
            job = self.encoder.submit(_prepare_photo, png, geometry, self.source.detail_detector,
                                      self.target.coarse, neighbors)
        except RuntimeError as error:
            LOG.warning("background_marker_encoder_unavailable error=%s", type(error).__name__)
            self.shutdown_encoder()
            return DetailStep("failed", reason="encoder_unavailable")
        self.photo = _Photo(job, geometry, camera, projection, submitted_at, card_time)
        LOG.info("background_marker_photo_submitted trfev=%s neighbors=%s capture_and_verify_s=%.3f",
                 self.target.identifier, neighbors, submitted_at - captured_at)
        return self._wait("photo_processing")

    def _finish_photo(self, stop_event, on_location):
        photo = self.photo
        if not photo.job.done():
            return self._wait("photo_processing")
        self.adapter.check_access(self.page)
        target = self.target
        if (self.page is not self.adapter.detail_page or trfev_from_url(self.page.url) != target.identifier
                or (stop_event is not None and stop_event.is_set())):
            return DetailStep("failed", reason="photo_no_longer_current")
        self.photo = None
        try:
            preview, hit, nearby, elapsed = photo.job.result()
        except Exception as error:
            LOG.warning("background_marker_encoder_failed error=%s", type(error).__name__)
            return DetailStep("failed", reason="photo_processing_failed")
        if preview is None:
            return DetailStep("failed", reason="jpeg_encoding")
        if photo.projection and target.coarse:
            self._publish_location(self._pin_location(photo.geometry, photo.camera, hit), on_location)
        if self.neighbor_reader is not None:
            self.neighbor_pending = self.neighbor_reader.offer(nearby)
        LOG.info("background_marker_preview_ready trfev=%s zoom=%g proof=%s worker_s=%.3f submitted_to_ready_s=%.3f",
                 target.identifier, target.camera.zoom, "public_card_and_marker" if hit is not None else "public_card",
                 elapsed, time.monotonic() - photo.submitted_at)
        return DetailStep("done", preview, self.confirmed_location or target.location, card_time=photo.card_time)

    def _capture(self, deadline, stop_event, on_location):
        if self.discarded is not None:
            if not self.discarded.done():
                return self._wait("encoder_busy")
            self.discarded = None
        target = self.target
        self.passive_steps += 1
        self.last_wait = None
        camera = self._actual_camera()
        if camera is None:
            return self._wait("camera_outside_target")
        geometry = read_card_geometry(self.adapter, self.page, camera, target.identifier, deadline,
                                      poll=False, probe=self.probe)
        if geometry is None:
            return self._wait(self.probe.get("issue") or "card_window")
        if time.monotonic() >= deadline:
            return self._wait("budget_before_capture")
        if not _same_card_details(target, geometry["card"]):
            return self._wait("card_fields_changed")
        revision = self._fresh_tiles(geometry, camera)
        if revision is None:
            if self.failed_tiles and time.monotonic() - self.failed_tiles[1] >= FAILED_TILE_GRACE_SECONDS:
                return DetailStep("failed", reason="local_tile_transfer_failed")
            return self._wait(None)
        projection = self._projection_matches(geometry)
        if self.location_only and not projection:
            return self._wait("projection_geometry")
        # If the vector's uncertainty crosses the city boundary, allow an
        # independent icon check on this same view, without re-offering it.
        if self.location_only and self.offered_vector != (camera, revision):
            proof = self._detail_vector(geometry, camera, deadline)
            if proof is not None:
                key, request, location, offset = proof
                self.adapter.check_access(self.page)
                if (time.monotonic() >= deadline
                        or read_card_geometry(self.adapter, self.page, camera, target.identifier,
                                              deadline, poll=False) != geometry
                        or self._fresh_tiles(geometry, camera) != revision
                        or not self.adapter.detail_road_event_tiles.vector_current(key, request)
                        or (stop_event is not None and stop_event.is_set())):
                    return self._wait("detail_vector_changed")
                LOG.info("detail_vector_verified trfev=%s zoom=%g anchor_offset_m=%.1f version=%s",
                         target.identifier, camera.zoom, offset, self.layer_probe[3])
                self.offered_vector = (camera, revision)
                return DetailStep("done", location=self._corroborate_detail(camera, location, offset))
        # The full photo already contains the marker crop. Capture it only
        # once, falling back to an address-only crop if a large shot stalls.
        location_probe = (self.location_only or (self.photo_timed_out and projection and target.coarse
                                                  and not self.location_sampled and self.source.detail_detector is not None))
        clip = None
        if location_probe:
            radius = 2 * ANCHOR_MATCH_CSS
            left, top = max(0, int(geometry["anchorX"]) - radius), max(0, int(geometry["anchorY"]) - radius)
            clip = {"x": geometry["left"] + left, "y": geometry["top"] + top,
                    "width": min(geometry["width"], int(geometry["anchorX"]) + radius + 1) - left,
                    "height": min(geometry["height"], int(geometry["anchorY"]) + radius + 1) - top}
        address = geometry["card"]["address"]
        if address and not target.location.address and not self.location_only:
            if (read_card_geometry(self.adapter, self.page, camera, target.identifier, deadline, poll=False) == geometry
                    and self._fresh_tiles(geometry, camera) == revision
                    and (stop_event is None or not stop_event.is_set())):
                self.adapter.check_halted()
                self._publish_location(replace(target.location, address=address), on_location)
        anchor = (revision, camera, geometry["anchorX"], geometry["anchorY"])
        marker_only = self.location_only and clip is not None and self.obscured_anchor == anchor
        captured_at = time.monotonic()
        try:
            if marker_only:
                # The last ordinary clip was inconclusive. Use a second passive
                # frame of the same selected card, verified again after capture.
                self.adapter.check_access(self.page)
                png = _capture_marker_clip(self.page, clip, deadline)
            else:
                png = capture_card_png(self.page, self.region, deadline, clip=clip)
        except PlaywrightTimeout:
            self.adapter.check_halted()
            png = None
        if png is None or time.monotonic() >= deadline:
            if not self.location_only:
                self.photo_timed_out = True
                self.location_sampled = location_probe or self.location_sampled
            return self._wait("screenshot_timeout" if png is None else "budget_after_capture")
        if read_card_geometry(self.adapter, self.page, camera, target.identifier, deadline, poll=False) != geometry:
            return self._wait("card_changed_during_capture")
        if self._fresh_tiles(geometry, camera) != revision:
            return self._wait(self.last_wait or "tiles_changed_during_capture")
        if stop_event is not None and stop_event.is_set():
            return DetailStep("failed", reason="stopped")
        if not location_probe:
            return self._start_photo(png, geometry, camera, projection, captured_at)
        # A small crop can unblock first delivery at the city boundary. It never
        # waits for a full-frame photo and never becomes a Telegram attachment.
        detector = self.source.detail_detector
        hit = _matched_hit(detector, decode_image(png), geometry, clip) if detector is not None else None
        if self.location_only:
            self.obscured_anchor = anchor if hit is None and not marker_only else None
            if hit is not None:
                self.missed_anchor = None
            elif marker_only and camera.zoom == 17:
                # Two stable pairs (ordinary and unobscured) at the same
                # anchor failed. Release the window instead of polling for 20 s.
                if self.missed_anchor == anchor:
                    return DetailStep("failed", reason="selected_marker_unverified_z17")
                self.missed_anchor = anchor
            if marker_only and hit is not None:
                LOG.info("sector_refinement_marker_under_card trfev=%s zoom=%g position=%d:%d",
                         target.identifier, camera.zoom, hit.x, hit.y)
        location = None
        if projection and (hit is not None or target.coarse):
            location = self._pin_location(geometry, camera, hit)
        if self.location_only:
            if location is None:
                return self._wait("selected_marker_unverified")
            if location.method == "public_card_footprint":
                # The balloon can hide the selected icon. Require a second stable
                # observation of this ID on the same tiles before aiming at its tip.
                if self.pending_anchor != anchor:
                    self.pending_anchor = anchor
                    return self._wait("confirming_card_anchor")
                if camera.zoom >= 17:
                    return self._wait("selected_marker_unverified")
            self.adapter.check_access(self.page)
            if self._fresh_tiles(geometry, camera) != revision or (stop_event is not None and stop_event.is_set()):
                return self._wait("location_changed_during_capture")
            return DetailStep("done", location=location)
        self.adapter.check_halted()
        self._publish_location(location, on_location)
        self.location_sampled = True
        return self._wait("photo_after_location_check")

    def step_neighbor(self, *, allow_action, budget_ms=MAX_STEP_MS, stop_event=None):
        if not self.neighbor_pending:
            return DetailStep("idle")
        try:
            self.adapter.check_halted()
            if (stop_event is not None and stop_event.is_set()) or self.page.is_closed():
                state = "failed"
            else:
                self.adapter.check_access(self.page)
                state = self.neighbor_reader.step(allow_action=allow_action, budget_ms=min(MAX_STEP_MS, budget_ms),
                                                  stop_event=stop_event)
                self.adapter.check_halted()
        except SourceHalted:
            self.close()
            raise
        except (PlaywrightError, KeyError, TypeError, ValueError, cv.error) as error:
            self.close()
            self.adapter.check_halted()
            LOG.info("background_marker_neighbor_unavailable error=%s", type(error).__name__)
            return DetailStep("failed")
        if state != "waiting":
            self.close()
        return DetailStep(state)

    def step(self, event, *, allow_action, begin_attempt, allow_setup=None, allow_capture=None, on_location=None,
             budget_ms=MAX_STEP_MS, stop_event=None, retry_z16=False):
        """Return waiting without consuming an action, or finish and release the detail page."""
        if self.neighbor_pending:
            self.close()
        if budget_ms <= 0:
            return DetailStep("waiting")
        deadline = time.monotonic() + min(MAX_STEP_MS, budget_ms) / 1_000
        if allow_capture is None:
            allow_capture = allow_action
        if allow_setup is None:
            allow_setup = allow_action
        try:
            self.adapter.check_halted()
            if self.location_only:
                observed = datetime.fromisoformat(event["road_event_generation"])
                if observed.utcoffset() is None:
                    raise ValueError("Нет часового пояса поколения слоя секторной отметки.")
                self.generation_floor = max(observed, self.generation_floor or observed,
                                            self.source.road_event_generation or observed)
            stopped = stop_event is not None and stop_event.is_set()
            if stopped or (event.get("event_status") or event.get("status")) == "REMOVED":
                result = DetailStep("failed", reason="stopped_or_removed")
            elif self.target is None:
                if not allow_setup:
                    return self._wait("action_deferred")
                result = (self._wait("navigation_slot") if self.prepare(event, retry_z16=retry_z16)
                          else DetailStep("failed", reason="target_or_page"))
            elif event["trfev"] != self.target.identifier:
                result = DetailStep("failed", reason="target_changed")
            elif self._expired():
                result = DetailStep("failed", reason=f"timeout:{self.last_wait or 'unknown'}")
            elif self.page is not None and self.page.is_closed():
                result = DetailStep("failed", reason="page_closed")
            elif self.navigated_at is None:
                result = self._wait("navigation_slot")
                if self.page is None:
                    if not allow_action or not self.adapter.action_ready(time.monotonic(), self.slot):
                        return result
                    if not self.open():
                        return self._wait("page_slot")
                if allow_setup and self.page.url == "about:blank":
                    snapshot = self.source.snapshot
                    if snapshot is not None and snapshot.camera and snapshot.camera.get("overview_projection_verified"):
                        self.projection = snapshot.camera
                    viewport = self.projection.get("viewport") if self.projection else None
                    if viewport and self.page.viewport_size != viewport:
                        self.page.set_viewport_size(viewport)
                    self.viewport_prepared = bool(viewport) or not self.location_only
                if self.location_only and not self.navigation_prepared:
                    self.close()
                    return self._wait("location_window_setup")
                if allow_action and self.adapter.action_ready(time.monotonic(), self.slot):
                    if not self.location_only:
                        self.generation_floor = self.source.road_event_generation
                        observed = event.get("road_event_generation")
                        if isinstance(observed, str):
                            with suppress(ValueError):
                                observed = datetime.fromisoformat(observed)
                                if observed.utcoffset() is not None:
                                    self.generation_floor = (max(observed, self.generation_floor)
                                                             if self.generation_floor else observed)
                    token = begin_attempt()
                    if not token:
                        result = DetailStep("failed", reason="attempt_ineligible")
                    else:
                        self.attempt = token if type(token) is int else None
                        if self.location_only:
                            self.decoded_detail.clear()
                            camera = self.target.camera
                            radius = min(1000, (self.target.location.accuracy_m or 0) + LOCAL_TILE_RADIUS_M)
                            self.adapter.detail_road_event_tiles.detail_vectors = _nearby_tiles(
                                camera.latitude, camera.longitude, round(camera.zoom), max(radius, 2 * LOCAL_TILE_RADIUS_M))
                        self.navigated_at = time.monotonic()
                        self.last_wait = "navigation_commit"
                        LOG.info("background_marker_navigation trfev=%s attempt=%s zoom=%g separate_window=%s",
                                 self.target.identifier, self.attempt, self.target.camera.zoom, self.separate_window)
                        response = self.adapter.perform_action(self.page, self.page.goto, self.target.url,
                                                               wait_until="commit", timeout=_remaining_ms(deadline))
                        self.adapter.check_halted()
                        if response is not None and response.status >= 400:
                            result = DetailStep("failed", reason=f"http_{response.status}")
            elif self.page.url == "about:blank":
                result = self._wait("navigation_commit")
            elif self.photo is not None:
                result = self._finish_photo(stop_event, on_location)
            elif allow_capture:
                result = self._capture(deadline, stop_event, on_location)
            else:
                result = self._wait("capture_deferred")
        except SourceHalted:
            self.close()
            raise
        except PlaywrightTimeout:
            if self.adapter.blocked:
                self.close()
            self.adapter.check_halted()
            if self.navigated_at is None:
                self.close()
                result = DetailStep("failed", reason="page_setup_timeout")
            else:
                result = self._wait("navigation_commit")
        except (PlaywrightError, KeyError, TypeError, ValueError, cv.error) as error:
            if self.adapter.blocked:
                self.close()
            self.adapter.check_halted()
            result = DetailStep("failed", reason=f"error:{type(error).__name__}")
        if result.state != "waiting" and self.started_at is not None:
            LOG.info("background_marker_attempt_end trfev=%s attempt=%s status=%s reason=%s elapsed_s=%.2f "
                     "passive_steps=%d visibility=%s window=%sx%s dpr=%s layer=%s zoom=%s camera_shift_m=%s expected_version=%s",
                     event["trfev"], self.attempt, result.state, result.reason or self.last_wait,
                     time.monotonic() - (self.navigated_at or self.started_at), self.passive_steps,
                     self.probe.get("visibility"), self.probe.get("viewportWidth"), self.probe.get("viewportHeight"),
                     self.probe.get("dpr"), self.layer_probe, self.actual_zoom, self.camera_shift, self.generation_floor)
        if result.state != "waiting" and (result.state != "done" or not (self.neighbor_pending or self.location_only)):
            self.close()
        return result

    def recenter_location(self, event):
        target = _target(event, recenter=True)
        if not (self.location_only and self.target and target and target.identifier == self.target.identifier
                and self.page is not None and not self.page.is_closed()):
            return False
        self.target, self.started_at, self.navigated_at = target, time.monotonic(), None
        self.pending_anchor = None
        self.obscured_anchor = None
        self.offered_vector = None
        self.missed_anchor = None
        return True

    def _expired(self):
        now = time.monotonic()
        if self.page is None and self.navigated_at is None:
            return False
        if self.navigated_at is not None:
            return now - self.navigated_at >= (MAX_JOB_SECONDS if self.location_only else PHOTO_JOB_SECONDS)
        if self.location_only:
            # The owning boundary job supplies the observation TTL while waiting for the shared action slot.
            if self.page is not None and not self.page.is_closed() and self.page.url == "about:blank":
                return False
            return not self.navigation_prepared and now - self.started_at >= MAX_SETUP_SECONDS
        if not self.viewport_prepared:
            return now - self.started_at >= MAX_SETUP_SECONDS
        return False
