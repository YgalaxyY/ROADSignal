"""Cooperative, low-priority capture of a confirmed incident's public map card."""

import logging
import math
import re
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

import cv2 as cv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import SourceHalted
from experiments.traffic_canvas.coverage import Bounds, project, unproject
from experiments.traffic_canvas.probe import ACCIDENT_TITLES, BALLOON, FIELD, Coordinates, Location, decode_image, trfev_from_url

from .geo import verified_overview_location
from .live_profile import REGIONAL_MAP_HOST, Camera, is_krasnodar_traffic_page
from .road_event_tiles import tiles_covering
from .yandex import ROAD_EVENT_MAX_AGE, ROAD_EVENT_RENDER_SETTLE_SECONDS, camera_from_url, encode_map_preview, matches_camera


LOG = logging.getLogger(__name__)
MAX_STEP_MS = 850
MAX_SETUP_SECONDS = 25
MAX_JOB_SECONDS = 20
ANCHOR_EDGE_CSS = 28
ANCHOR_MATCH_CSS = 22
LOCAL_TILE_RADIUS_M = 65
KRASNODAR_TIME = timezone(timedelta(hours=3))
RELATIVE_CARD_DAY = re.compile(r"\b(?:сегодня|вчера|today|yesterday|bugün|dün)\b", re.I)
RELATIVE_CARD_AGE = re.compile(r"\b(?:назад|ago|önce)\b", re.I)


@dataclass(frozen=True)
class DetailStep:
    state: str
    preview: bytes | None = None
    location: Location | None = None


@dataclass(frozen=True)
class _Target:
    identifier: str
    url: str
    camera: Camera
    location: Location
    coarse: bool
    card: dict
    card_read_at: str | None


def _target(event):
    identifier = event["trfev"]
    source_url = event.get("event_url")
    if not identifier or not isinstance(source_url, str):
        return None
    parts = urlsplit(source_url)
    if not is_krasnodar_traffic_page(parts) or trfev_from_url(source_url) != identifier:
        return None
    card = event.get("card") or {}
    stored = event.get("location") or {}
    if point := stored.get("coordinates"):
        location = Location(**{**stored, "coordinates": Coordinates(**point)})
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
    zoom = 16 if coarse else 17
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
    latitude, longitude = anchor["latitude"], anchor["longitude"]
    lat_margin = LOCAL_TILE_RADIUS_M / 110_000
    lon_margin = lat_margin / math.cos(math.radians(latitude))
    return tiles_covering(Bounds(longitude - lon_margin, latitude - lat_margin,
                                  longitude + lon_margin, latitude + lat_margin), int(camera.zoom))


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
    const ids = new URL(location.href).searchParams.getAll('trfev');
    if (ids.length !== 1 || ids[0] !== expected) return null;
    const visible = el => {
        const r = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return r.width && r.height && style.visibility === 'visible' && style.display !== 'none';
    };
    const visibleMatches = selector => [...document.querySelectorAll(selector)].filter(visible);
    const maps = visibleMatches(mapSelector);
    const cards = visibleMatches(cardSelector);
    if (maps.length !== 1 || cards.length !== 1 || visibleMatches(readySelector).length !== 1) return null;
    const checked = visibleMatches('[role="checkbox"][aria-checked="true"]').filter(el =>
        /^(Дорожные события|Road events|Traffic alerts|Yol uyarıları)$/i.test(el.textContent.trim()));
    if (checked.length !== 1 && (!layerSelector || visibleMatches(layerSelector).length !== 1)) return null;
    if (visibleMatches(flatSelector).length !== 1 && (!regional ||
        document.querySelectorAll('.map-tilt-rotate-control__tilt').length)) return null;
    const card = cards[0];
    const text = suffix => card.querySelector(field + suffix)?.innerText.trim().replace(/\s+/g, ' ') || null;
    const title = text('title');
    const description = text('description'), shownTime = text('time'), address = text('address');
    if (!titles.includes(title?.toLowerCase()) || !(description || shownTime || address)) return null;
    const map = maps[0];
    const b = map.getBoundingClientRect();
    const c = card.getBoundingClientRect();
    const anchorX = (c.left + c.right) / 2;
    const anchorY = c.bottom;
    if (b.left < -0.5 || b.top < -0.5 || b.right > innerWidth + 0.5 || b.bottom > innerHeight + 0.5 ||
        c.left < b.left || c.right > b.right || c.top < b.top || c.bottom > b.bottom - edge ||
        anchorX <= b.left + edge || anchorX >= b.right - edge ||
        !map.contains(document.elementFromPoint(anchorX, anchorY + 4))) return null;
    return {width: b.width, height: b.height, left: b.left, top: b.top,
            anchorX: anchorX - b.left, anchorY: anchorY - b.top,
            cardLeft: c.left - b.left, cardTop: c.top - b.top, cardWidth: c.width, cardHeight: c.height,
            card: {title, description, shown_time: shownTime, address},
            href: location.href, viewportWidth: innerWidth, viewportHeight: innerHeight, dpr: devicePixelRatio};
}"""


def read_card_geometry(adapter, page, camera, identifier, deadline, *, poll=True):
    adapter.check_access(page)
    location = urlsplit(page.url)
    if (not is_krasnodar_traffic_page(location) or trfev_from_url(page.url) != identifier
            or not matches_camera(camera_from_url(page.url), camera)):
        return None
    profile = adapter.profile
    selector = profile.layer_enabled_selector
    timeout = _remaining_ms(deadline)
    try:
        result = page.wait_for_function(_CARD_VIEW, arg={
            "mapSelector": profile.map_selector, "cardSelector": BALLOON.removesuffix(":visible"),
            "field": FIELD, "readySelector": profile.ready_selector,
            "layerSelector": selector if selector and ":" not in selector else None,
            "flatSelector": profile.flat_selector, "titles": sorted(ACCIDENT_TITLES),
            "regional": (location.hostname == REGIONAL_MAP_HOST and not profile.calibrations
                         and profile.verified_window is None), "edge": ANCHOR_EDGE_CSS, "expected": identifier,
        }, polling=50, timeout=timeout if poll else min(timeout, 50))
    except PlaywrightTimeout:
        adapter.check_halted()
        return None
    try:
        geometry = result.json_value()
    finally:
        with suppress(PlaywrightError):
            result.dispose()
    if (not is_krasnodar_traffic_page(urlsplit(geometry["href"]))
            or not matches_camera(camera_from_url(geometry["href"]), camera)):
        return None
    return geometry


def capture_card_png(page, region, deadline):
    card = page.locator(BALLOON)
    source = card.get_by_text(re.compile(r"^(Источник|Source|Kaynak)\s*:", re.I))
    return region.screenshot(scale="css", timeout=_remaining_ms(deadline),
                             mask=[source, card.locator(f"{FIELD}source, {FIELD}source-link, a")],
                             mask_color="#ffffff")


class DetailPreviewStepper:
    """Advance one secondary-page step on the same thread that owns the primary parser."""

    def __init__(self, source, neighbor_reader=None):
        self.source = source
        self.neighbor_reader = neighbor_reader
        self.neighbor_pending = False
        self.controller = source.controller
        self.adapter = self.controller.adapter
        self.page = None
        self.region = None
        self.session = None
        self.target_id = None
        self.target = None
        self.started_at = None
        self.navigated_at = None
        self.existing_pages = ()

    def close(self):
        if self.neighbor_reader is not None:
            self.neighbor_reader.reset()
        if self.page is not None:
            with suppress(PlaywrightError):
                self.page.close()
        elif self.session is not None and self.target_id is not None:
            with suppress(PlaywrightError):
                self.session.send("Target.closeTarget", {"targetId": self.target_id})
        if self.session is not None:
            with suppress(PlaywrightError):
                self.session.detach()
        if self.page is not None and self.adapter.detail_page == self.page:
            self.adapter.detail_page = None
            self.adapter.detail_road_event_tiles.reset()
        self.page = self.region = self.session = self.target_id = self.target = self.started_at = None
        self.navigated_at = None
        self.neighbor_pending = False
        self.existing_pages = ()

    def _create_background_target(self):
        context = self.controller.context
        primary = self.controller.page
        if primary is None or primary.is_closed() or context.browser is None:
            return False
        metadata = context.new_cdp_session(primary)
        try:
            context_id = metadata.send("Target.getTargetInfo")["targetInfo"].get("browserContextId")
        finally:
            metadata.detach()
        if not context_id:
            return False
        self.existing_pages = tuple(context.pages)
        self.session = context.browser.new_browser_cdp_session()
        self.target_id = self.session.send("Target.createTarget", {"url": "about:blank", "background": True,
                                          "browserContextId": context_id})["targetId"]
        return True

    def _register_created_page(self):
        context = self.controller.context
        for page in context.pages:
            if page in self.existing_pages or page.is_closed() or page.url != "about:blank":
                continue
            session = context.new_cdp_session(page)
            if session.send("Target.getTargetInfo")["targetInfo"]["targetId"] != self.target_id:
                session.detach()
                continue
            self.adapter.register_detail_page(page, session)
            self.page = page
            self.region = page.locator(self.adapter.profile.map_selector)
            return

    def _fresh_tiles(self, geometry):
        required = _required_tiles(geometry, self.target.camera)
        coverage = self.adapter.detail_road_event_tiles.inspect(required)
        if (coverage.state != "complete" or coverage.version is None or coverage.revision is None
                or coverage.finished_at is None):
            return None
        loaded_at = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        if ((self.source.road_event_generation is not None and loaded_at < self.source.road_event_generation)
                or not timedelta() <= datetime.now(timezone.utc) - loaded_at <= ROAD_EVENT_MAX_AGE
                or time.monotonic() - coverage.finished_at < ROAD_EVENT_RENDER_SETTLE_SECONDS):
            return None
        return coverage.revision

    def _capture(self, deadline, stop_event):
        target = self.target
        geometry = read_card_geometry(self.adapter, self.page, target.camera, target.identifier, deadline, poll=False)
        if geometry is None or time.monotonic() >= deadline or not _same_card_details(target, geometry["card"]):
            return DetailStep("waiting")
        revision = self._fresh_tiles(geometry)
        if revision is None:
            return DetailStep("waiting")
        png = capture_card_png(self.page, self.region, deadline)
        if time.monotonic() >= deadline or read_card_geometry(
            self.adapter, self.page, target.camera, target.identifier, deadline, poll=False,
        ) != geometry or self._fresh_tiles(geometry) != revision:
            return DetailStep("waiting")
        if stop_event is not None and stop_event.is_set():
            return DetailStep("failed")
        hit = None
        if target.coarse and self.source.detail_detector is not None:
            image = decode_image(png)
            anchor_x, anchor_y = geometry["anchorX"], geometry["anchorY"]
            buffer = ANCHOR_MATCH_CSS * 2
            left, top = max(0, int(anchor_x) - buffer), max(0, int(anchor_y) - buffer)
            region = image[top:int(anchor_y) + buffer + 1, left:int(anchor_x) + buffer + 1]
            hits = self.source.detail_detector(region)
            near = [hit for hit in hits if math.hypot(hit.x + left - anchor_x, hit.y + top - anchor_y)
                    <= ANCHOR_MATCH_CSS]
            if len(near) == 1:
                hit = replace(near[0], x=near[0].x + left, y=near[0].y + top)
        preview = encode_map_preview(png, hit)
        if preview is None:
            return DetailStep("failed")
        if self.neighbor_reader is not None and time.monotonic() < deadline:
            try:
                self.neighbor_pending = self.neighbor_reader.offer(
                    page=self.page, region=self.region, camera=target.camera, parent_id=target.identifier,
                    parent_card=geometry["card"], geometry=geometry, png=png,
                )
            except (PlaywrightError, KeyError, TypeError, ValueError, cv.error) as error:
                self.adapter.check_halted()
                LOG.info("background_marker_neighbor_unavailable error=%s", type(error).__name__)
        self.adapter.check_access(self.page)
        if stop_event is not None and stop_event.is_set():
            return DetailStep("failed")
        LOG.info("background_marker_preview_ready trfev=%s zoom=%g proof=%s", target.identifier,
                 target.camera.zoom, "public_card_and_marker" if hit is not None else "public_card")
        return DetailStep("done", preview, target.location)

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

    def step(self, event, *, allow_action, begin_attempt, budget_ms=MAX_STEP_MS, stop_event=None):
        """Return waiting without consuming an action, or finish and release the detail page."""
        if self.neighbor_pending:
            self.close()
        if budget_ms <= 0:
            return DetailStep("waiting")
        deadline = time.monotonic() + min(MAX_STEP_MS, budget_ms) / 1_000
        try:
            self.adapter.check_halted()
            stopped = stop_event is not None and stop_event.is_set()
            if stopped or (event.get("event_status") or event.get("status")) == "REMOVED":
                result = DetailStep("failed")
            elif self.target is None:
                if not allow_action:
                    return DetailStep("waiting")
                self.target = _target(event)
                self.started_at = time.monotonic()
                result = (DetailStep("waiting") if self.target is not None and self._create_background_target()
                          else DetailStep("failed"))
            elif event["trfev"] != self.target.identifier or self._expired():
                result = DetailStep("failed")
            elif self.page is None:
                self._register_created_page()
                result = DetailStep("waiting")
            elif self.page.is_closed():
                result = DetailStep("failed")
            elif self.navigated_at is None:
                result = DetailStep("waiting")
                if allow_action and self.adapter.action_ready(time.monotonic()):
                    if not begin_attempt():
                        result = DetailStep("failed")
                    else:
                        self.navigated_at = time.monotonic()
                        response = self.adapter.perform_action(self.page, self.page.goto, self.target.url,
                                                               wait_until="commit", timeout=_remaining_ms(deadline))
                        self.adapter.check_halted()
                        if response is not None and response.status >= 400:
                            result = DetailStep("failed")
            elif allow_action and self.page.url != "about:blank":
                result = self._capture(deadline, stop_event)
            else:
                result = DetailStep("waiting")
        except SourceHalted:
            self.close()
            raise
        except PlaywrightTimeout:
            if self.adapter.blocked:
                self.close()
            self.adapter.check_halted()
            result = DetailStep("waiting")
        except (PlaywrightError, KeyError, TypeError, ValueError, cv.error) as error:
            if self.adapter.blocked:
                self.close()
            self.adapter.check_halted()
            LOG.info("background_marker_preview_unavailable error=%s", type(error).__name__)
            result = DetailStep("failed")
        if result.state != "waiting" and (result.state != "done" or not self.neighbor_pending):
            self.close()
        return result

    def _expired(self):
        now = time.monotonic()
        if self.navigated_at is None:
            return now - self.started_at >= MAX_SETUP_SECONDS
        return now - self.navigated_at >= MAX_JOB_SECONDS
