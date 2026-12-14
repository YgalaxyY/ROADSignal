"""Yandex Maps UI adapter with separate page checks and event access."""

import logging
import math
import re
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import cycle
from urllib.parse import parse_qs, urlencode, urlsplit

import cv2 as cv
import numpy as np
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import (
    MAX_MAP_PREVIEW_BYTES, Frame, LocationLookupHalted, MarkerDetails, SourceHalted,
)
from experiments.traffic_canvas.coverage import Bounds, coverage_plan, project, unproject
from experiments.traffic_canvas.probe import (
    ACCIDENT_TITLES, BALLOON, FIELD, Coordinates, Location, decode_image, parse_card_fields, trfev_from_url,
)

from .browser import Measurements, NavigationHTTPError, ViewSnapshot, click_point, network_error_code
from .geo import OVERVIEW_CITY_MARGIN_M, distance_m, restore_location, verified_overview_location
from .live_profile import (
    CITY_MAP_PATH, PUBLIC_MAP_HOSTS, REGIONAL_MAP_HOST, REGIONAL_TRAFFIC_ROUTE, ROUTES, Camera, LivePermit,
    is_city_traffic_page,
)
from .osm_roads import OsmRoads
from .road_event_tiles import RoadEventTiles, fractional_row, tiles_covering


CARD_ERROR = {"status": "card_error", "trfev": None, "card": None}
CARD_DEFERRED = {"status": "card_deferred", "trfev": None, "card": None}
ACCESS_STATUSES = {401, 403, 407, 429, 451}
CHALLENGE_PATHS = {"captcha", "showcaptcha", "checkcaptcha"}
SOURCE_DOMAINS = PUBLIC_MAP_HOSTS | {REGIONAL_MAP_HOST, "yandex.net", "yastatic.net"}
LOG = logging.getLogger(__name__)
CENTER_TOLERANCE_CSS = 4
CENTER_SEARCH_RADIUS_CSS = 72
CENTER_ATTEMPTS = 3
MIN_CENTERED_PREVIEW_ZOOM = 16
GRID_EDGE_X_CSS = 32
GRID_EDGE_Y_CSS = 64
GRID_PAN_MARGIN_CSS = 80
GRID_PAN_TOLERANCE_CSS = 4
GRID_PROBE_X_CSS = 96
GRID_PROBE_Y_CSS = 64
SECTOR_ZOOMS = {"north": 15, "south": 14, "center": 15, "west": 13, "east": 13}
OVERVIEW_MARKER_RECHECK_SECONDS = 120
OVERVIEW_RESERVATION_POSITION_EPSILON_CSS = 1e-4
OVERVIEW_MARKER_SEPARATION_CSS = 24
OVERVIEW_ATTEMPT_MEMORY_SIZE = 64
OVERVIEW_FOCUS_TOLERANCE_CSS = 6
DIRECT_CARD_SWITCH_TIMEOUT_MS = 3500
OPEN_CARD_CAPTURE_TIMEOUT_MS = 1500
DETAIL_PROJECTION_MARGIN_M = 100
ROAD_EVENT_RENDER_SETTLE_SECONDS = 1
ROAD_EVENT_LOAD_WAIT_SECONDS = 8
ROAD_EVENT_MAX_AGE = timedelta(minutes=10)
ROAD_EVENT_STAGNATION_MIN_AGE = timedelta(seconds=45)
ROAD_EVENT_REFRESH_SECONDS = 30
ROAD_EVENT_INCOMPLETE_GRACE_SECONDS = 15
ROAD_EVENT_RECHECK_SECONDS = 75
ROAD_EVENT_STALE_RETRY_MAX_SECONDS = 600
ROAD_EVENT_CONTROL_RADIUS_CSS = 128
ROAD_EVENT_LINK_SETTLE_SECONDS = 4
ESSENTIAL_COOKIES_LABEL = re.compile(
    r"^(?:Allow (?:only )?essential cookies|Разрешить (?:только )?необходимые файлы cookie"
    r"|Yalnızca gerekli çerezlere izin ver)$", re.I,
)


@dataclass(frozen=True)
class ConfirmedOverviewMarker:
    fingerprint: tuple[int, int, bytes, bool]
    identifier: str
    checked_at: float
    batch: tuple | None = None
    generation: datetime | None = None


def is_main_document(request):
    if not request.is_navigation_request():
        return False
    try:
        return request.frame.parent_frame is None
    except PlaywrightError:
        return None


def request_page(request):
    # Playwright may not have a frame yet, e.g. for an early navigation.
    try:
        return request.frame.page
    except PlaywrightError:
        return None


def network_location(url):
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    known_path = path in ROUTES or path == REGIONAL_TRAFFIC_ROUTE
    return {"host": parts.hostname, "map_path": path if known_path else None}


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


def camera_delta_css(first, second):
    x1, y1 = project(first.longitude, first.latitude)
    x2, y2 = project(second.longitude, second.latitude)
    scale = 2 ** (first.zoom - 15)
    return (x2 - x1) * scale, (y2 - y1) * scale


def encode_map_preview(png, hit=None):
    image = cv.imdecode(np.frombuffer(png, dtype=np.uint8), cv.IMREAD_COLOR)
    if image is None:
        return None
    height, width = image.shape[:2]
    if width + height > 10_000 or max(width, height) > 20 * min(width, height):
        return None
    if hit is not None:
        radius = max(hit.width or 18, hit.height or 18) // 2 + 6
        cv.circle(image, (hit.x, hit.y), radius, (0, 0, 0), 4, cv.LINE_AA)
        cv.circle(image, (hit.x, hit.y), radius, (35, 220, 255), 2, cv.LINE_AA)
    success, jpeg = cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 85])
    return jpeg.tobytes() if success and jpeg.nbytes <= MAX_MAP_PREVIEW_BYTES else None


class FreshCardReader:
    def __init__(self, close_selector, check_access, perform_action):
        self.close_selector = close_selector
        self.check_access = check_access
        self.perform_action = perform_action

    def clear(self, page, timeout_ms):
        self.check_access(page)
        balloon = page.locator(BALLOON)
        if balloon.count():
            close = page.locator(self.close_selector).filter(visible=True)
            self.perform_action(page, close.click, timeout=timeout_ms)
        balloon.wait_for(state="hidden", timeout=timeout_ms)
        page.wait_for_function("() => !new URL(location.href).searchParams.has('trfev')", timeout=timeout_ms)
        self.check_access(page)

    def wait_card(self, page, previous, timeout_ms, *, previous_root=None, previous_card=None):
        # The card can disappear between browser calls. Read its fields and URL in one DOM task.
        observation = page.wait_for_function(r"""({selector, prefix, titles, previous, previousRoot, previousCard}) => {
            const visible = [...document.querySelectorAll(selector)].filter(element => {
                const rect = element.getBoundingClientRect();
                return rect.width && rect.height && getComputedStyle(element).visibility === 'visible';
            });
            if (visible.length !== 1 || visible[0] === previousRoot) return null;
            const field = suffix => visible[0].querySelector(prefix + suffix)?.innerText ?? null;
            const title = field('title')?.trim().replace(/\s+/g, ' ');
            if (!title) return null;
            const url = new URL(location.href);
            if (titles.includes(title.toLowerCase())) {
                const ids = url.searchParams.getAll('trfev');
                if (ids.length !== 1 || !ids[0].trim() || ids[0].trim() === previous) return null;
            }
            const fields = {title, description: field('description'),
                shown_time: field('time'), address: field('address')};
            const normalized = value => value?.trim().replace(/\s+/g, ' ') || null;
            if (previousCard && (!titles.includes(title.toLowerCase()) ||
                (!normalized(fields.shown_time) && !normalized(fields.description) && !normalized(fields.address)) ||
                Object.entries(fields).every(([key, value]) => normalized(value) === previousCard[key]))) return null;
            return {url: url.href, fields};
        }""", arg={"selector": BALLOON.removesuffix(":visible"), "prefix": FIELD,
                   "titles": sorted(ACCIDENT_TITLES), "previous": previous,
                   "previousRoot": previous_root, "previousCard": previous_card}, timeout=timeout_ms)
        try:
            captured = observation.json_value()
        finally:
            with suppress(PlaywrightError):
                observation.dispose()
        card = parse_card_fields(captured["fields"])
        url = captured["url"]
        identifier = trfev_from_url(url)
        if card is None:
            return {"status": "not_accident", "trfev": None, "card": None}
        if identifier and identifier != previous and is_city_traffic_page(urlsplit(url)):
            return {"status": "ok", "trfev": identifier, "card": asdict(card), "event_url": url}
        return CARD_ERROR

    def read(self, page, click, timeout_ms, *, before_close=None, keep_open=None, previous_reply=None,
             defer_failed_close=False):
        previous = trfev_from_url(page.url)
        previous_root = None
        leave_open = False
        if previous_reply is None:
            self.clear(page, timeout_ms)
        else:
            self.check_access(page)
            balloon = page.locator(BALLOON)
            if previous != previous_reply["trfev"] or balloon.count() != 1:
                if defer_failed_close:
                    return {**CARD_DEFERRED, "cleanup_pending": True}
                self.clear(page, timeout_ms)
                return CARD_DEFERRED
            previous_root = balloon.element_handle(timeout=timeout_ms)
        reply = CARD_ERROR if previous_reply is None else CARD_DEFERRED
        try:
            if click() or previous_reply is None:
                self.check_access(page)
                if previous_reply is None:
                    reply = self.wait_card(page, previous, timeout_ms)
                elif previous_root is not None:
                    reply = self.wait_card(page, previous, min(timeout_ms, DIRECT_CARD_SWITCH_TIMEOUT_MS),
                                           previous_root=previous_root, previous_card=previous_reply["card"])
        except SourceHalted:
            raise
        except (PlaywrightTimeout, ValueError):
            pass
        else:
            if before_close is not None and reply["status"] == "ok":
                before_close(reply)
            if keep_open is not None and reply["status"] == "ok" and keep_open():
                leave_open = True
                reply["kept_open"] = True
        finally:
            try:
                if not leave_open and defer_failed_close and reply["status"] != "ok":
                    reply = {**reply, "cleanup_pending": True}
                elif not leave_open:
                    self.clear(page, timeout_ms)
            except (SourceHalted, PlaywrightError) as error:
                if reply["status"] != "ok":
                    raise
                reply["view_invalidated"] = True
                if isinstance(error, SourceHalted):
                    reply["halt_after_record"] = error
            finally:
                if previous_root is not None:
                    with suppress(PlaywrightError):
                        previous_root.dispose()
        return reply


class YandexMapAdapter:
    data_freshness = "unverified"
    background_slots = ("detail", "sector", "center", "west", "east", "south", "removal")

    def __init__(self, profile):
        self.profile = profile
        self.permit = None
        self.blocked = False
        self.halt_reason = None
        self.access_restriction = None
        self.restriction_context = {}
        self.http_restriction = None
        self.document_responses = deque(maxlen=24)
        self.resource_http_errors = deque(maxlen=12)
        self.failed_requests = deque(maxlen=12)
        self.blocked_request = None
        self.page = None
        for slot in self.background_slots:
            setattr(self, f"{slot}_page", None)
            setattr(self, f"{slot}_road_event_tiles", RoadEventTiles())
        self._background_owners = {}
        self.last_action = None
        self.independent_views = False
        self._window_actions = {}
        self.target = profile.camera
        self.card_reader = FreshCardReader(profile.close_selector, self.check_access, self.perform_action)
        self.marker_lookup_host = None
        self.grid_projection_verified = False
        self.road_event_tiles = RoadEventTiles()
        self.drain_vectors = None
        self.road_event_view_changed_at = 0.0
        self.road_event_view_waited_at = None

    def validate_permit(self, permit):
        if not isinstance(permit, LivePermit) or permit.url != self.profile.url:
            raise SourceHalted("Профиль не соответствует адаптеру Яндекс Карт.")
        if permit.view_only:
            self.profile.view_permit()
        self.permit = permit

    def marker_place_point(self, url):
        if self.marker_lookup_host is None:
            return None
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc != self.marker_lookup_host
                or parts.path.rstrip("/") != CITY_MAP_PATH):
            return None
        query = parse_qs(parts.query, keep_blank_values=True)
        if query.get("mode") != ["whatshere"] or "trfev" in query:
            return None
        try:
            value, = query.get("whatshere[point]", ())
            longitude, latitude = map(float, value.split(","))
        except ValueError:
            return None
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return Coordinates(latitude, longitude)
        return None

    def allowed_page(self, url):
        parts = urlsplit(url)
        if is_city_traffic_page(parts) or self.marker_place_point(url) is not None:
            return True
        # The service first redirects to the regional host, then localizes the same map's path.
        return (self.permit is not None and parts.scheme == "https"
                and parts.netloc == REGIONAL_MAP_HOST
                and parts.path.rstrip("/") == urlsplit(self.profile.url).path.rstrip("/"))

    def _view_name(self, page):
        if page is not None:
            if page is self.page:
                return "city"
            for slot in self.background_slots:
                if page is getattr(self, f"{slot}_page"):
                    return "north" if slot == "sector" else slot
        return "unknown"

    @property
    def route_aborted(self):
        return (self.blocked and (self.blocked_request or {}).get("reason") == "outside_map_scope"
                and self.access_restriction is None and self.http_restriction is None)

    def _record_restriction(self, page, trigger):
        # LiveMapAdapter persists the incident during halt(). Record the
        # originating page first, even when another view initiated the last action.
        if (self.blocked and not self.route_aborted) or self.restriction_context:
            return
        view = self._view_name(page)
        self.restriction_context = {"view": view, "trigger": trigger}
        LOG.warning("map_restriction view=%s trigger=%s", view, trigger)

    def halt(self, reason, *, access_restriction=None):
        # A late access response from a different view overrides an aborted
        # navigation, even while the old browser context is shutting down.
        if not self.blocked or (access_restriction and self.route_aborted):
            self.blocked = True
            self.halt_reason = reason
            self.access_restriction = access_restriction

    def check_halted(self):
        if self.blocked:
            raise SourceHalted(self.halt_reason or "Автоматический доступ остановлен после ограничения.")

    def network_report(self):
        return {"document_responses": list(self.document_responses),
                "resource_http_errors": list(self.resource_http_errors), "failed_requests": list(self.failed_requests),
                "blocked_request": self.blocked_request}

    def observe_response(self, response):
        status = response.status
        if status < 400:
            return
        request = response.request
        main_document = is_main_document(request)
        location = network_location(response.url)
        if not main_document:
            self.resource_http_errors.append({**location, "status": status, "resource_type": request.resource_type})
        if status in ACCESS_STATUSES and (not self.blocked or self.route_aborted):
            self._observe_http(request_page(request), status, location["host"], request.resource_type,
                               main_document, response.headers.get("retry-after", ""))

    def _observe_http(self, page, status, host, resource_type, main_document, retry_after):
        host = host or ""
        if (status in (401, 403) and main_document is False
                and not any(host == domain or host.endswith("." + domain) for domain in SOURCE_DOMAINS)):
            LOG.info("browser_resource_http_error host=%s resource_type=%s status=%s", host, resource_type, status)
            return
        trigger = "http_resource"
        if main_document:
            trigger = "http_main"
        elif main_document is False and resource_type == "document":
            trigger = "http_frame"
        self._record_restriction(page, trigger)
        self.observe_restriction(status, host, resource_type, main_document, retry_after)

    def observe_restriction(self, status, host, resource_type, main_document, retry_after):
        self.halt(f"Ограничение доступа HTTP {status}. Повторы остановлены.",
                  access_restriction=f"HTTP {status}")
        retry_after = retry_after.strip()
        if retry_after and not (retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10):
            try:
                retry_after = parsedate_to_datetime(retry_after).isoformat()
            except (TypeError, ValueError, OverflowError):
                retry_after = ""
        self.http_restriction = {
            "status": status, "host": host, "resource_type": resource_type,
            "main_document": main_document, "retry_after": retry_after or None,
        }

    def observe_request_failed(self, request):
        self.failed_requests.append({**network_location(request.url), "resource_type": request.resource_type,
                                     "main_document": is_main_document(request),
                                     "reason": network_error_code(request.failure)})

    def guard_navigation(self, url, main_document, page=None):
        if self.blocked and not self.route_aborted:
            return
        if CHALLENGE_PATHS.intersection(urlsplit(url).path.lower().split("/")):
            reason = "captcha"
            trigger = "navigation" if main_document is None else "main_frame" if main_document else "child_frame"
            self._record_restriction(page, trigger)
            self.halt("Обнаружен переход к CAPTCHA. Автоматический доступ остановлен.",
                      access_restriction="CAPTCHA")
        elif not self.blocked and main_document is not False and not self.allowed_page(url):
            reason = "outside_map_scope"
            LOG.warning("map_navigation_aborted view=%s reason=%s main_document=%s",
                        self._view_name(page), reason, main_document)
            self.halt("Карта перенаправила страницу за пределы разрешённого адреса.")
        else:
            return
        self.blocked_request = {**network_location(url), "main_document": main_document, "reason": reason}

    def _tiles_for_page(self, page):
        if page is None:
            return None
        if page is self.page:
            return self.road_event_tiles
        for slot in self._background_owners:
            if page is getattr(self, f"{slot}_page"):
                return getattr(self, f"{slot}_road_event_tiles")
        return None

    def configure_context(self, context):
        def guard(route):
            try:
                self.check_halted()
            except SourceHalted:
                route.abort()
                return
            request = route.request
            if request.is_navigation_request():
                main_document = is_main_document(request)
                page = request_page(request)
                self.guard_navigation(request.url, main_document, page)
                if not self.blocked and (main_document is None or (
                    main_document and self._tiles_for_page(page) is None
                )):
                    self.blocked_request = {**network_location(request.url), "main_document": main_document,
                                            "reason": "unexpected_page"}
                    self.halt("Карта попыталась открыть другую вкладку. Автоматический доступ остановлен.")
            if self.blocked:
                route.abort()
            else:
                route.fallback()

        context.route("**/*", guard)
        context.on("request", self.observe_road_event_request)
        context.on("response", self.observe_response)
        context.on("requestfailed", self.observe_request_failed)
        # Completion is matched against the exact Request, even when two views load the same tile.
        background_tiles = (getattr(self, f"{slot}_road_event_tiles") for slot in self.background_slots)
        for tiles in (self.road_event_tiles, *background_tiles):
            context.on("response", tiles.response_received)
            context.on("requestfinished", tiles.request_finished)
            context.on("requestfailed", tiles.request_failed)

    def observe_road_event_request(self, request):
        if request.resource_type not in ("document", "image", "xhr", "fetch"):
            return
        with suppress(PlaywrightError):
            frame = request.frame
            page = frame.page
            if frame != page.main_frame:
                return
            tiles = self._tiles_for_page(page)
            if tiles is None:
                return
            if request.is_navigation_request():
                tiles.reset()
            else:
                tiles.request_started(request)

    def check_access(self, page):
        self.check_halted()
        self.guard_navigation(page.url, True, page)
        self.check_halted()
        selector = self.profile.blocked_selector
        if selector and page.locator(selector).filter(visible=True).count():
            self._record_restriction(page, "visible")
            self.halt("Карта показала CAPTCHA или другое явное ограничение.",
                      access_restriction="Явное ограничение на странице")
        self.check_halted()

    def open(self, page, timeout_ms):
        self.page = page
        self.road_event_tiles.reset()
        if self.permit is not None:
            # Playwright routing handles other pages and resource requests, but skips redirect hops.
            self.guard_document_session(page, page.context.new_cdp_session(page))
        return page.locator(self.profile.map_selector)

    def reserve_background_slot(self, slot, owner):
        self.require_event_access()
        if slot not in self.background_slots or owner is None:
            raise ValueError("Неизвестный вид фоновой карты.")
        if slot in self._background_owners:
            return False
        self._background_owners[slot] = owner
        return True

    def register_background_page(self, slot, owner, page, session):
        self.require_event_access()
        if (owner is None or page is None or self._background_owners.get(slot) is not owner
                or getattr(self, f"{slot}_page") is not None or self._tiles_for_page(page) is not None
                or self.page is None or page.context is not self.page.context
                or page.is_closed() or page.url != "about:blank"):
            raise ValueError("Виду фоновой карты нужна отдельная пустая вкладка.")
        self.guard_document_session(page, session)
        getattr(self, f"{slot}_road_event_tiles").reset()
        setattr(self, f"{slot}_page", page)

    def release_background_slot(self, slot, owner):
        if owner is not None and self._background_owners.get(slot) is owner:
            del self._background_owners[slot]
            setattr(self, f"{slot}_page", None)
            getattr(self, f"{slot}_road_event_tiles").reset()

    def guard_document_session(self, page, session):
        frame_id = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

        def guard_document(event):
            url = event["request"]["url"]
            main_document = event["frameId"] == frame_id
            request_id = {"requestId": event["requestId"]}
            if "responseStatusCode" in event:
                status = event["responseStatusCode"]
                location = network_location(url)
                if main_document and page == self.page:
                    self.document_responses.append({**location, "status": status})
                if status in ACCESS_STATUSES and (not self.blocked or self.route_aborted):
                    retry_after = next((header["value"] for header in event.get("responseHeaders", ())
                                        if header["name"].lower() == "retry-after"), "")
                    self._observe_http(page, status, location["host"], "document", main_document, retry_after)
                # Continue the received response; subsequent request stages honor the stop.
                session.send("Fetch.continueRequest", request_id)
                return
            self.guard_navigation(url, main_document, page)
            if self.blocked:
                session.send("Fetch.failRequest", request_id | {"errorReason": "BlockedByClient"})
            else:
                session.send("Fetch.continueRequest", request_id)

        session.on("Fetch.requestPaused", guard_document)
        session.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": stage}
                                                   for stage in ("Request", "Response")]})

    def _wait_visible(self, locator, timeout_ms):
        if self.drain_vectors is None or timeout_ms <= 0:
            return locator.wait_for(state="visible", timeout=timeout_ms)
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            remaining_ms = max(1, math.ceil((deadline - time.monotonic()) * 1000))
            try:
                locator.wait_for(state="visible", timeout=min(250, remaining_ms))
            except PlaywrightTimeout:
                if time.monotonic() >= deadline:
                    raise
                self.drain_vectors()
            else:
                self.drain_vectors()
                return

    def last_window_action(self, slot=None):
        # A slot, unlike a page instance, survives closing/reopening a view.
        if self.independent_views or slot == "removal":
            return self._window_actions.get(slot)
        return self.last_action

    def perform_action(self, page, operation, *args, **kwargs):
        self.check_halted()
        slot = next((name for name in self._background_owners if page is getattr(self, f"{name}_page")), None)
        previous = self.last_window_action(slot)
        if previous is not None:
            remaining = self.profile.min_interval_ms / 1000 - (time.monotonic() - previous)
            if self.drain_vectors is not None:
                deadline = time.monotonic() + remaining
                while remaining > 0.25:
                    page.wait_for_timeout(250)
                    self.check_halted()
                    self.drain_vectors()
                    remaining = deadline - time.monotonic()
            if remaining > 0:
                page.wait_for_timeout(math.ceil(remaining * 1000))
        self.check_halted()
        if page.url != "about:blank":
            self.check_access(page)
        try:
            return operation(*args, **kwargs)
        finally:
            completed = time.monotonic()
            self._window_actions[slot] = completed
            # A public-link verification has its own paced slot, including
            # cities without a sector schedule. It cannot reserve the map.
            if slot != "removal":
                self.last_action = completed

    def action_ready(self, now, slot=None):
        previous = self.last_window_action(slot)
        return previous is None or now - previous >= self.profile.min_interval_ms / 1000

    def navigate(self, page, operation, *args):
        self.check_halted()
        self.document_responses.clear()
        self.resource_http_errors.clear()
        self.failed_requests.clear()
        self.blocked_request = None
        try:
            response = self.perform_action(page, operation, *args, wait_until="domcontentloaded")
            self.road_event_view_changed_at = time.monotonic()
            self.check_halted()
            if response is not None and response.status >= 400:
                raise NavigationHTTPError(response.status)
            self.check_access(page)
            return response
        except PlaywrightError as error:
            self.check_halted()
            if self.document_responses and (status := self.document_responses[-1]["status"]) >= 400:
                raise NavigationHTTPError(status) from error
            raise
        finally:
            LOG.info("browser_navigation network=%s", self.network_report())

    def require_event_access(self):
        self.check_halted()
        if self.permit is None or self.permit.view_only:
            raise SourceHalted("Захват кадра и чтение ДТП требуют полного LIVE-профиля.")

    def open_public_view(self, page):
        self.check_halted()
        if self.permit is None or not self.permit.view_only:
            raise SourceHalted("Для локальной проверки страницы нужен диагностический режим.")
        if self.last_action is not None or page.url != "about:blank":
            raise SourceHalted("Диагностический режим допускает один переход к карте.")
        return self._set_view(page, self.profile.camera)

    def set_view(self, page, camera):
        self.require_event_access()
        return self._set_view(page, camera)

    def _set_view(self, page, camera):
        self.target = camera
        if page.url != "about:blank":
            self.check_access(page)
        current = camera_from_url(page.url)
        if matches_camera(current, camera) and not trfev_from_url(page.url):
            response = self.navigate(page, page.reload) if self.profile.refresh == "reload" else None
        else:
            query = urlencode({"ll": f"{camera.longitude:.8f},{camera.latitude:.8f}", "z": camera.zoom})
            parts = urlsplit(page.url)
            base = (parts._replace(query="", fragment="").geturl()
                    if (self.profile.grid is not None or self.profile.overview is not None)
                    and is_city_traffic_page(parts) else self.profile.url)
            response = self.navigate(page, page.goto, f"{base}?{query}")
        self.check_access(page)
        return response

    @staticmethod
    def visible_once(page, selector):
        return page.locator(selector).filter(visible=True).count() == 1

    def application_ready(self, page):
        return self.visible_once(page, self.profile.ready_selector)

    def layer_control(self, page, selector, *, enabled):
        control = page.locator(selector)
        labels = "Дорожные события|Road events|Traffic alerts"
        if urlsplit(page.url).netloc == REGIONAL_MAP_HOST:
            labels += "|Yol uyarıları"
        checked = "true" if enabled else "false"
        # Match the checkbox's own label even when its text is in a nested span.
        localized = page.locator(f'[role="checkbox"][aria-checked="{checked}"]').filter(
            has_text=re.compile(rf"^\s*(?:{labels})\s*$", re.IGNORECASE),
        )
        return control.or_(localized).filter(visible=True)

    def view_controls(self, page):
        return (self.layer_control(page, self.profile.layer_enabled_selector, enabled=True).count() == 1,
                self.visible_once(page, self.profile.flat_selector))

    def regional_map_without_tilt(self, page):
        tilt = page.locator(".map-tilt-rotate-control__tilt")
        if (self.profile.overview is not None and self.target.zoom == self.profile.camera.zoom
                and (self.permit is None or not self.permit.view_only)):
            tilt = tilt.filter(visible=True)
        return (urlsplit(page.url).netloc == REGIONAL_MAP_HOST
                and not self.profile.calibrations and self.profile.verified_window is None
                and tilt.count() == 0)

    def usable_view_mode(self, page, flat):
        if self.profile.overview is not None and self.target.zoom == self.profile.camera.zoom:
            return self.grid_projection_verified and (flat or self.regional_map_without_tilt(page))
        if flat:
            return True
        # A fixed view or a detail only reads pixels in its own frame and verifies the event ID.
        fixed_view = self.profile.grid is None or self.target.zoom > self.profile.camera.zoom
        return (fixed_view or self.grid_projection_verified) and self.regional_map_without_tilt(page)

    def ready(self, page):
        if not self.application_ready(page):
            return False
        enabled, flat = self.view_controls(page)
        return enabled and self.usable_view_mode(page, flat)

    def wait_layer_enabled(self, page, timeout_ms):
        self.check_access(page)
        try:
            enabled = self.layer_control(page, self.profile.layer_enabled_selector, enabled=True)
            if self.profile.layer_disabled_selector and not enabled.count():
                disabled = self.layer_control(page, self.profile.layer_disabled_selector, enabled=False)
                self._wait_visible(enabled.or_(disabled).first, timeout_ms)
                if not enabled.count() and disabled.count() == 1:
                    self.perform_action(page, disabled.click, timeout=timeout_ms)
            self._wait_visible(enabled, timeout_ms)
        finally:
            self.check_access(page)

    def dismiss_cookie_banner(self, page, timeout_ms):
        button = page.get_by_role("button", name=ESSENTIAL_COOKIES_LABEL).filter(visible=True)
        if button.count() != 1:
            return

        def click_if_visible():
            # The banner can disappear while perform_action waits for the source interval.
            if button.count() != 1:
                return
            try:
                button.click(timeout=timeout_ms)
            except PlaywrightTimeout:
                if button.count():
                    raise

        if self.independent_views:
            # Dismissing a local consent overlay is not a map refresh or a card read.
            self.check_access(page)
            click_if_visible()
            self.check_halted()
        else:
            self.perform_action(page, click_if_visible)
        button.wait_for(state="hidden", timeout=timeout_ms)
        LOG.info("map_cookie_banner_closed selection=essential")

    def wait_ready(self, page, timeout_ms):
        self.require_event_access()
        self.check_access(page)
        stage = "application"
        try:
            self._wait_visible(page.locator(self.profile.ready_selector), timeout_ms)
            stage = "cookie_banner"
            self.dismiss_cookie_banner(page, timeout_ms)
            stage = "traffic_layer"
            self.wait_layer_enabled(page, timeout_ms)
            stage = "view_mode"
            flat = self.visible_once(page, self.profile.flat_selector)
            if not self.usable_view_mode(page, flat):
                at_overview = self.target.zoom == self.profile.camera.zoom
                if (at_overview and ((self.profile.overview is not None and flat)
                        or ((self.profile.grid is not None or self.profile.overview is not None)
                            and self.regional_map_without_tilt(page)))):
                    stage = "projection"
                    self.verify_grid_projection(page, timeout_ms)
                else:
                    self._wait_visible(page.locator(self.profile.flat_selector), timeout_ms)
                    if at_overview and self.profile.overview is not None:
                        stage = "projection"
                        self.verify_grid_projection(page, timeout_ms)
            if self.profile.overview is not None and self.target.zoom == self.profile.camera.zoom:
                self.wait_road_event_tiles(page, min(timeout_ms / 1000, ROAD_EVENT_LOAD_WAIT_SECONDS))
        except PlaywrightTimeout:
            self.check_access(page)
            LOG.info("map_readiness_timeout stage=%s layer_enabled=%s layer_disabled=%s flat=%s regional_no_tilt=%s",
                     stage, self.layer_control(page, self.profile.layer_enabled_selector, enabled=True).count(),
                     self.layer_control(page, self.profile.layer_disabled_selector, enabled=False).count()
                     if self.profile.layer_disabled_selector else None,
                     self.visible_once(page, self.profile.flat_selector), self.regional_map_without_tilt(page))
            raise
        finally:
            self.check_access(page)

    def inspect(self, page):
        self.check_access(page)
        current = camera_from_url(page.url)
        viewport = page.viewport_size
        box = page.locator(self.profile.map_selector).bounding_box()
        ready = self.application_ready(page)
        layer_enabled, flat = self.view_controls(page)
        available = (matches_camera(current, self.target) and bool(box and viewport) and ready
                     and layer_enabled and self.usable_view_mode(page, flat))
        language, dpr = page.evaluate("() => [document.documentElement.lang || null, window.devicePixelRatio]")
        camera = {
            "center": {"latitude": current.latitude, "longitude": current.longitude} if current else None,
            "zoom": current.zoom if current else None, "viewport": viewport,
            "region": {"width": round(box["width"]), "height": round(box["height"])} if box else None,
            "device_pixel_ratio": dpr, "page_language": language,
            "application_ready": ready, "layer_enabled": layer_enabled,
            "flat": flat, "rotation": None,
            "grid_geometry": ("flat_control" if flat else "measured_regional")
            if self.profile.grid is not None and self.target.zoom == self.profile.camera.zoom and available else None,
            "overview_projection_verified": (self.profile.overview is not None and self.grid_projection_verified
                                             and self.target.zoom == self.profile.camera.zoom and available),
            "readiness": "ready" if available else "camera_or_layer_unverified",
        }
        return available, camera, current

    @staticmethod
    def visible_map_point(page, region, box, x, y):
        point = click_point(box, page.viewport_size, x, y)
        if not region.evaluate("(el, p) => el.contains(document.elementFromPoint(...p))", point):
            raise ValueError("Точка перекрыта элементом вне карты.")
        return point

    @staticmethod
    def map_canvas_at(region, point):
        return region.evaluate("""(map, point) => {
            const element = document.elementFromPoint(...point);
            return !!element?.closest('canvas') && map.contains(element);
        }""", point)

    def drag_map(self, page, region, start, end, original, timeout_ms, *, camera_matches):
        def drag():
            if not camera_matches():
                raise ValueError("Исходный вид изменился перед перемещением карты.")
            box = region.bounding_box(timeout=timeout_ms)
            if box is None:
                raise ValueError("Область карты исчезла перед перемещением.")
            start_point = self.visible_map_point(page, region, box, *start)
            end_point = self.visible_map_point(page, region, box, *end)
            page.mouse.move(*start_point)
            page.mouse.down()
            try:
                page.mouse.move(*end_point, steps=18)
                # Holding the pointer at the destination suppresses inertial scrolling.
                page.wait_for_timeout(500)
                self.check_halted()
            finally:
                if not self.blocked:
                    page.mouse.up()

        self.require_event_access()
        self.perform_action(page, drag)
        page.wait_for_url(lambda url: bool((view := camera_from_url(url)) and not matches_camera(view, original)),
                          wait_until="commit", timeout=timeout_ms)
        previous = camera_from_url(page.url)
        for _ in range(5):
            page.wait_for_timeout(350)
            self.check_access(page)
            current = camera_from_url(page.url)
            if current is not None and current.zoom == original.zoom and current == previous:
                self.target = current
                self.road_event_view_changed_at = time.monotonic()
                return current
            previous = current
        raise ValueError("Камера не стабилизировалась после перемещения.")

    def pan_to_marker(self, page, region, x, y, snapshot, timeout_ms, *, camera_matches):
        box = snapshot.camera["capture_box_css"]
        center = round(box["width"] / 2), round(box["height"] / 2)
        return self.drag_map(page, region, (x, y), center, snapshot.view, timeout_ms, camera_matches=camera_matches)

    def verify_grid_projection(self, page, timeout_ms):
        region = page.locator(self.profile.map_selector)
        box = region.bounding_box(timeout=timeout_ms)
        original = camera_from_url(page.url)
        if box is None or not matches_camera(original, self.target):
            raise PlaywrightTimeout("Не подтверждён исходный вид для проверки сетки.")
        center = round(box["width"] / 2), round(box["height"] / 2)
        offset = center[0] + GRID_PROBE_X_CSS, center[1] + GRID_PROBE_Y_CSS

        def still_at(camera):
            return (matches_camera(camera_from_url(page.url), camera) and self.application_ready(page)
                    and self.layer_control(page, self.profile.layer_enabled_selector, enabled=True).count() == 1)

        try:
            moved = self.drag_map(page, region, offset, center, original, timeout_ms,
                                  camera_matches=lambda: still_at(original))
            returned = self.drag_map(page, region, center, offset, moved, timeout_ms,
                                     camera_matches=lambda: still_at(moved))
        except SourceHalted:
            raise
        except (PlaywrightError, ValueError) as error:
            raise PlaywrightTimeout("Не удалось проверить движение обзорной камеры.") from error
        dx, dy = camera_delta_css(original, moved)
        error_x, error_y = camera_delta_css(original, returned)
        residual = max(abs(dx - GRID_PROBE_X_CSS), abs(dy - GRID_PROBE_Y_CSS), abs(error_x), abs(error_y))
        self.grid_projection_verified = residual <= GRID_PAN_TOLERANCE_CSS
        LOG.info("grid_projection verified=%s zoom=%g movement_css=(%.2f, %.2f) return_css=(%.2f, %.2f)",
                 self.grid_projection_verified, returned.zoom, dx, dy, error_x, error_y)
        if not self.grid_projection_verified:
            raise PlaywrightTimeout("Движение карты не совпало с расчётом обзорной сетки.")
        if self.profile.overview is not None:
            complete = self.wait_road_event_tiles(page, min(timeout_ms / 1000, ROAD_EVENT_LOAD_WAIT_SECONDS))
            if not complete:
                LOG.info("overview_reopen_after_projection_check")
                self.navigate(page, page.reload)
                self._wait_visible(page.locator(self.profile.ready_selector), timeout_ms)
                self.wait_layer_enabled(page, timeout_ms)

    def wait_road_event_tiles(self, page, seconds):
        zoom = self.target.zoom
        if int(zoom) != zoom:
            return False
        required = tiles_covering(self.profile.overview, int(zoom))
        if self.road_event_view_changed_at == self.road_event_view_waited_at:
            return self.road_event_tiles.inspect(required).state == "complete"
        self.road_event_view_waited_at = self.road_event_view_changed_at
        deadline = time.monotonic() + seconds
        while True:
            if self.drain_vectors is not None:
                self.drain_vectors()
            coverage = self.road_event_tiles.inspect(required)
            if coverage.finished_at is not None and time.monotonic() - coverage.finished_at >= ROAD_EVENT_RENDER_SETTLE_SECONDS:
                return True
            if coverage.failed and coverage.loaded + coverage.failed == coverage.required:
                # All requests have finished. The visible markers can already be scanned.
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            page.wait_for_timeout(min(remaining, 0.25) * 1000)
            self.check_access(page)

    def pan_to_grid_view(self, page, region, camera, snapshot, timeout_ms, *, camera_matches):
        original = snapshot.view
        if original.zoom != camera.zoom or not snapshot.camera.get("grid_geometry"):
            return None
        dx, dy = camera_delta_css(original, camera)
        if max(abs(dx), abs(dy)) <= GRID_PAN_TOLERANCE_CSS:
            return original
        box = snapshot.camera["capture_box_css"]
        width, height = box["width"], box["height"]
        if (abs(dx) > width - 2 * GRID_PAN_MARGIN_CSS or abs(dy) > height - 2 * GRID_PAN_MARGIN_CSS):
            return None
        start = round((width + dx) / 2), round((height + dy) / 2)
        end = round((width - dx) / 2), round((height - dy) / 2)
        try:
            current = self.drag_map(page, region, start, end, original, timeout_ms, camera_matches=camera_matches)
        except SourceHalted:
            raise
        except (PlaywrightError, ValueError) as error:
            self.check_halted()
            LOG.info("grid_pan_unavailable error=%s", type(error).__name__)
            return None
        residual_x, residual_y = camera_delta_css(current, camera)
        matched = max(abs(residual_x), abs(residual_y)) <= GRID_PAN_TOLERANCE_CSS
        LOG.info("grid_pan verified=%s zoom=%g residual_css=(%.2f, %.2f)",
                 matched, camera.zoom, residual_x, residual_y)
        return current if matched else None

    def lookup_marker(self, page, region, x, y, timeout_ms, *, camera_matches):
        self.require_event_access()
        if not self.profile.lookup_marker_location:
            return None
        menu = page.get_by_role("menuitem", name=re.compile(r"^(What's here\?|Что здесь\?|Burada ne var\??)$", re.I))
        if menu.filter(visible=True).count():
            return None

        origin = None
        location = None

        def open_menu():
            nonlocal origin
            if not camera_matches():
                raise ValueError("Вид карты изменился до уточнения места.")
            box = region.bounding_box(timeout=timeout_ms)
            if box is None:
                raise ValueError("Область карты исчезла перед уточнением места.")
            point = self.visible_map_point(page, region, box, x, y)
            origin = page.url
            page.mouse.click(*point, button="right")

        def open_place():
            if page.url != origin or not camera_matches():
                raise ValueError("Вид карты изменился между открытием меню и выбором места.")
            self.marker_lookup_host = urlsplit(origin).netloc
            item.click(timeout=timeout_ms)

        try:
            self.perform_action(page, open_menu)
            item = menu.filter(visible=True)
            item.wait_for(state="visible", timeout=timeout_ms)
            self.perform_action(page, open_place)
            page.wait_for_url(lambda url: self.marker_place_point(url) is not None,
                              wait_until="commit", timeout=timeout_ms)
            self.check_access(page)
            point = self.marker_place_point(page.url)
            if point is None:
                return None
            latitude = re.escape(f"{point.latitude:.6f}")
            longitude = re.escape(f"{point.longitude:.6f}")
            coordinates = page.get_by_role("button", name=re.compile(rf"^{latitude}\s*,\s*{longitude}$"))
            coordinates.filter(visible=True).wait_for(state="visible", timeout=timeout_ms)
            panel = page.get_by_role("complementary").filter(has=coordinates).filter(visible=True)
            address = None
            if panel.count() == 1:
                heading = panel.get_by_role("heading").filter(visible=True).first
                if heading.count():
                    address = " ".join(heading.inner_text(timeout=timeout_ms).split()) or None
            if self.marker_place_point(page.url) == point:
                location = Location(address, point, "map_context_menu", "approximate")
            self.check_access(page)
            return location
        finally:
            try:
                self.check_halted()
                with suppress(PlaywrightError):
                    if self.marker_place_point(page.url) is not None:
                        self.navigate(page, page.go_back)
                    elif menu.filter(visible=True).count():
                        self.perform_action(page, page.keyboard.press, "Escape")
            except SourceHalted as error:
                if location is not None:
                    raise LocationLookupHalted(str(error), location) from error
                raise
            finally:
                self.marker_lookup_host = None

    def read_card(self, page, region, x, y, timeout_ms, *, camera_matches=None, before_close=None,
                  keep_open=None, previous_reply=None, defer_failed_close=False):
        self.require_event_access()
        verified_bounds = None

        def click():
            nonlocal verified_bounds
            if camera_matches is not None and not camera_matches():
                raise ValueError("Вид карты изменился после захвата кадра.")
            box = region.bounding_box(timeout=timeout_ms)
            if box is None:
                raise ValueError("Область карты исчезла перед кликом.")
            window = self.profile.verified_window
            if window is not None:
                available, camera, view = self.inspect(page)
                observed = urlsplit(page.url)
                configured = urlsplit(self.profile.url)
                if (available and view == self.profile.camera
                        and (observed.netloc, observed.path.rstrip("/")) == (configured.netloc, configured.path.rstrip("/"))
                        and window.matches(camera | {"capture_box_css": box})):
                    verified_bounds = asdict(window.bounds)
            point = self.visible_map_point(page, region, box, x, y)
            if previous_reply is not None and (trfev_from_url(page.url) != previous_reply["trfev"]
                                               or not self.map_canvas_at(region, point)):
                return False
            page.mouse.click(*point)
            return True

        def confirm(reply):
            before_close({**reply, "verified_window_bounds": verified_bounds})

        options = {"before_close": confirm} if before_close is not None else {}
        reply = self.card_reader.read(page, lambda: self.perform_action(page, click), timeout_ms,
                                      keep_open=keep_open, previous_reply=previous_reply,
                                      defer_failed_close=defer_failed_close, **options)
        if reply["status"] == "ok":
            reply["verified_window_bounds"] = verified_bounds
        return reply


class YandexMapsSource:
    name = "yandex_live"

    def __init__(self, controller, profile, card_timeout_ms, detail_detector=None, overview_filter=None, *,
                 quick_overview_details=False, early_overview_refresh=False, accept_projected_detail=None,
                 direct_overview_reads=False):
        self.controller = controller
        self.profile = profile
        self.card_timeout_ms = card_timeout_ms
        self.detail_detector = detail_detector
        self.overview_filter = overview_filter
        self.quick_overview_details = quick_overview_details
        self.accept_projected_detail = accept_projected_detail
        self.direct_overview_reads = direct_overview_reads
        self.on_detail_card = None
        self.sector_has_priority = None
        self.sector_before_city = None
        self.service_before_capture = None
        self.service_photo_idle = None
        self.service_sector_idle = None
        self.tile_detection = None
        self.next_tile_wake = 0.0
        self.first_delivery_before_city = None
        self.first_delivery_city_slot = False
        self.background_before_city = None
        self.background_city_slot = False
        self.maintenance_city_slot = False
        self.sector_recovery_city_slot = False
        self.last_maintenance_city_slot = 0.0
        self.last_city_attempt = 0.0
        self.on_sector_card = None
        self.on_detail_location = None
        self.timings = Measurements()
        self.areas = None
        self.grid_size = None
        self.coverage_ids = set()
        self.snapshot = None
        self.cached_candidates = 0
        self.outside_candidates = 0
        self.overview_layout = None
        self.overview_fingerprints = {}
        self.confirmed_overview_markers: dict[tuple[int, int], ConfirmedOverviewMarker] = {}
        self.overview_attempt_times: dict[tuple[int, int], float] = {}
        self.overview_repaint_order = None
        self.overview_recent_attempts = deque(maxlen=OVERVIEW_ATTEMPT_MEMORY_SIZE)
        self.overview_candidate_sightings: dict[tuple[int, int], tuple] = {}
        self.overview_pending_order = {}
        self.unread_overview_positions = set()
        self.parked_overview_card = None
        self.overview_card_box = None
        self.overview_card_marker = None
        self.park_overview_read = False
        self.road_event_layer = None
        self.road_event_generation = None
        self.road_event_batch = None
        self.road_event_required = None
        self.road_event_layout = None
        self.last_captured_road_event_layer = None
        self.last_road_event_wakeup = None
        self.road_event_wakeup = False
        self.stale_generation = None
        self.stale_recheck_at = None
        self.stale_recheck_delay = ROAD_EVENT_RECHECK_SECONDS
        self.early_overview_refresh = (early_overview_refresh and profile.overview is not None
                                       and profile.refresh == "in_place" and profile.grid is None)
        self.overview_refresh_generation = None
        self.layer_clock = None
        self.last_sector_hint = None
        self.sector_lead_since = None
        self.overview_generation_started_at = None
        self.overview_reloaded_at = None
        self.pending_overview_refresh_at = None
        self.overview_refresh_reservation = None
        self.incomplete_recheck_at = None
        self.incomplete_retry_delay = ROAD_EVENT_REFRESH_SECONDS
        self.removal_recheck_at = None
        self.yielded_removal_deadline = None
        self.removal_rechecks = 0
        self.removal_recheck_limit = 0
        self.osm_roads = None
        if profile.osm_roads is not None:
            try:
                self.osm_roads = OsmRoads.load(profile.osm_roads)
            except (OSError, ValueError) as error:
                LOG.warning("osm_roads_unavailable error=%s", type(error).__name__)

    def tile_priority_pending(self, name=None):
        return self.tile_detection is not None and self.tile_detection.pending(name)

    def wait_between_views(self, seconds, stop_event, *, wake_on_layer=False):
        page = self.controller.page
        if page is None or page.is_closed():
            if stop_event is None:
                time.sleep(seconds)
            else:
                stop_event.wait(seconds)
            return

        adapter = self.controller.adapter
        watch_layer = (wake_on_layer and self.profile.grid is None and self.profile.refresh == "in_place"
                       and bool(self.road_event_required) and not self.controller.reload_required)

        def layer_changed(_request):
            return (adapter.blocked or (self.tile_detection is not None and self.tile_detection.has_images())
                    or self._next_road_event_layer(page) is not None)

        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0 and not (stop_event and stop_event.is_set()):
            adapter.check_halted()
            try:
                if watch_layer and self.tile_detection is not None:
                    self.tile_detection.poll()
                    if self.tile_priority_pending() and time.monotonic() >= self.next_tile_wake:
                        adapter.check_access(page)
                        self.next_tile_wake = time.monotonic() + ROAD_EVENT_RENDER_SETTLE_SECONDS
                        self.road_event_wakeup = True
                        LOG.info("tile_wakeup timer_remaining_ms=%d", round(remaining * 1000))
                        return
                    if self.tile_detection.has_images():
                        continue
                layer = self._next_road_event_layer(page) if watch_layer else None
                if layer is not None:
                    observation, ready_at = layer
                    render_wait = ready_at - time.monotonic()
                    if render_wait > 0:
                        page.wait_for_timeout(min(remaining, 1.0, render_wait) * 1000)
                    else:
                        adapter.check_access(page)
                        if self._next_road_event_layer(page) == layer:
                            self.last_road_event_wakeup = observation
                            self.road_event_wakeup = True
                            generation, revision = observation
                            LOG.info("overview_layer_wakeup version=%s transport_revision=%d timer_remaining_ms=%d",
                                     generation.isoformat(), revision,
                                     round(max(0, deadline - time.monotonic()) * 1000))
                            return
                elif watch_layer:
                    # Check the layer and drain new arrivals before lending
                    # unused time to the already-open close-up camera. Charge
                    # the work to this wait, never extend the frame interval.
                    if self.service_photo_idle is not None and self.service_photo_idle(deadline):
                        continue
                    if self.service_sector_idle is not None and self.service_sector_idle(deadline):
                        continue
                    # The context already tracks network completion before this waiter is installed.
                    # Pump Playwright on its owning thread without refreshing the map.
                    with suppress(PlaywrightTimeout):
                        page.context.wait_for_event("requestfinished", predicate=layer_changed,
                                                    timeout=min(remaining, 1.0) * 1000)
                else:
                    page.wait_for_timeout(min(remaining, 1.0) * 1000)
            except PlaywrightError:
                adapter.check_halted()
                if not page.is_closed():
                    raise
                return
            adapter.check_halted()

    def _next_road_event_layer(self, page):
        if not self.overview_is_current() or not matches_camera(camera_from_url(page.url), self.snapshot.view):
            return None
        adapter = self.controller.adapter
        coverage = adapter.road_event_tiles.inspect(self.road_event_required)
        if coverage.state != "complete" or coverage.version is None or coverage.revision is None:
            return None
        try:
            generation = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if self.stale_generation is not None and generation <= self.stale_generation:
            return None
        # A tile can finish with new content under the same timestamp. Wake once per completed transport,
        # then fall back to the timer and scheduled maintenance if capture did not consume it.
        observation = generation, max(coverage.revision)
        if any(previous is not None and observation <= previous for previous in (
            self.last_captured_road_event_layer, self.last_road_event_wakeup,
        )):
            return None
        if not timedelta() <= datetime.now(timezone.utc) - generation <= ROAD_EVENT_MAX_AGE:
            return None
        ready_at = max(coverage.finished_at, adapter.road_event_view_changed_at) + ROAD_EVENT_RENDER_SETTLE_SECONDS
        return observation, ready_at

    def locate(self, snapshot, x, y):
        for calibration in self.profile.calibrations:
            if point := calibration.locate(snapshot.camera, x, y):
                return point
        return None

    def lookup_at_view(self, snapshot, x, y):
        controller = self.controller
        if not controller.camera_matches(snapshot):
            return None
        location = None
        try:
            location = controller.adapter.lookup_marker(
                controller.page, controller.region, x, y, self.card_timeout_ms,
                camera_matches=lambda: controller.camera_matches(snapshot),
            )
            if (not is_city_traffic_page(urlsplit(controller.page.url))
                    or not controller.camera_matches(snapshot)):
                controller.reload_required = True
        except LocationLookupHalted:
            raise
        except SourceHalted as error:
            if location is not None:
                raise LocationLookupHalted(str(error), location) from error
            raise
        except (PlaywrightError, ValueError) as error:
            controller.reload_required = True
            LOG.info("marker_location_unavailable error=%s", type(error).__name__)
        return location

    def lookup_location(self, overview, event, x, y):
        details = self.lookup_marker_details(overview, event, x, y)
        if details.preview is not None or not (self.profile.overview and self.profile.attach_map_preview):
            return details
        point = event.get("overview_point")
        if point is None or not overview.camera.get("overview_projection_verified"):
            return details
        camera = Camera(point["latitude"], point["longitude"], MIN_CENTERED_PREVIEW_ZOOM)
        preview = None
        try:
            preview = self.preview_public_card(event, camera)
        except SourceHalted as error:
            raise LocationLookupHalted(str(error), details.location) from error
        finally:
            if not self.controller.adapter.blocked:
                try:
                    self.restore_overview(overview)
                except SourceHalted as error:
                    raise LocationLookupHalted(str(error), details.location, preview) from error
        return MarkerDetails(details.location, preview)

    def lookup_marker_details(self, overview, event, x, y):
        known = event["location"]
        location = None
        preview = None
        identifier = event["trfev"]
        if (known is None and self.profile.overview is not None and self.profile.attach_map_preview
                and self.detail_detector is not None and overview.camera.get("overview_projection_verified")):
            hint = self.overview_focus_hint(overview, x, y)
            details = self.refine_marker_location(
                overview, identifier, None, None, refine_location=False, focus_hint=hint, event=event,
            )
            preview = details.preview
            if details.location is not None:
                if (preview is not None and (details.location.address or self.quick_overview_details)
                        or self.profile.detail_zoom == MIN_CENTERED_PREVIEW_ZOOM):
                    return details
                return self.refine_marker_location(
                    overview, identifier, details.location, preview, refine_location=False, event=event,
                )
        if known is not None:
            location = restore_location(known)
        elif self.profile.center_marker_location and self.detail_detector is not None:
            centered = self.locate_centered_marker(overview, identifier, x, y, event=event)
            location, preview = centered.location, centered.preview or preview
            if location is not None and not self.profile.attach_map_preview:
                return centered
        if location is None and self.profile.lookup_marker_location:
            location = self.lookup_at_view(overview, x, y)
        if location is None or self.detail_detector is None or self.profile.detail_zoom is None:
            return MarkerDetails(location, preview)
        try:
            return self.refine_marker_location(overview, identifier, location, preview,
                                               refine_location=known is None and self.profile.lookup_marker_location,
                                               event=event)
        except LocationLookupHalted:
            raise
        except SourceHalted as error:
            raise LocationLookupHalted(str(error), location, preview) from error

    def preview_public_card(self, event, camera):
        """Capture a close view with the exact public incident card if the icon is missing."""
        parts = urlsplit(event.get("event_url") or "")
        identifier = event["trfev"]
        if not is_city_traffic_page(parts) or trfev_from_url(parts.geturl()) != identifier:
            return None
        controller = self.controller
        adapter, page = controller.adapter, controller.page
        url = parts._replace(query=urlencode({
            "ll": f"{camera.longitude:.8f},{camera.latitude:.8f}", "z": camera.zoom, "trfev": identifier,
        }), fragment="").geturl()
        card = page.locator(BALLOON)
        title = card.locator(f"{FIELD}title")

        def exact_accident_card():
            return (trfev_from_url(page.url) == identifier and card.count() == 1
                    and title.inner_text(timeout=self.card_timeout_ms).strip().lower() in ACCIDENT_TITLES)

        try:
            adapter.require_event_access()
            adapter.target = camera
            adapter.navigate(page, page.goto, url)
            adapter.wait_ready(page, controller.timeout_ms)
            card.wait_for(state="visible", timeout=self.card_timeout_ms)
            available, _, view = adapter.inspect(page)
            if not (available and exact_accident_card()):
                return None
            # The public card may show the reporter's profile link.
            source = card.get_by_text(re.compile(r"^(Источник|Source|Kaynak)\s*:", re.I))
            author = card.locator(f"{FIELD}source-link")
            png = controller.region.screenshot(scale="css", timeout=controller.timeout_ms,
                                               mask=[source, author, card.locator("a")], mask_color="#ffffff")
            available, _, after = adapter.inspect(page)
            if not (available and after == view and exact_accident_card()):
                return None
            preview = encode_map_preview(png)
            if preview is not None:
                LOG.info("marker_public_card_preview_ready trfev=%s zoom=%g", identifier, camera.zoom)
            return preview
        except SourceHalted:
            raise
        except (PlaywrightError, ValueError, cv.error) as error:
            adapter.check_halted()
            LOG.info("marker_public_card_preview_unavailable error=%s", type(error).__name__)
            return None

    @staticmethod
    def overview_focus_hint(overview, x, y):
        view = overview.view
        box = overview.camera["capture_box_css"]
        center_x, center_y = project(view.longitude, view.latitude)
        scale = 2 ** (view.zoom - 15)
        return Coordinates(**unproject(center_x + (x - box["width"] / 2) / scale,
                                      center_y + (y - box["height"] / 2) / scale))

    def centered_location(self, camera, offset, meters_per_pixel):
        point = Coordinates(camera.latitude, camera.longitude)
        accuracy_m = None
        if self.profile.overview is not None:
            projected_pixel_m = math.tau * 6_378_137 * math.cos(math.radians(camera.latitude)) / (256 * 2 ** camera.zoom)
            # A centered icon on the overview still has a wider ground footprint than at detail zoom.
            accuracy_m = max(30, (offset + 8) * max(meters_per_pixel or 0, projected_pixel_m))
        location = Location(None, point, "map_center", "approximate", accuracy_m)
        if self.osm_roads is not None and (meters_per_pixel is not None or camera.zoom >= MIN_CENTERED_PREVIEW_ZOOM):
            radius = max(25, (offset + 4) * (meters_per_pixel or 0))
            if place := self.osm_roads.place_near(point, radius):
                location = replace(location, address=f"{place} (© OpenStreetMap contributors)")
        return location

    def publish_detail_location(self, event, identifier, location):
        if self.on_detail_location is None or event is None or event["trfev"] != identifier:
            return
        self.controller.adapter.check_halted()
        if self.on_detail_location(event, location):
            LOG.info("marker_detail_location_ready trfev=%s method=%s", identifier, location.method)

    def locate_centered_marker(self, overview, identifier, x, y, *, restore_view=True, event=None):
        controller = self.controller
        if not controller.camera_matches(overview):
            return MarkerDetails(None)
        adapter = controller.adapter
        snapshot = overview
        location = None
        preview = None
        moved = False
        meters_per_pixel = None
        try:
            for attempt in range(1, CENTER_ATTEMPTS + 1):
                box = snapshot.camera["capture_box_css"]
                distance = math.hypot(x - box["width"] / 2, y - box["height"] / 2)
                camera = snapshot.view
                if distance > CENTER_TOLERANCE_CSS:
                    moved = True
                    camera = adapter.pan_to_marker(controller.page, controller.region, x, y, snapshot,
                                                   self.card_timeout_ms,
                                                   camera_matches=lambda: controller.camera_matches(snapshot))
                recaptured = self.capture_centered_view(camera, box)
                if recaptured is None:
                    LOG.info("marker_center_unmatched trfev=%s reason=no_centered_frame_or_marker", identifier)
                    break
                centered, candidates = recaptured
                matched = self.match_centered_marker(centered, identifier, candidates)
                if matched is None:
                    break
                hit, offset = matched
                camera = centered.view
                displacement = math.hypot(hit.x - x, hit.y - y)
                if displacement >= 32:
                    meters_per_pixel = distance_m((snapshot.view.latitude, snapshot.view.longitude),
                                                  (camera.latitude, camera.longitude)) / displacement
                LOG.info("marker_center_check trfev=%s attempt=%d residual_css=%.2f zoom=%g",
                         identifier, attempt, offset, camera.zoom)
                if offset <= CENTER_TOLERANCE_CSS:
                    location = self.centered_location(camera, offset, meters_per_pixel)
                    self.publish_detail_location(event, identifier, location)
                    if self.profile.attach_map_preview and camera.zoom >= MIN_CENTERED_PREVIEW_ZOOM:
                        with suppress(cv.error):
                            preview = encode_map_preview(centered.png, hit)
                        if preview is not None:
                            LOG.info("marker_center_preview_ready trfev=%s zoom=%g", identifier, camera.zoom)
                    break
                x, y = hit.x, hit.y
                snapshot = centered
        except SourceHalted as error:
            raise LocationLookupHalted(str(error), location, preview) from error
        except (PlaywrightError, ValueError) as error:
            LOG.info("marker_center_unavailable trfev=%s error=%s", identifier, type(error).__name__)
        finally:
            if moved and restore_view and not adapter.blocked:
                try:
                    self.restore_overview(overview)
                except SourceHalted as error:
                    raise LocationLookupHalted(str(error), location, preview) from error
        return MarkerDetails(location, preview)

    def capture_centered_view(self, camera, expected_box, *, search_radius=CENTER_SEARCH_RADIUS_CSS):
        for delay in (0, 5, 10):
            if delay:
                self.wait_between_views(delay, None)
            snapshot = self.controller.capture(camera, self.timings, current_view=True)
            if not snapshot.available or not self.controller.camera_matches(snapshot):
                break
            captured_box = snapshot.camera["capture_box_css"]
            if snapshot.view.zoom != camera.zoom or any(
                abs(captured_box[key] - expected_box[key]) > 0.5 for key in ("x", "y", "width", "height")
            ):
                break
            image = decode_image(snapshot.png)
            height, width = image.shape
            if (width, height) != (round(expected_box["width"]), round(expected_box["height"])):
                break
            candidates = [(math.hypot(hit.x - width / 2, hit.y - height / 2), hit)
                          for hit in self.detail_detector(image)]
            nearby = sorted((pair for pair in candidates if pair[0] <= search_radius),
                            key=lambda pair: pair[0])
            if nearby:
                return snapshot, nearby
        return None

    def match_centered_marker(self, snapshot, identifier, candidates, *, overview=None):
        for offset, hit in candidates[:2]:
            reply = self.controller.read_card(hit.x, hit.y, self.card_timeout_ms, snapshot=snapshot)
            if restriction := reply.get("halt_after_record"):
                raise restriction
            if (reply["status"] == "card_error" or reply.get("view_invalidated")
                    or not self.controller.camera_matches(snapshot)):
                return None
            if reply["status"] == "ok":
                if reply["trfev"] == identifier:
                    return hit, offset
                if overview is not None and self.on_detail_card is not None:
                    self.record_detail_neighbor(overview, snapshot, hit, offset, reply)
        LOG.info("marker_center_unmatched trfev=%s candidates=%d", identifier, len(candidates))
        return None

    def record_detail_neighbor(self, overview, detail, hit, offset, reply):
        bounds = self.profile.overview
        if (bounds is None or not overview.camera.get("overview_projection_verified")
                or detail.view.zoom < MIN_CENTERED_PREVIEW_ZOOM
                or detail.camera.get("device_pixel_ratio") != overview.camera.get("device_pixel_ratio")):
            return
        identifier = reply["trfev"]
        parts = urlsplit(reply.get("event_url") or "")
        if not identifier or not is_city_traffic_page(parts) or trfev_from_url(parts.geturl()) != identifier:
            return
        camera = detail.view
        center = Coordinates(camera.latitude, camera.longitude)
        if offset <= CENTER_TOLERANCE_CSS:
            location = self.centered_location(camera, offset, None)
        else:
            point = self.overview_focus_hint(detail, hit.x, hit.y)
            radius = OVERVIEW_CITY_MARGIN_M + distance_m(
                (center.latitude, center.longitude), (point.latitude, point.longitude),
            )
            location = Location(None, point, "map_detail_projection", "approximate", radius)
        coords = reply["card"].get("coordinates") or asdict(location.coordinates)
        if not bounds.contains(coords) or (self.overview_filter is not None and not self.overview_filter(Coordinates(**coords))):
            return
        reply = {**reply, "verified_window_bounds": None, "map_observation": {
            "marker_css": {"x": hit.x, "y": hit.y},
            "center": detail.camera["center"], "zoom": camera.zoom,
            "capture_box_css": detail.camera["capture_box_css"], "detail_only": True,
        }}
        observation = {"observed_at": detail.observed_at, "area_id": self.area_id, "origin": "live",
                       "data_freshness": detail.data_freshness}
        try:
            if self.on_detail_card(reply, observation, location, lambda: encode_map_preview(detail.png, hit)):
                LOG.info("marker_detail_neighbor_registered trfev=%s zoom=%g offset_css=%.2f",
                         identifier, camera.zoom, offset)
        except SourceHalted:
            raise
        except Exception as error:
            LOG.warning("marker_detail_neighbor_record_failed trfev=%s error=%s", identifier, type(error).__name__)

    def record_sector_card(self, frame, hit, reply, first_candidate_at, *, anchor):
        # A sector read can finish while frames() has reset area_id to "pilot".
        # Only the verified city area owns these observations and their photo jobs.
        if len(self.coverage_ids) != 1:
            return None
        city_area, = self.coverage_ids
        if not city_area.startswith("overview:"):
            return None
        snapshot = frame.snapshot
        camera = snapshot.view
        name = snapshot.camera.get("sector_name", "north")
        slot = "sector" if name == "north" else name
        if (self.on_sector_card is None or self.profile.overview is None
                or snapshot.data_freshness != "confirmed" or not isinstance(name, str) or name not in SECTOR_ZOOMS
                or camera.zoom != SECTOR_ZOOMS[name] or frame.page is None
                or frame.page is not getattr(self.controller.adapter, f"{slot}_page")
                or not snapshot.camera.get("overview_projection_verified")):
            return None
        url = reply.get("event_url") or ""
        if not is_city_traffic_page(urlsplit(url)) or trfev_from_url(url) != reply["trfev"]:
            return None
        point = self.overview_focus_hint(snapshot, hit.x, hit.y)
        bounds = Bounds(**snapshot.camera["sector_bounds"])
        coords = reply["card"].get("coordinates") or asdict(point)
        if not (bounds.contains(asdict(point)) and self.profile.overview.contains(coords)):
            return None
        if distance_m((point.latitude, point.longitude),
                      (coords["latitude"], coords["longitude"])) > OVERVIEW_CITY_MARGIN_M:
            return None
        if self.overview_filter is not None and not self.overview_filter(Coordinates(**coords)):
            LOG.info("sector_%s_card_outside_city trfev=%s", name, reply["trfev"])
            return None
        box = snapshot.camera["capture_box_css"]
        offset = math.hypot(hit.x - box["width"] / 2, hit.y - box["height"] / 2)
        tip_offset = math.hypot(anchor[0] - box["width"] / 2, anchor[1] - box["height"] / 2)
        location = (self.centered_location(camera, max(offset, tip_offset), None) if offset <= CENTER_TOLERANCE_CSS
                    else Location(None, point, "map_overview_projection", "approximate", OVERVIEW_CITY_MARGIN_M))
        reply = {**reply, "first_candidate_at": first_candidate_at, "overview_point": asdict(point),
                 "verified_window_bounds": None, "map_observation": {
                     "marker_css": {"x": hit.x, "y": hit.y}, "center": snapshot.camera["center"],
                     "zoom": camera.zoom, "capture_box_css": box, "detail_only": True, "sector": name,
                 }}
        if frame.local_tiles is not None:
            reply["map_observation"]["local_tile_count"] = len(frame.local_tiles)
        observation = {"observed_at": snapshot.observed_at, "area_id": city_area,
                       "origin": "live", "data_freshness": snapshot.data_freshness,
                       "road_event_generation": datetime.strptime(frame.batch[0], "%Y.%m.%d.%H.%M.%S")
                       .replace(tzinfo=timezone.utc).isoformat()}
        self.controller.adapter.check_halted()
        return self.on_sector_card(reply, observation, location)

    def refine_marker_location(self, overview, identifier, location, preview, *, refine_location, focus_hint=None,
                               event=None):
        controller = self.controller
        point = focus_hint if focus_hint is not None else location.coordinates
        zoom = MIN_CENTERED_PREVIEW_ZOOM if focus_hint is not None else self.profile.detail_zoom
        target = Camera(point.latitude, point.longitude, zoom)
        map_estimate = location is not None and location.method in ("map_center", "map_detail_projection")
        try:
            detail = controller.capture(target, self.timings)
            if not detail.available:
                LOG.info("marker_detail_unavailable trfev=%s zoom=%g reason=%s", identifier, target.zoom,
                         detail.error or "camera_or_layer_unverified")
                return MarkerDetails(location, preview)
            if (focus_hint is not None or (self.profile.overview is not None
                    and overview.view.zoom < MIN_CENTERED_PREVIEW_ZOOM and map_estimate)):
                radius = max(CENTER_SEARCH_RADIUS_CSS,
                             OVERVIEW_FOCUS_TOLERANCE_CSS * 2 ** (zoom - overview.view.zoom))
            else:
                radius = CENTER_SEARCH_RADIUS_CSS if map_estimate else math.inf
            recaptured = self.capture_centered_view(detail.view, detail.camera["capture_box_css"], search_radius=radius)
            if recaptured is None:
                LOG.info("marker_detail_unavailable trfev=%s zoom=%g reason=no_centered_frame_or_marker",
                         identifier, target.zoom)
                return MarkerDetails(location, preview)
            detail, candidates = recaptured
            match = self.match_centered_marker(detail, identifier, candidates, overview=overview)
            if match is None:
                return MarkerDetails(location, preview)
            hit, offset = match
            LOG.info("marker_detail_confirmed trfev=%s zoom=%g", identifier, detail.view.zoom)
            verify_center = (not refine_location and (focus_hint is not None or (
                (self.profile.grid is not None or self.profile.overview is not None) and map_estimate
                and detail.view.zoom >= MIN_CENTERED_PREVIEW_ZOOM > overview.view.zoom
            )))
            if verify_center and offset <= CENTER_TOLERANCE_CSS:
                location = self.centered_location(detail.view, offset, None)
                LOG.info("marker_detail_centered trfev=%s zoom=%g residual_css=%.2f", identifier,
                         detail.view.zoom, offset)
                self.publish_detail_location(event, identifier, location)
            if self.profile.attach_map_preview:
                with suppress(cv.error):
                    preview = encode_map_preview(detail.png, hit) or preview
            if refine_location:
                refined = self.lookup_at_view(detail, hit.x, hit.y)
                if refined is not None:
                    LOG.info("marker_location_resolved zoom=%g method=%s", detail.view.zoom, refined.method)
                    location = refined
                    self.publish_detail_location(event, identifier, location)
            elif verify_center and offset > CENTER_TOLERANCE_CSS:
                if (focus_hint is not None and preview is not None and event is not None
                        and self.accept_projected_detail is not None
                        and detail.camera.get("device_pixel_ratio") == overview.camera.get("device_pixel_ratio")):
                    point = self.overview_focus_hint(detail, hit.x, hit.y)
                    pin = Camera(point.latitude, point.longitude, detail.view.zoom)
                    projected = replace(self.centered_location(pin, 0, None), method="map_detail_projection",
                                        accuracy_m=DETAIL_PROJECTION_MARGIN_M)
                    if self.accept_projected_detail(event, asdict(projected)):
                        location = projected
                        LOG.info("marker_detail_projection_used trfev=%s zoom=%g offset_css=%.2f", identifier,
                                 detail.view.zoom, offset)
                        return MarkerDetails(location, preview)
                centered = self.locate_centered_marker(detail, identifier, hit.x, hit.y, restore_view=False, event=event)
                if centered.location is not None:
                    location = centered.location
                    preview = centered.preview or preview
            return MarkerDetails(location, preview)
        except LocationLookupHalted as error:
            raise LocationLookupHalted(str(error), error.location or location, error.preview or preview) from error
        except SourceHalted as error:
            raise LocationLookupHalted(str(error), location, preview) from error
        except (PlaywrightError, ValueError) as error:
            LOG.info("marker_detail_unavailable error=%s", type(error).__name__)
            return MarkerDetails(location, preview)
        finally:
            if not controller.adapter.blocked:
                try:
                    self.restore_overview(overview)
                except SourceHalted as error:
                    raise LocationLookupHalted(str(error), location, preview) from error

    def restore_overview(self, overview):
        controller = self.controller
        try:
            restored = controller.capture(overview.view, self.timings)
            if restored.available and controller.camera_matches(overview):
                return
        except PlaywrightError:
            pass
        controller.reload_required = True

    def capture_overview(self, camera, previous):
        controller = self.controller
        self.overview_card_box = None
        self.overview_card_marker = None
        if self.parked_overview_card is not None:
            if (current := self.capture_around_open_card(previous)) is not None:
                return current
            if not controller.adapter.action_ready(time.monotonic()):
                return ViewSnapshot(False, error="OverviewCardCleanupPending", source_state="loading",
                                    data_freshness="loading")
            self.clear_parked_overview_card()
        reuse_view = self.profile.overview is not None and previous is not None and previous.available
        prefer_fresh = self.road_event_wakeup and reuse_view
        self.road_event_wakeup = False
        if prefer_fresh and (current := self.capture_current_overview(previous)) is not None:
            # A naturally updated layer can already satisfy a pending freshness or removal check.
            return current

        now = time.monotonic()
        can_reopen = self.overview_reload_ready(now)
        recheck_at = self.overview_recheck_at()
        if (can_reopen and recheck_at is not None and now >= recheck_at and reuse_view
                and not self.unread_candidate_has_priority(now, recheck_at, allow_background=True)):
            with suppress(PlaywrightError):
                if controller.camera_matches(previous) and self.overview_is_current():
                    if (self.early_overview_refresh and self.road_event_required
                            and self._next_road_event_layer(controller.page) is not None):
                        if (current := self.capture_current_overview(previous)) is not None:
                            return current
                    if (self.incomplete_recheck_at is not None or self.stale_generation is not None
                            or self.overview_still_stagnant()):
                        return self.recheck_stale_overview(previous, now)
        if (can_reopen and self.incomplete_recheck_at is None and self.removal_recheck_at is not None
                and now >= self.removal_recheck_at and reuse_view
                and not self.unread_candidate_has_priority(now, self.removal_recheck_at)
                and controller.camera_matches(previous) and self.overview_is_current()):
            # A removal timer can already be overdue when a new layer paints.
            # Preserve one ready click on the verified city view, even if the
            # usual grace period elapsed before the icon was visible.
            if (self.removal_recheck_at != self.yielded_removal_deadline
                    and self.fresh_city_read(now) and self.road_event_batch is not None
                    and self.stale_generation is None and not self.sector_lead_needs_refresh(now)):
                self.yielded_removal_deadline = self.removal_recheck_at
                LOG.info("overview_removal_yield_first_read overdue_s=%.2f", now - self.removal_recheck_at)
            else:
                self.reload_overview_page(now)
                return controller.capture(previous.view, self.timings, current_view=True)
        if reuse_view and not prefer_fresh and (current := self.capture_current_overview(previous)) is not None:
            return current
        if self.profile.grid is not None and self.profile.refresh == "in_place" and previous and previous.available:
            def still_current():
                return controller.camera_matches(previous)

            if matches_camera(previous.view, camera):
                return controller.capture(camera, self.timings)
            with suppress(PlaywrightError):
                if still_current():
                    current = controller.adapter.pan_to_grid_view(
                        controller.page, controller.region, camera, previous, self.card_timeout_ms,
                        camera_matches=still_current,
                    )
                    if current is not None:
                        return controller.capture(current, self.timings, current_view=True)
        return controller.capture(camera, self.timings)

    def capture_around_open_card(self, previous):
        controller = self.controller
        page = controller.page
        adapter = controller.adapter
        card = self.parked_overview_card
        reference = card["overview"]
        if (controller.reload_required or not previous or not card["trfev"]
                or page is not card["page"] or page.is_closed()):
            return None
        expected = reference.camera["capture_box_css"]
        timeout = OPEN_CARD_CAPTURE_TIMEOUT_MS
        balloon = page.locator(BALLOON)
        viewport = reference.camera["viewport"]

        def verify():
            adapter.check_access(page)
            url = page.url
            if trfev_from_url(url) != card["trfev"] or not is_city_traffic_page(urlsplit(url)):
                return None
            if (camera_from_url(url) != reference.view or not adapter.ready(page)
                    or page.viewport_size != viewport
                    or page.evaluate("() => window.devicePixelRatio") != reference.camera["device_pixel_ratio"]
                    or controller.region.bounding_box(timeout=timeout) != expected or balloon.count() != 1):
                return None
            return balloon.bounding_box(timeout=timeout)

        with suppress(PlaywrightError):
            overlay = verify()
            if overlay is None:
                return None
            captured = time.monotonic()
            png = self.timings.measure("capture", page.screenshot, clip=expected, scale="css", timeout=timeout)
            observed = datetime.now(timezone.utc).isoformat()
            if verify() != overlay:
                return None
            self.overview_card_box = overlay
            self.overview_card_marker = card["position"]
            return replace(reference, camera={**reference.camera, "url": page.url}, png=png,
                           observed_at=observed, captured_monotonic=captured, data_freshness="unverified")
        return None

    def clear_parked_overview_card(self):
        controller = self.controller
        card = self.parked_overview_card
        self.parked_overview_card = None
        if controller.page is not card["page"] or controller.page.is_closed():
            return
        try:
            controller.adapter.card_reader.clear(controller.page, OPEN_CARD_CAPTURE_TIMEOUT_MS)
            LOG.info("overview_card_closed_between_frames")
        except PlaywrightError:
            controller.adapter.check_halted()
            controller.reload_required = True

    def recently_read_for_refresh(self, position, now, fingerprint=None):
        if fingerprint is None:
            fingerprint = self.overview_fingerprints.get(position)
        if fingerprint is None or fingerprint[3]:
            return False
        last_read = self.remembered_overview_attempt(position, fingerprint, now, exact_confirmed=True)
        return last_read is not None and now - last_read < OVERVIEW_MARKER_RECHECK_SECONDS

    def parked_unread_positions(self, now):
        card = self.parked_overview_card
        if card is None or self.snapshot is None:
            return set()
        clean = card["clean_overview"]
        if (self.road_event_batch is None or self.road_event_batch != clean["batch"]
                or now - clean["captured_at"] > 4 * self.profile.min_interval_ms / 1000):
            return set()
        # Until the first verified frame after a click or direct switch, the last
        # balloon box belongs to the previous view. Protect the saved queue for that frame.
        has_current_box = self.overview_card_box is not None and self.overview_card_marker == card["position"]
        return {position for position, (fingerprint, _, batch) in clean["unread_sightings"].items()
                if batch == self.road_event_batch and position != card["position"]
                and position not in self.overview_attempt_times
                and not self.recently_read_for_refresh(position, now, fingerprint)
                and (not has_current_box or self.overview_card_covers(position, max(fingerprint[:2]) / 2 + 5))}

    def refresh_from_parked_overview(self, now):
        controller = self.controller
        card = self.parked_overview_card
        if (card is None or not self.early_overview_refresh or not self.overview_reload_ready(now)
                or controller.reload_required
                or self.overview_card_box is None
                or controller.page is not card["page"] or controller.page.is_closed()):
            return False
        recheck_at = self.overview_recheck_at()
        layer_due = (recheck_at is not None and now >= recheck_at
                     and (self.incomplete_recheck_at is not None or self.stale_generation is not None
                          or self.overview_still_stagnant()))
        removal_due = (self.incomplete_recheck_at is None and self.removal_recheck_at is not None
                       and now >= self.removal_recheck_at)
        if not (layer_due or removal_due):
            return False
        # This decision spends one action either way. A recent exact confirmed
        # click may yield to a due refresh; keep untried or changed pixels on screen.
        peer_refresh = layer_due and self.sector_lead_needs_refresh(now)
        if not peer_refresh:
            for position in self.unread_overview_positions - self.overview_attempt_times.keys():
                if not self.recently_read_for_refresh(position, now):
                    LOG.info("overview_card_refresh_deferred reason=unread_position")
                    return False
        clean_overview = card["clean_overview"]
        batch = self.road_event_batch
        if batch is not None and batch != clean_overview["batch"]:
            # A complete batch can bring new pixels even when its version is unchanged.
            LOG.info("overview_card_refresh_deferred reason=new_tile_batch")
            return False
        if not peer_refresh and self.parked_unread_positions(now):
            LOG.info("overview_card_refresh_deferred reason=occluded_position")
            return False
        overview_url = clean_overview["url"]
        target = urlsplit(overview_url)
        page = controller.page
        try:
            current_url = page.url
            current = urlsplit(current_url)
            if (not is_city_traffic_page(target) or trfev_from_url(overview_url)
                    or not is_city_traffic_page(current) or not card["trfev"]
                    or trfev_from_url(current_url) != card["trfev"] or current_url != self.snapshot.camera["url"]
                    or (target.netloc, target.path) != (current.netloc, current.path)
                    or camera_from_url(overview_url) != self.snapshot.view
                    or not controller.camera_matches(self.snapshot) or page.url != current_url):
                return False
        except PlaywrightError:
            controller.adapter.check_halted()
            return False
        if self.road_event_required:
            coverage = controller.adapter.road_event_tiles.inspect(self.road_event_required)
            if (coverage.state == "complete" and coverage.version is not None and coverage.revision is not None
                    and (self.road_event_required, coverage.revision) != clean_overview["batch"]):
                return False
        self.parked_overview_card = None
        if layer_due:
            self.schedule_overview_recheck(now)
        try:
            self.reload_overview_page(now, cooperative=True, coalesced=layer_due, overview_url=overview_url)
            LOG.info("overview_card_closed_by_refresh layer_due=%s removal_due=%s", layer_due, removal_due)
        except PlaywrightError as error:
            controller.adapter.check_halted()
            controller.reload_required = True
            LOG.warning("overview_card_refresh_failed reason=%s", type(error).__name__)
        return True

    def overview_card_covers(self, position, radius=18):
        overlay = self.overview_card_box
        if overlay is None:
            return False
        x, y = position
        marker_x, marker_y = self.overview_card_marker
        if math.hypot(x - marker_x, y - marker_y) < OVERVIEW_MARKER_SEPARATION_CSS:
            return True
        box = self.snapshot.camera["capture_box_css"]
        x += box["x"]
        y += box["y"]
        return (overlay["x"] - radius <= x <= overlay["x"] + overlay["width"] + radius
                and overlay["y"] - radius <= y <= overlay["y"] + overlay["height"] + radius)

    def capture_current_overview(self, previous):
        controller = self.controller
        with suppress(PlaywrightError):
            # A measured round trip can leave the camera a few pixels from the nominal center.
            # Keep the measured camera only while the same unobstructed map view is still current.
            if controller.camera_matches(previous) and self.overview_is_current():
                current = controller.capture(previous.view, self.timings, current_view=True)
                if (current.available and current.view == previous.view
                        and current.camera.get("capture_box_css") == previous.camera.get("capture_box_css")
                        and is_city_traffic_page(urlsplit(current.camera["url"]))
                        and not trfev_from_url(current.camera["url"])
                        and controller.camera_matches(previous)):
                    return current
        return None

    def overview_is_current(self):
        url = self.controller.page.url
        return is_city_traffic_page(urlsplit(url)) and not trfev_from_url(url)

    def overview_recheck_at(self):
        if self.incomplete_recheck_at is not None:
            return self.incomplete_recheck_at
        if self.layer_clock is None or self.stale_generation is not None:
            return self.stale_recheck_at
        return self.layer_clock.city_deadline(self.overview_refresh_generation, self.stale_recheck_at,
                                              time.monotonic(), self.profile.min_interval_ms / 1000)

    def follow_sector_before_maintenance(self, now):
        if (self.layer_clock is None or self.parked_overview_card is not None
                or self.incomplete_recheck_at is not None or self.stale_generation is not None
                or not self.overview_reload_ready(now) or not self.road_event_batch
                or self.tile_priority_pending() or self.first_delivery_navigation_priority(now)):
            return False
        lead = self.layer_clock.catching_up("city", self.overview_refresh_generation, now)
        return lead is not None and self.overview_still_stagnant()

    def overview_recheck_due(self, now):
        deadline = self.overview_recheck_at()
        return deadline is not None and now >= deadline

    def overview_reload_ready(self, now):
        if not self.early_overview_refresh:
            return True
        return (self.controller.adapter.action_ready(now) and (self.overview_reloaded_at is None
                or now - self.overview_reloaded_at >= ROAD_EVENT_REFRESH_SECONDS))

    def note_sector_generation(self, generation, name="north"):
        if (not isinstance(name, str) or name not in SECTOR_ZOOMS or not self.early_overview_refresh
                or (self.last_sector_hint is not None and generation <= self.last_sector_hint)):
            return
        self.last_sector_hint = generation
        # A partial city frame clears road_event_generation. Keep its last
        # verified version so a healthy sector can shorten a long recovery wait.
        city = self.overview_refresh_generation
        if ((city is None and self.incomplete_recheck_at is None and self.stale_generation is None)
                or (city is not None and generation <= city)):
            return
        now = time.monotonic()
        if self.sector_lead_since is None:
            self.sector_lead_since = now
        due = max(now, (self.overview_reloaded_at or 0) + ROAD_EVENT_REFRESH_SECONDS)
        deadline = self.overview_recheck_at()
        if deadline is None or due < deadline:
            if self.incomplete_recheck_at is not None:
                self.incomplete_recheck_at = due
            else:
                self.stale_recheck_at = due
            LOG.info("overview_newer_sector_layer city=%s sector=%s generation=%s recheck_in_s=%.2f",
                     city.isoformat() if city else "unverified", name, generation.isoformat(), due - now)

    def sector_lead_needs_refresh(self, now):
        if self.sector_lead_since is None:
            return False
        # Reserve one ordinary city read between consecutive refresh attempts.
        since = max(self.sector_lead_since, self.overview_reloaded_at or 0)
        return self.last_city_attempt >= since or now - since >= ROAD_EVENT_REFRESH_SECONDS

    def first_city_read_waiting(self):
        return any(pos not in self.overview_attempt_times for pos in self.unread_overview_positions)

    def fresh_city_read(self, now):
        # Cover the next shared action even if the PNG arrived just after
        # the previous action. Do not extend the deadline on every screenshot.
        grace = (self.profile.min_interval_ms + 2 * self.profile.frame_interval_ms) / 1000
        # A reload or a sector action can consume the first available turn.
        # Keep a still-visible arrival ahead of the next routine action until
        # the city has had a click. Bound this extension to one extra turn.
        interval = self.profile.min_interval_ms / 1000
        for pos, (_, first, last, _) in self.overview_pending_order.items():
            if pos not in self.unread_overview_positions or pos in self.overview_attempt_times:
                continue
            if now - first < grace:
                return True
            if (self.last_city_attempt < first and now - last < grace and now - first < grace + interval
                    and self.parked_overview_card is None and self.road_event_batch is not None
                    and self.stale_generation is None and self.incomplete_recheck_at is None):
                return True
        return False

    def reserved_overview_position(self, now):
        if self.overview_refresh_reservation is None:
            return None
        position, fingerprint, started_at, until = self.overview_refresh_reservation
        view_changed_at = max(self.overview_reloaded_at or 0, self.controller.adapter.road_event_view_changed_at)
        if (now < until and view_changed_at < started_at
                and self.overview_fingerprints.get(position) == fingerprint):
            return position
        return None

    def reserve_nearby_overview_refresh(self, position, marker, now, interval):
        deadline = self.overview_recheck_at()
        if (not self.early_overview_refresh or deadline is None or self.road_event_batch is None
                or self.stale_generation is not None or self.incomplete_recheck_at is not None
                or self.controller.reload_required):
            return False
        reload_at = max(deadline, (self.overview_reloaded_at or 0) + ROAD_EVENT_REFRESH_SECONDS)
        if (reload_at > now + interval
                or (self.removal_recheck_at is not None and self.removal_recheck_at <= reload_at)):
            return False
        if self.overview_refresh_reservation is not None:
            return self.reserved_overview_position(now) == position
        fingerprint = self.overview_fingerprints.get(position)
        if fingerprint is None or fingerprint[3]:
            return False
        if marker is None:
            if position in self.confirmed_overview_markers:
                return False
            checked_at = self.remembered_overview_attempt(position, fingerprint, now, exact_confirmed=True)
        else:
            if marker.fingerprint != fingerprint:
                return False
            checked_at = marker.checked_at
        if checked_at is None or now - checked_at >= OVERVIEW_MARKER_RECHECK_SECONDS:
            return False
        hold = interval + self.profile.frame_interval_ms / 1000
        until = now + hold
        self.overview_refresh_reservation = position, fingerprint, now, until
        LOG.info("overview_refresh_slot_reserved reload_in_s=%.2f hold_s=%.2f", max(0, reload_at - now), hold)
        return True

    def keep_card_until_refresh(self, now, interval):
        """Use one upcoming navigation to dismiss the old card and refresh the layer."""
        if (not self.early_overview_refresh or self.layer_clock is None
                or self.layer_clock.city_target(self.overview_refresh_generation) is None
                or self.stale_generation is not None or self.incomplete_recheck_at is not None
                or self.controller.reload_required or not self.road_event_batch
                or self.tile_priority_pending("city")):
            return False
        clean = self.parked_overview_card["clean_overview"]
        if clean["batch"] != self.road_event_batch:
            return False
        deadline = self.overview_recheck_at()
        if deadline is None:
            return False
        due = max(deadline, (self.overview_reloaded_at or 0) + ROAD_EVENT_REFRESH_SECONDS)
        # A first read, an occluded hit, a changed layer or a removal check
        # must still get a clean frame. Never chain multiple holds.
        if (not now < due < now + interval or due - clean["captured_at"] > 3 * interval
                or (self.removal_recheck_at is not None and self.removal_recheck_at <= due)):
            return False
        if not self.parked_overview_card.get("holding_for_refresh"):
            self.parked_overview_card["holding_for_refresh"] = True
            LOG.info("overview_card_wait_for_refresh remaining_s=%.2f", due - now)
        return True

    def background_can_take_city_slot(self, now, *, overdue_background_only=False, overdue_sector_only=False):
        if (self.background_before_city is None or self.road_event_batch is None
                or self.parked_overview_card is not None or self.controller.reload_required
                or self.incomplete_recheck_at is not None or self.stale_generation is not None
                or (not overdue_sector_only and self.removal_recheck_at is not None and now >= self.removal_recheck_at)):
            return False
        if overdue_sector_only:
            # Full city capture has already had its turn to refresh or close the popup.
            # If it retained this healthy frame for unread pixels, the old city deadline
            # must not veto an aged sector request on every subsequent full frame.
            return self.background_before_city(now, overdue_sector_only=True)
        if not (overdue_background_only or overdue_sector_only):
            return not self.first_city_read_waiting() and self.background_before_city(now)
        next_turn = now + (self.profile.min_interval_ms + self.profile.frame_interval_ms) / 1000
        deadline = self.overview_recheck_at()
        if deadline is not None and next_turn >= deadline + ROAD_EVENT_REFRESH_SECONDS:
            return False
        return self.background_before_city(now, overdue_background_only=True)

    def first_delivery_navigation_priority(self, now):
        if (self.first_delivery_before_city is None or self.road_event_batch is None
                or self.controller.reload_required or self.incomplete_recheck_at is not None
                or self.stale_generation is not None or self.fresh_city_read(now)):
            return None
        deadline = self.overview_recheck_at()
        # A first delivery may use a healthy city turn only if the next turn can still refresh the layer.
        if deadline is not None and now + self.profile.min_interval_ms / 1000 >= deadline + ROAD_EVENT_REFRESH_SECONDS:
            return None
        return self.first_delivery_before_city(now)

    def unread_candidate_has_priority(self, now, deadline, *, allow_background=False):
        # Give a newly seen marker the next click. A continuously changing cluster must
        # still allow the source to recover if earlier reads cannot confirm it.
        if (not self.early_overview_refresh or now - deadline >= ROAD_EVENT_REFRESH_SECONDS
                or self.sector_lead_needs_refresh(now)):
            return False
        if self.incomplete_recheck_at is not None and now >= self.incomplete_recheck_at:
            # An incomplete city view cannot park a card. Another click
            # plus closing it would occupy two successive action slots.
            return False
        # A prepared boundary check may borrow a turn only inside the same
        # grace period as a new city marker. A due source refresh must still run.
        if self.first_delivery_navigation_priority(now):
            return True
        reserved = None
        if (allow_background and self.stale_generation is None and self.incomplete_recheck_at is None
                and (self.removal_recheck_at is None or now < self.removal_recheck_at)):
            reserved = self.reserved_overview_position(now)
        # A reload clears the current click list. Do not spend the refresh
        # grace period re-reading the same recent, unambiguous pixels.
        unread = any(pos != reserved and not self.recently_read_for_refresh(pos, now)
                     for pos in self.unread_overview_positions - self.overview_attempt_times.keys())
        if unread or (self.sector_has_priority is not None and self.sector_has_priority(now)):
            return True
        if (allow_background and reserved is None and not self.follow_sector_before_maintenance(now)
                and self.background_can_take_city_slot(now)):
            self.background_city_slot = True
            return True
        return False

    def overview_still_stagnant(self):
        if not self.early_overview_refresh or not self.road_event_required:
            return False
        coverage = self.controller.adapter.road_event_tiles.inspect(self.road_event_required)
        generation = self.overview_refresh_generation
        return (generation is not None and coverage.state == "complete"
                and coverage.version == generation.strftime("%Y.%m.%d.%H.%M.%S"))

    def reload_overview_page(self, now, *, cooperative=False, coalesced=False, overview_url=None):
        controller = self.controller
        page = controller.page
        if self.layer_clock is not None:
            self.layer_clock.navigating("city", self.overview_refresh_generation, now)
        self.pending_overview_refresh_at = None
        try:
            if overview_url is None:
                controller.adapter.navigate(page, page.reload)
            else:
                controller.adapter.navigate(page, page.goto, overview_url)
            if self.removal_recheck_at is not None and now >= self.removal_recheck_at:
                # The same navigation also gives the pending removal series a fresh-layer attempt.
                self.removal_rechecks += 1
                self.removal_recheck_at = None
                LOG.info("overview_reopen_for_removal_confirmation attempt=%d coalesced=%s",
                         self.removal_rechecks, coalesced)
            if cooperative:
                # The verified camera is unchanged. Check the tile batch on the frame and wake on its completion.
                self.pending_overview_refresh_at = controller.adapter.road_event_view_changed_at
                controller.adapter.road_event_view_waited_at = self.pending_overview_refresh_at
        finally:
            self.overview_reloaded_at = time.monotonic()

    def schedule_overview_recheck(self, now):
        if self.incomplete_recheck_at is not None:
            delay = self.incomplete_retry_delay
            self.incomplete_recheck_at = now + delay
            self.incomplete_retry_delay = min(delay * 2, ROAD_EVENT_STALE_RETRY_MAX_SECONDS)
            LOG.info("overview_reopen_incomplete layer=%s next_retry_seconds=%d", self.road_event_layer, delay)
        elif self.stale_generation is not None:
            delay = self.stale_recheck_delay
            self.stale_recheck_at = now + delay
            self.stale_recheck_delay = min(delay * 2, ROAD_EVENT_STALE_RETRY_MAX_SECONDS)
            LOG.info("overview_reopen_stale version=%s next_retry_seconds=%d", self.stale_generation.isoformat(), delay)
        else:
            self.stale_recheck_at = now + ROAD_EVENT_REFRESH_SECONDS
            LOG.info("overview_reopen_stagnant version=%s next_retry_seconds=%d",
                     self.overview_refresh_generation.isoformat(), ROAD_EVENT_REFRESH_SECONDS)

    def recheck_stale_overview(self, previous, now):
        controller = self.controller
        self.schedule_overview_recheck(now)
        try:
            self.reload_overview_page(now, cooperative=self.early_overview_refresh, coalesced=True)
        except PlaywrightError as error:
            controller.adapter.check_halted()
            reason = type(error).__name__
            LOG.warning("overview_reopen_stale_failed reason=%s", reason)
            return ViewSnapshot(False, error=reason, source_state="error", data_freshness="unverified")
        # A reload alone does not establish freshness. Inspect all tiles of the verified view again.
        return controller.capture(previous.view, self.timings, current_view=True)

    def watch_overview_generation(self, generation, age, captured_monotonic):
        previous = self.overview_refresh_generation
        reloaded_at = self.pending_overview_refresh_at
        self.pending_overview_refresh_at = None
        if previous is None or generation > previous:
            rechecking = self.stale_recheck_at is not None
            if previous is not None and self.last_sector_hint is not None and previous < self.last_sector_hint <= generation:
                LOG.info("overview_sector_version_reached previous=%s requested=%s current=%s",
                         previous.isoformat(), self.last_sector_hint.isoformat(), generation.isoformat())
            if self.last_sector_hint is not None and generation >= self.last_sector_hint:
                self.sector_lead_since = None
            if previous is not None and rechecking:
                LOG.info("overview_stagnation_ended previous=%s current=%s", previous.isoformat(), generation.isoformat())
            self.overview_refresh_generation = generation
            self.overview_generation_started_at = captured_monotonic
            self.stale_recheck_at = None
            self.stale_recheck_delay = ROAD_EVENT_RECHECK_SECONDS
            if previous is None or (reloaded_at is not None
                                    and 0 <= captured_monotonic - reloaded_at < ROAD_EVENT_REFRESH_SECONDS):
                navigation = max(reloaded_at or 0, self.controller.adapter.road_event_view_changed_at)
                navigation = navigation or captured_monotonic
                minimum_age_wait = max(0.0, (ROAD_EVENT_STAGNATION_MIN_AGE - age).total_seconds())
                # A warm reload already spent part of this interval on navigation and rendering.
                self.stale_recheck_at = max(navigation + ROAD_EVENT_REFRESH_SECONDS,
                                           captured_monotonic + minimum_age_wait)
            if self.last_sector_hint is not None and generation < self.last_sector_hint:
                # The reload can return an intermediate version. Keep waiting
                # for the witnessed version rather than declaring the views synced.
                self.stale_recheck_at = max(captured_monotonic, (self.overview_reloaded_at or 0)
                                            + ROAD_EVENT_REFRESH_SECONDS)
        elif (generation == previous and self.stale_recheck_at is None and age >= ROAD_EVENT_STAGNATION_MIN_AGE
              and captured_monotonic - self.overview_generation_started_at >= ROAD_EVENT_REFRESH_SECONDS):
            self.stale_recheck_at = captured_monotonic

    def watch_incomplete_overview(self, overview):
        if not self.early_overview_refresh or not self.road_event_required:
            return
        if overview.data_freshness == "confirmed" or (overview.data_freshness == "stale" and self.stale_generation):
            if self.incomplete_recheck_at is not None:
                if self.incomplete_retry_delay != ROAD_EVENT_REFRESH_SECONDS:
                    LOG.info("overview_tile_coverage_recovered layer=%s", self.road_event_layer)
                self.incomplete_recheck_at = None
                self.incomplete_retry_delay = ROAD_EVENT_REFRESH_SECONDS
        elif self.incomplete_recheck_at is None:
            self.incomplete_recheck_at = overview.captured_monotonic + ROAD_EVENT_INCOMPLETE_GRACE_SECONDS

    def update_removal_recheck(self, pending_absences, fresh_overview):
        if not pending_absences:
            self.removal_recheck_at = None
            self.removal_rechecks = 0
            self.removal_recheck_limit = 0
            return
        # One direct link can be verified per new version after building the first absence series.
        self.removal_recheck_limit = max(self.removal_recheck_limit,
                                         self.profile.removal_observations - 2 + pending_absences)
        if (self.profile.overview is not None and fresh_overview and self.removal_recheck_at is None
                and self.removal_rechecks < self.removal_recheck_limit):
            self.removal_recheck_at = time.monotonic() + ROAD_EVENT_RECHECK_SECONDS

    def decode_overview(self, overview):
        if not overview.available:
            return overview, None
        try:
            image = self.timings.measure("decode", decode_image, overview.png)
            box = overview.camera["capture_box_css"]
            for pixels, axis, dimension in zip(image.shape[::-1], ("x", "y"), ("width", "height")):
                start, length = box[axis], box[dimension]
                # The screenshot can enclose both fractional edges in whole CSS pixels.
                enclosed = math.ceil(start + length) - math.floor(start)
                if abs(pixels - length) > 1 and pixels != enclosed:
                    raise ValueError("Размер снимка не совпадает с CSS-областью карты.")
            overview.camera["region"] = dict(zip(("width", "height"), image.shape[::-1]))
            return overview, image
        except ValueError:
            self.controller.reload_required = True
            return replace(overview, available=False, source_state="error", error="InvalidImage"), None

    def verify_overview_bounds(self, overview):
        if not overview.camera.get("overview_projection_verified"):
            return False
        bounds = self.profile.overview
        view = overview.view
        box = overview.camera["capture_box_css"]
        center_x, center_y = project(view.longitude, view.latitude)
        left, top = project(bounds.west, bounds.north)
        right, bottom = project(bounds.east, bounds.south)
        scale = 2 ** (view.zoom - 15)
        return (max(center_x - left, right - center_x) * scale <= box["width"] / 2 - GRID_EDGE_X_CSS
                and max(center_y - top, bottom - center_y) * scale <= box["height"] / 2 - GRID_EDGE_Y_CSS)

    def inspect_road_event_layer(self, overview, image):
        self.road_event_layer = None
        self.road_event_generation = None
        self.road_event_batch = None
        self.road_event_required = None
        tiles = getattr(self.controller.adapter, "road_event_tiles", None)
        if image is None or tiles is None or not overview.observed_at or overview.captured_monotonic is None:
            return overview
        bounds = self.profile.overview
        if bounds is None and (window := self.profile.verified_window) is not None and window.matches(overview.camera):
            bounds = window.bounds
        zoom = overview.view.zoom
        if bounds is None or int(zoom) != zoom:
            return overview
        required = tiles_covering(bounds, int(zoom))
        self.road_event_required = required
        url = urlsplit(overview.camera["url"])
        box = overview.camera["capture_box_css"]
        layout = (self.controller.page, url.netloc, url.path, overview.view, required,
                  tuple(box[key] for key in ("x", "y", "width", "height")))
        if layout != self.road_event_layout:
            self.road_event_layout = layout
            self.last_captured_road_event_layer = None
            self.last_road_event_wakeup = None
            self.incomplete_recheck_at = None
            self.incomplete_retry_delay = ROAD_EVENT_REFRESH_SECONDS
        coverage = tiles.inspect(required)
        self.road_event_layer = {
            "state": coverage.state, "required": coverage.required, "loaded": coverage.loaded,
            "pending": coverage.pending, "failed": coverage.failed, "version": coverage.version,
        }
        if coverage.failure_reasons:
            self.road_event_layer["failure_reasons"] = dict(coverage.failure_reasons)
        if coverage.state != "complete":
            return replace(overview, data_freshness=coverage.state)
        last_change = max(coverage.finished_at, self.controller.adapter.road_event_view_changed_at)
        if overview.captured_monotonic - last_change < ROAD_EVENT_RENDER_SETTLE_SECONDS:
            self.road_event_layer["state"] = "settling"
            return replace(overview, data_freshness="loading")
        if coverage.version is None or coverage.revision is None:
            self.road_event_layer["state"] = "mixed"
            return replace(overview, data_freshness="loading")
        revision = max(coverage.revision)
        self.road_event_layer["transport_revision"] = revision
        try:
            generation = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        except ValueError:
            self.road_event_layer["state"] = "unknown_version"
            return replace(overview, data_freshness="unverified")
        if self.early_overview_refresh and self.overview_refresh_generation and generation < self.overview_refresh_generation:
            self.road_event_layer["state"] = "regressed"
            return replace(overview, data_freshness="unverified")
        age = datetime.fromisoformat(overview.observed_at) - generation
        if not timedelta() <= age <= ROAD_EVENT_MAX_AGE:
            if self.profile.overview is not None and age > ROAD_EVENT_MAX_AGE:
                if self.stale_generation is None:
                    if self.stale_recheck_at is None:
                        self.stale_recheck_at = time.monotonic()
                    self.stale_generation = generation
                else:
                    self.stale_generation = max(self.stale_generation, generation)
            self.road_event_layer["state"] = "stale"
            return replace(overview, data_freshness="stale")
        if self.stale_generation is not None:
            if generation <= self.stale_generation:
                self.road_event_layer["state"] = "stale"
                return replace(overview, data_freshness="stale")
            LOG.info("overview_freshness_recovered previous=%s current=%s",
                     self.stale_generation.isoformat(), generation.isoformat())
            self.stale_generation = None
            self.stale_recheck_at = None
            self.stale_recheck_delay = ROAD_EVENT_RECHECK_SECONDS
        if self.early_overview_refresh:
            self.watch_overview_generation(generation, age, overview.captured_monotonic)
        self.road_event_generation = generation
        observation = generation, revision
        if self.last_captured_road_event_layer is None or observation > self.last_captured_road_event_layer:
            self.last_captured_road_event_layer = observation
        self.road_event_batch = required, coverage.revision
        return replace(overview, data_freshness="confirmed")

    def road_event_batch_unchanged(self):
        if self.road_event_batch is None:
            return False
        required, revision = self.road_event_batch
        with suppress(PlaywrightError):
            return (self.controller.camera_matches(self.snapshot)
                    and self.controller.adapter.road_event_tiles.inspect(required).revision == revision)
        return False

    def absence_visible(self, event, controls, *, empty_overview=False, local_check=False, previous_hits=()):
        """Check the marker's last position against the complete city overview or a local reference."""
        view = self.snapshot.view
        box = self.snapshot.camera["capture_box_css"]
        try:
            previous = event["map_observation"]
            if previous["zoom"] != view.zoom and self.profile.overview is None:
                return False
            if previous.get("vector"):
                # The signal has an anchor, no screenshot geometry. Project
                # it only for the existing full-frame and public link checks.
                point = event["overview_point"]
                side = 2 ** view.zoom
                x = (point["longitude"] - view.longitude) * side * 256 / 360 + box["width"] / 2
                y = (fractional_row(point["latitude"], side) - fractional_row(view.latitude, side)) * 256
                y += box["height"] / 2
            else:
                center = previous["center"]
                old_x, old_y = project(center["longitude"], center["latitude"])
                new_x, new_y = project(view.longitude, view.latitude)
                scale = 2 ** (view.zoom - 15)
                old_scale = 2 ** (previous["zoom"] - 15)
                old_box, marker = previous["capture_box_css"], previous["marker_css"]
                x = (old_x - new_x + (marker["x"] - old_box["width"] / 2) / old_scale) * scale + box["width"] / 2
                y = (old_y - new_y + (marker["y"] - old_box["height"] / 2) / old_scale) * scale + box["height"] / 2
        except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
            return False
        margin = OVERVIEW_MARKER_SEPARATION_CSS
        nearby_hits = (*previous_hits, *self.candidates)
        return (margin <= x <= box["width"] - margin and margin <= y <= box["height"] - margin
                and (empty_overview
                     or (local_check and all(math.hypot(hit.x - x, hit.y - y) > ROAD_EVENT_CONTROL_RADIUS_CSS
                                             for hit in nearby_hits))
                     or any(math.hypot(control["x"] - x, control["y"] - y) <= ROAD_EVENT_CONTROL_RADIUS_CSS
                                           for control in controls))
                and all(math.hypot(hit.x - x, hit.y - y) >= margin for hit in nearby_hits))

    def confirm_removal_link(self, event, generation):
        """Corroborate visual absence through the same public link the recipient gets."""
        identifier = event["trfev"]
        parts = urlsplit(event.get("event_url") or "")
        if not is_city_traffic_page(parts) or trfev_from_url(parts.geturl()) != identifier:
            return False
        location = event.get("location")
        detail_zoom = self.profile.detail_zoom if self.profile.overview is not None and location else None
        if not location and self.profile.overview is not None:
            location = verified_overview_location(event)
        if not location:
            return False
        point = location["coordinates"]
        latitude, longitude = point["latitude"], point["longitude"]
        radius = max(100, location.get("accuracy_m") or 0)
        lat_margin = radius / 110_000
        lon_margin = lat_margin / math.cos(math.radians(latitude))
        bounds = Bounds(longitude - lon_margin, latitude - lat_margin, longitude + lon_margin, latitude + lat_margin)
        camera = Camera(latitude, longitude, max(14, int(self.snapshot.view.zoom), int(detail_zoom or 0)))
        try:
            confirmed, reason = self.read_removal_link(identifier, parts, camera, bounds, generation)
            if (reason in ("layer_incomplete", "layer_mixed") and self.profile.overview is not None
                    and self.snapshot.view.zoom < camera.zoom):
                confirmed, _ = self.read_removal_link(identifier, parts, self.snapshot.view,
                                                      self.profile.overview, generation)
            return confirmed
        finally:
            if not self.controller.adapter.blocked:
                self.restore_overview(self.snapshot)

    def read_removal_link(self, identifier, parts, camera, bounds, generation):
        required = tiles_covering(bounds, int(camera.zoom))
        if not required:
            return False, "unverified_view"
        controller = self.controller
        adapter, page = controller.adapter, controller.page
        url = parts._replace(query=urlencode({
            "ll": f"{camera.longitude:.8f},{camera.latitude:.8f}", "z": int(camera.zoom), "trfev": identifier,
        }), fragment="").geturl()
        confirmed = False
        reason = "unverified_view"
        coverage = None
        try:
            adapter.require_event_access()
            adapter.target = camera
            adapter.navigate(page, page.goto, url)
            adapter.wait_ready(page, controller.timeout_ms)
            deadline = time.monotonic() + ROAD_EVENT_LOAD_WAIT_SECONDS + ROAD_EVENT_LINK_SETTLE_SECONDS
            last_view = None
            since = None
            while time.monotonic() < deadline:
                adapter.check_access(page)
                current = urlsplit(page.url)
                current_id = trfev_from_url(page.url)
                card_visible = bool(page.locator(BALLOON).filter(visible=True).count())
                if current_id == identifier and card_visible:
                    reason = "card_open"
                    break
                coverage = adapter.road_event_tiles.inspect(required)
                view = None
                if current_id or card_visible or not is_city_traffic_page(current):
                    reason = "card_link_not_cleared"
                elif current.hostname != parts.hostname or not matches_camera(camera_from_url(page.url), camera):
                    reason = "view_changed"
                elif coverage.state != "complete":
                    reason = "layer_incomplete"
                elif coverage.version is None or coverage.revision is None:
                    reason = "layer_mixed"
                else:
                    reason = "layer_not_fresh"
                    with suppress(ValueError):
                        refreshed = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
                        checked_at = datetime.now(timezone.utc)
                        if generation <= refreshed and timedelta() <= checked_at - refreshed <= ROAD_EVENT_MAX_AGE:
                            view = current.geturl(), coverage.revision, coverage.version
                            reason = "view_unstable"
                now = time.monotonic()
                if view is None or view != last_view:
                    last_view, since = view, now
                elif now - since >= ROAD_EVENT_LINK_SETTLE_SECONDS:
                    confirmed = True
                    reason = "card_removed"
                    break
                page.wait_for_timeout(250)
        except PlaywrightError:
            reason = "browser_read_failed"
            adapter.check_access(page)
        LOG.info("marker_removal_public_link trfev=%s confirmed=%s reason=%s zoom=%g tiles=%s/%d version=%s",
                 identifier, confirmed, reason, camera.zoom, coverage.loaded if coverage is not None else None,
                 len(required), coverage.version if coverage is not None else None)
        return confirmed, reason

    def needs_identity_check(self, marker):
        # A new accident can replace an old one at the same pixel without changing the icon.
        return (self.direct_overview_reads and self.road_event_generation is not None
                and marker.generation != self.road_event_generation)

    def marker_checked_on_current_layer(self, marker):
        return (self.road_event_generation is not None and marker.generation == self.road_event_generation
                and self.road_event_batch is not None and marker.batch == self.road_event_batch)

    def cached_overview_ids(self, hits, image):
        confirmed = set()
        for hit in hits:
            marker = self.confirmed_overview_markers.get((hit.x, hit.y))
            if marker is None or (self.direct_overview_reads and not self.marker_checked_on_current_layer(marker)):
                continue
            if (fingerprint := self.overview_fingerprint(hit, hits, image, allow_close=True)) is not None:
                if self.overview_marker_matches(marker.fingerprint, fingerprint):
                    confirmed.add(marker.identifier)
        return confirmed

    @staticmethod
    def overview_attempt_position(snapshot, x, y):
        view = snapshot.view
        box = snapshot.camera["capture_box_css"]
        center_x, center_y = project(view.longitude, view.latitude)
        scale = 2 ** (view.zoom - 15)
        return center_x * scale + x - box["width"] / 2, center_y * scale + y - box["height"] / 2

    def invalidate_absent_overview_attempts(self, identifiers):
        attempts = self.overview_recent_attempts
        # Keep the attempt in order so an exact lookup cannot reuse an older confirmation.
        self.overview_recent_attempts = deque(
            ((*attempt[:-1], None) if attempt[-1] in identifiers else attempt for attempt in attempts),
            maxlen=attempts.maxlen,
        )

    def remembered_overview_attempt(self, position, fingerprint, now, *, exact_confirmed=False):
        # While an open card is being cleared, the preceding snapshot can be
        # unavailable even though its queue survives. It has no camera to project.
        if (not self.overview_recent_attempts or fingerprint is None or self.snapshot is None
                or not self.snapshot.available or not self.snapshot.camera or self.snapshot.view is None):
            return None
        x, y = self.overview_attempt_position(self.snapshot, *position)
        oldest = now - ROAD_EVENT_MAX_AGE.total_seconds()
        for then, zoom, old_x, old_y, old_fingerprint, identifier in reversed(self.overview_recent_attempts):
            if then < oldest:
                break
            if zoom != self.snapshot.view.zoom:
                continue
            offset = math.hypot(x - old_x, y - old_y)
            if exact_confirmed:
                if offset < OVERVIEW_RESERVATION_POSITION_EPSILON_CSS:
                    # The latest attempt can invalidate an older confirmation at this position.
                    return then if identifier and old_fingerprint == fingerprint else None
            elif offset < OVERVIEW_RESERVATION_POSITION_EPSILON_CSS:
                # Missing or invalidated IDs must not inherit an older successful read.
                return then if identifier and self.overview_marker_matches(old_fingerprint, fingerprint) else None
            elif identifier and offset <= 1 and self.overview_marker_matches(old_fingerprint, fingerprint):
                return then
        return None

    def overview_repaint_order_hints(self, hits, partial):
        batch = self.road_event_batch
        captured = self.snapshot.captured_monotonic
        pending = self.overview_repaint_order
        if pending is not None and pending[0] != batch:
            self.overview_repaint_order = pending = None
        if batch is None or captured is None:
            return set()
        if not hits and not partial:
            if pending is None:
                # Chrome can paint the icons after one complete but empty frame.
                # Keep only exact pixel hints for the queue, separate from current ID evidence.
                hints = {position: marker.fingerprint for position, marker in self.confirmed_overview_markers.items()
                         if marker.batch is not None and not marker.fingerprint[3]}
                if hints:
                    self.overview_repaint_order = batch, captured, hints
            elif captured - pending[1] >= self.profile.frame_interval_ms / 1000:
                self.overview_repaint_order = None
            return set()
        if pending is None:
            return set()
        _, first_empty, hints = pending
        restored = {position for position, fingerprint in hints.items()
                    if self.overview_fingerprints.get(position) == fingerprint}
        hints = {position: fingerprint for position, fingerprint in hints.items()
                 if position in restored or (partial and self.overview_card_covers(position, max(fingerprint[:2]) / 2 + 5))}
        self.overview_repaint_order = (batch, first_empty, hints) if hints else None
        return restored

    def select_candidates(self, hits, image, retry_details, *, force_reobserve=False, limit_detail_rechecks=False,
                          paced=False, reuse_batch=False, startup_positions=()):
        if self.profile.overview is None:
            return hits
        self.paced_selection = paced
        self.overview_fingerprints.clear()
        observed = {}
        selected = []
        required_rechecks = []
        due_for_recheck = []
        due_for_details = []
        sightings = {}
        changed_positions = set()
        priority_hints = {}
        now = time.monotonic()
        interval = self.profile.min_interval_ms / 1000
        partial = self.overview_card_box is not None
        tile_hits = set()
        if self.tile_detection is not None and self.road_event_batch and not partial:
            tile_hits = self.tile_detection.views["city"].match(
                self.snapshot, hits, version=self.road_event_layer["version"], revisions=self.road_event_batch[1])
        if paced:
            self.overview_pending_order = {
                pos: item for pos, item in self.overview_pending_order.items()
                if now - item[2] <= OVERVIEW_MARKER_RECHECK_SECONDS and item[3] == self.overview_layout
            }
        for hit in hits:
            if (self.overview_filter is not None
                    and not self.overview_filter(self.overview_focus_hint(self.snapshot, hit.x, hit.y))):
                self.outside_candidates += 1
                continue
            position = hit.x, hit.y
            fingerprint = self.overview_fingerprint(hit, hits, image, allow_close=paced)
            marker = self.confirmed_overview_markers.get(position)
            if fingerprint is not None:
                self.overview_fingerprints[position] = fingerprint
                if marker is not None and self.overview_marker_matches(marker.fingerprint, fingerprint):
                    observed[position] = marker
                    self.overview_pending_order.pop(position, None)
                    if force_reobserve and not (reuse_batch and marker.batch == self.road_event_batch):
                        required_rechecks.append((marker.checked_at, hit))
                        continue
                    needs_details = retry_details is not None and retry_details(marker.identifier)
                    if needs_details and not limit_detail_rechecks:
                        required_rechecks.append((marker.checked_at, hit))
                        continue
                    if needs_details:
                        due_for_details.append((marker.checked_at, position, hit))
                    elif self.needs_identity_check(marker) or now - marker.checked_at >= OVERVIEW_MARKER_RECHECK_SECONDS:
                        due_for_recheck.append((marker.checked_at, position, hit))
                    continue
            selected.append(hit)
            if paced and marker is not None:
                # This known position needs its first read with the newly visible fingerprint.
                self.overview_attempt_times.pop(position, None)
                changed_positions.add(position)
            if paced and fingerprint is not None and self.snapshot.observed_at:
                previous = self.overview_candidate_sightings.get(position)
                same_sighting = previous and self.overview_marker_matches(previous[0], fingerprint)
                if previous and not same_sighting:
                    self.overview_attempt_times.pop(position, None)
                    changed_positions.add(position)
                since = previous[1] if same_sighting else self.snapshot.observed_at
                sightings[position] = fingerprint, since, self.road_event_batch
                if position not in self.overview_attempt_times:
                    # A reload can leave an old, previously clicked icon on screen
                    # longer than a genuine arrival. Keep its click in the ordering
                    # history even after one action interval, without reusing its ID.
                    attempted = self.remembered_overview_attempt(position, fingerprint, now)
                    if attempted is not None and position not in changed_positions:
                        priority_hints[position] = attempted
                    else:
                        # Recover queue order at the same pixel after an obscured or
                        # missing frame. Only uninterrupted sightings date an ID.
                        pending = self.overview_pending_order.get(position)
                        first = now
                        if pending and self.overview_marker_matches(pending[0], fingerprint):
                            first = pending[1]
                        self.overview_pending_order[position] = fingerprint, first, now, self.overview_layout
                        priority_hints[position] = first - now
        if paced:
            repainted = self.overview_repaint_order_hints(hits, partial)
            self.unread_overview_positions = {(hit.x, hit.y) for hit in selected}
            positions = {(hit.x, hit.y) for hit in hits}
            self.overview_attempt_times = {pos: checked for pos, checked in self.overview_attempt_times.items()
                                           if pos in positions or self.overview_card_covers(pos)}
            required_rechecks.sort(key=lambda item: item[0])
        selected.extend(hit for _, hit in required_rechecks)
        first_read_waiting = paced and any((hit.x, hit.y) not in self.overview_attempt_times
                                          and priority_hints.get((hit.x, hit.y), 0) <= 0
                                          for hit in selected if (hit.x, hit.y) not in observed)
        due = due_for_details + (due_for_recheck if not selected or (paced and not first_read_waiting) else [])
        if due:
            _, position, hit = min(due, key=lambda entry: entry[0])
            selected.append(hit)
        wanted = len(selected)
        if paced:
            def last_attempt(hit):
                position = hit.x, hit.y
                marker = observed.get(position)
                fallback = marker.checked_at if marker else priority_hints.get(position, 0)
                return self.overview_attempt_times.get(position, fallback)

            def needs_first_read(hit):
                position = hit.x, hit.y
                return position not in repainted and position not in observed and position not in self.overview_attempt_times

            def read_order(hit):
                position = hit.x, hit.y
                return (not needs_first_read(hit), position not in tile_hits,
                        priority_hints.get(position, 0) > 0, position in startup_positions, last_attempt(hit))

            selected.sort(key=read_order)
            hidden = self.parked_unread_positions(now) if partial else set()
            unread_candidate = bool(hidden) or any(
                needs_first_read(hit) and not self.recently_read_for_refresh((hit.x, hit.y), now)
                for hit in selected
            )
            # A shared action can become ready while capturing or detecting pixels.
            if self.service_before_capture is not None:
                # Only change the order. The city still has to read every ID,
                # including a new card that happens to be at an old pixel.
                known_startup = bool(startup_positions and selected and not hidden and not changed_positions
                                     and all((hit.x, hit.y) in startup_positions for hit in selected))
                self.service_before_capture(first_read_waiting=unread_candidate and not known_startup,
                                            known_startup=known_startup)
            now = time.monotonic()
            ready = self.controller.adapter.action_ready(now)
            first_delivery_priority = self.first_delivery_navigation_priority(now) if ready else None
            self.park_overview_read = self.direct_overview_reads and self.road_event_batch is not None
            if partial:
                # Return to a full frame after a direct switch so occluded markers and maintenance get a turn.
                refresh_due = any(deadline is not None and deadline <= now
                                  and not self.unread_candidate_has_priority(now, deadline)
                                  for deadline in (self.overview_recheck_at(), self.removal_recheck_at))
                hold_for_refresh = (ready and self.park_overview_read and not refresh_due
                                    and not (unread_candidate or first_delivery_priority
                                             or required_rechecks or due_for_details)
                                    and self.keep_card_until_refresh(now, interval))
                can_switch = (not hold_for_refresh and not hidden
                              and self.parked_overview_card["switches"] == 0 and not refresh_due
                              and first_delivery_priority != "due")
                switch_to = []
                if ready and self.park_overview_read and can_switch:
                    refresh_available = (self.early_overview_refresh and self.overview_recheck_due(now)
                                         and self.overview_reload_ready(now))
                    for hit in selected:
                        if first_delivery_priority and not needs_first_read(hit):
                            continue
                        if refresh_available and self.recently_read_for_refresh((hit.x, hit.y), now):
                            continue
                        marker = observed.get((hit.x, hit.y))
                        if marker is not None and (marker.identifier == self.parked_overview_card["trfev"]
                                                   or not self.needs_identity_check(marker)):
                            continue
                        if self.can_switch_overview_card(self.snapshot, hit.x, hit.y):
                            switch_to.append(hit)
                            break
                selected = switch_to
                if ready and not selected and not hold_for_refresh:
                    if hidden:
                        LOG.info("overview_card_reveal_unread positions=%d", len(hidden))
                        self.unread_overview_positions.update(hidden)
                        self.clear_parked_overview_card()
                    elif not self.refresh_from_parked_overview(now):
                        self.clear_parked_overview_card()
            else:
                self.first_delivery_city_slot = (first_delivery_priority == "due" or (
                    first_delivery_priority == "waiting" and not any(map(needs_first_read, selected))
                ))
                sector_turn = (self.sector_before_city is not None
                               and self.sector_before_city(now, first_read_waiting=first_read_waiting))
                candidate = selected[0] if selected else None
                required_read = any(hit is candidate for _, hit in required_rechecks)
                presence_read = force_reobserve and reuse_batch and required_read
                # After the city reloads, a recent exact read can still order the queue.
                # It does not confirm the ID in the new frame or defer a changed position.
                waiting_since = self.background_can_take_city_slot(now, overdue_background_only=True) if ready else None
                # Dense traffic can keep the city clicking forever. Once every three
                # intervals a healthy full frame can yield one action to a backlogged
                # side window. Unread markers remain queued for the next city turn.
                overdue = bool(waiting_since and now - max(waiting_since, self.last_maintenance_city_slot) >= 3 * interval)
                can_yield = ready and not (self.first_delivery_city_slot or sector_turn)
                sector_since = self.background_can_take_city_slot(now, overdue_sector_only=True) if can_yield else None
                # When a city refresh is already due its regular grace period is over.
                # If we can nevertheless yield this action, finish a prepared first
                # Telegram delivery before spending it on sector maintenance.
                if sector_since and self.first_delivery_before_city and self.first_delivery_before_city(now) == "due":
                    self.first_delivery_city_slot = True
                    can_yield = False
                    sector_since = None
                repeat_candidate = candidate is None or self.recently_read_for_refresh((candidate.x, candidate.y), now)
                self.sector_recovery_city_slot = bool(
                    sector_since and not first_read_waiting and (repeat_candidate or now - sector_since >= 6 * interval)
                    and now - self.last_maintenance_city_slot >= interval
                    and any(identifier and at > self.last_maintenance_city_slot
                            and (not unread_candidate or at >= sector_since) and now - at <= 6 * interval
                            for at, _, _, _, _, identifier in self.overview_recent_attempts)
                )
                self.maintenance_city_slot = self.sector_recovery_city_slot or (
                    can_yield and bool(waiting_since)
                    and ((overdue and not first_read_waiting and not changed_positions)
                         or (not required_rechecks and (not force_reobserve or not selected)
                                     and all(position not in changed_positions and self.recently_read_for_refresh(position, now)
                                             for position in ((hit.x, hit.y) for hit in selected))))
                )
                # The interval may end between capture_overview and this
                # detector pass. Reserve the next action for overdue repair
                # instead of repeatedly consuming it on an incomplete batch.
                refresh_turn = (ready and self.incomplete_recheck_at is not None
                                and self.early_overview_refresh and now >= self.incomplete_recheck_at)
                if (not refresh_turn and ready and not sector_turn and not self.maintenance_city_slot
                        and not first_read_waiting and self.park_overview_read
                        and len(selected) == 1
                        and not (self.sector_has_priority is not None and self.sector_has_priority(now))):
                    position = candidate.x, candidate.y
                    marker = observed.get(position)
                    mandatory_read = (force_reobserve and not (reuse_batch and marker is not None)
                                      or required_read
                                      or any(hit is candidate for _, _, hit in due_for_details))
                    if not mandatory_read:
                        refresh_turn = self.reserve_nearby_overview_refresh(position, marker, now, interval)
                # Recheck the reservation on the new frame. A first read wins even if
                # a remembered point was only a sorting hint after the last reload.
                self.background_city_slot = (ready and not (self.first_delivery_city_slot or sector_turn
                                                            or self.maintenance_city_slot or refresh_turn
                                                            or presence_read)
                                             and not first_read_waiting
                                             and (wanted > 0 or self.background_city_slot)
                                             and self.background_can_take_city_slot(now))
                selected = selected[:1] if ready and not (self.first_delivery_city_slot or sector_turn or refresh_turn
                                                         or self.maintenance_city_slot
                                                         or self.background_city_slot) else []
                if selected and any(hit is selected[0] for _, _, hit in due_for_details):
                    self.park_overview_read = False
            if (selected and last_attempt(selected[0]) <= 0 and wanted > 1
                    and (selected[0].x, selected[0].y) not in repainted):
                LOG.info("overview_new_marker_first candidates_waiting=%d", wanted - 1)
            if selected and needs_first_read(selected[0]) and (selected[0].x, selected[0].y) in tile_hits:
                LOG.info("overview_tile_first_read position=%d:%d candidates_waiting=%d",
                         selected[0].x, selected[0].y, wanted - 1)
        for hit in selected:
            position = hit.x, hit.y
            previous = observed.pop(position, None)
            if previous is not None and self.needs_identity_check(previous):
                LOG.info("overview_marker_recheck_generation previous_id=%s version=%s", previous.identifier,
                         self.road_event_generation.isoformat())
        self.cached_candidates = len(observed)
        if partial:
            batch = self.road_event_batch
            observed = {pos: marker for pos, marker in self.confirmed_overview_markers.items()
                        if batch is not None and marker.batch == batch and self.overview_card_covers(pos)} | observed
            sightings = {pos: sighting for pos, sighting in self.overview_candidate_sightings.items()
                         if batch is not None and sighting[2] == batch and self.overview_card_covers(pos)} | sightings
        self.overview_candidate_sightings = sightings
        self.confirmed_overview_markers = observed
        self.deferred_candidates = wanted - len(selected)
        self.selected_candidates = len(selected)
        return selected

    @staticmethod
    def overview_marker_matches(previous, current):
        if previous[:2] != current[:2]:
            return False
        if previous[2] == current[2]:
            return True
        if previous[3] or current[3]:
            return False
        old = np.frombuffer(previous[2], dtype=np.uint8).astype(np.int16)
        new = np.frombuffer(current[2], dtype=np.uint8).astype(np.int16)
        difference = np.abs(old - new)
        return difference.mean() <= 0.5 and np.count_nonzero(difference > 2) <= difference.size * 0.05

    @staticmethod
    def overview_fingerprint(hit, hits, image, *, allow_close=False):
        close = any(other is not hit and math.hypot(hit.x - other.x, hit.y - other.y) < OVERVIEW_MARKER_SEPARATION_CSS
                    for other in hits)
        if close and not allow_close:
            return None
        width, height = hit.width or 18, hit.height or 18
        left, top = hit.x - width // 2, hit.y - height // 2
        patch = image[max(0, top):top + height, max(0, left):left + width]
        if patch.shape[:2] != (height, width):
            return None
        return width, height, patch.tobytes(), close

    def frames(self):
        self.timings.reset()
        self.candidates = []
        self.rejected = self.detail_checks = 0
        self.cached_candidates = 0
        self.deferred_candidates = 0
        self.selected_candidates = None
        self.paced_selection = False
        self.park_overview_read = False
        self.first_delivery_city_slot = False
        self.background_city_slot = False
        self.maintenance_city_slot = False
        self.sector_recovery_city_slot = False
        self.outside_candidates = 0
        self.area_id, camera = next(self.areas) if self.areas is not None else ("pilot", self.profile.camera)
        if self.tile_detection is not None:
            self.tile_detection.poll()
            if self.tile_priority_pending():
                self.road_event_wakeup = True
        if self.service_before_capture is not None:
            now = time.monotonic()
            self.service_before_capture(first_read_waiting=bool(self.parked_unread_positions(now)) or any(
                position not in self.overview_attempt_times and not self.recently_read_for_refresh(position, now)
                for position in self.unread_overview_positions
            ))
        overview, image = self.decode_overview(self.capture_overview(camera, self.snapshot))
        if image is not None and self.areas is None and self.profile.grid is not None:
            self.grid_size = width, height = image.shape[::-1]
            effective_size = width - 2 * GRID_EDGE_X_CSS, height - 2 * GRID_EDGE_Y_CSS
            if min(effective_size) <= 0:
                image = None
                overview = replace(overview, available=False, source_state="error", error="GridGeometryUnavailable")
            else:
                grid = coverage_plan(self.profile.grid, camera.zoom, self.profile.overlap, effective_size)
                self.coverage_ids = {cell["area_id"] for cell in grid}
                self.areas = cycle((cell["area_id"], Camera(**cell["center"], zoom=camera.zoom)) for cell in grid)
                self.area_id, camera = next(self.areas)
                if not matches_camera(overview.view, camera):
                    overview, image = self.decode_overview(self.capture_overview(camera, overview))
                LOG.info("grid_plan cells=%d zoom=%g viewport=%sx%s effective=%sx%s", len(grid), camera.zoom,
                         width, height, *effective_size)
        if image is not None and self.areas is not None and image.shape[::-1] != self.grid_size:
            image = None
            self.areas = None
            self.coverage_ids.clear()
            overview = replace(overview, available=False, source_state="error", error="GridGeometryChanged")
        if image is not None and self.profile.overview is not None:
            if self.verify_overview_bounds(overview):
                bounds = self.profile.overview
                height, width = image.shape
                self.area_id = (f"overview:{camera.latitude:.8f}:{camera.longitude:.8f}:z{camera.zoom:g}"
                                f":{width}x{height}:{bounds.west:g},{bounds.south:g},{bounds.east:g},{bounds.north:g}")
                if self.coverage_ids != {self.area_id}:
                    LOG.info("overview_bounds_verified zoom=%g viewport=%sx%s", camera.zoom, width, height)
                self.coverage_ids = {self.area_id}
            else:
                self.coverage_ids.clear()
                image = None
                overview = replace(overview, available=False, source_state="error", error="OverviewBoundsUnverified")
        if image is not None and self.profile.grid is None and self.profile.overview is None:
            height, width = image.shape
            self.area_id = f"pilot:{camera.latitude:.8f}:{camera.longitude:.8f}:z{camera.zoom:g}:{width}x{height}"
            self.coverage_ids = {self.area_id}
        if self.profile.overview is not None:
            layout = None
            if image is not None:
                box = overview.camera["capture_box_css"]
                url = urlsplit(overview.camera["url"])
                layout = (self.controller.page, url.netloc, url.path, overview.view,
                          tuple(box[key] for key in ("x", "y", "width", "height")))
            if layout != self.overview_layout and (layout is not None or self.parked_overview_card is None):
                self.confirmed_overview_markers.clear()
                self.overview_attempt_times.clear()
                self.overview_repaint_order = None
                self.overview_candidate_sightings.clear()
                self.unread_overview_positions.clear()
                self.overview_layout = layout
        overview = self.inspect_road_event_layer(overview, image)
        self.watch_incomplete_overview(overview)
        self.snapshot = overview
        # A capture can wait for a layer. Drain completed transfers before
        # the next detector pass, card click or maintenance navigation.
        if self.tile_detection is not None and self.tile_detection.has_images():
            self.tile_detection.poll()

        def read_card(x, y, before_close=None):
            position = x, y
            previous_reply = self.parked_overview_card if self.overview_card_box is not None else None
            keep_open = (lambda: self.controller.camera_matches(overview)) if self.park_overview_read else None
            fingerprint = self.overview_fingerprints.get(position)
            anchor = None
            confirmed_id = None
            try:
                if self.paced_selection:
                    self.last_city_attempt = self.overview_attempt_times[position] = time.monotonic()
                    if self.tile_detection is not None:
                        self.tile_detection.views["city"].mark_used(position)
                    self.overview_pending_order.pop(position, None)
                    self.overview_refresh_reservation = None
                    if fingerprint is not None and overview.camera.get("overview_projection_verified"):
                        anchor = self.overview_attempt_position(overview, x, y)
                reply = self.timings.measure("card", lambda: self.read_overview(
                    overview, x, y, before_close, keep_open=keep_open, previous_reply=previous_reply,
                    defer_failed_close=self.park_overview_read,
                ))
                if reply.get("kept_open") or reply.get("cleanup_pending"):
                    switches = 0 if previous_reply is None else previous_reply["switches"] + 1
                    if previous_reply is None:
                        clean_overview = {"url": overview.camera["url"], "batch": self.road_event_batch,
                                          "captured_at": overview.captured_monotonic, "unread_sightings": {}}
                    else:
                        clean_overview = previous_reply["clean_overview"]
                    if clean_overview["batch"] == self.road_event_batch:
                        # The current sightings carry still-occluded positions and newly
                        # visible pixels. Never renew the lifetime of the last clean view.
                        clean_overview["unread_sightings"] = {
                            pos: sighting for pos, sighting in self.overview_candidate_sightings.items()
                            if pos not in self.overview_attempt_times and sighting[2] == self.road_event_batch
                        }
                    self.parked_overview_card = {**reply, "overview": overview,
                                                 "position": position, "page": self.controller.page,
                                                 "switches": switches, "clean_overview": clean_overview}
                else:
                    self.parked_overview_card = None
                if previous_reply is not None:
                    if reply["status"] == "ok" and not reply.get("view_invalidated"):
                        LOG.info("overview_card_direct_switch_confirmed")
                    else:
                        self.deferred_candidates += 1
                        LOG.info("overview_card_direct_switch_deferred")
                self.rejected += reply["status"] == "not_accident"
                if (fingerprint is not None and reply["status"] == "ok" and reply["trfev"]
                        and not reply.get("view_invalidated") and not reply.get("halt_after_record")):
                    batch = self.road_event_batch if self.road_event_batch_unchanged() else None
                    # A valid card can outlive the pixels used to locate it.
                    # Only the same tile batch ties its ID to this saved fingerprint.
                    if batch is not None:
                        confirmed_id = reply["trfev"]
                    self.confirmed_overview_markers[position] = ConfirmedOverviewMarker(
                        fingerprint, reply["trfev"], time.monotonic(), batch,
                        self.road_event_generation if batch is not None else None,
                    )
                return reply
            except PlaywrightError:
                self.controller.reload_required = True
                if previous_reply is not None:
                    LOG.info("overview_card_direct_switch_deferred")
                return CARD_ERROR
            finally:
                if anchor is not None:
                    self.overview_recent_attempts.append((self.last_city_attempt, overview.view.zoom, *anchor,
                                                          fingerprint, confirmed_id))

        def locate(x, y):
            return self.timings.measure("location", self.locate, overview, x, y)

        def lookup(event, x, y):
            return self.timings.measure("marker_location", self.lookup_location, overview, event, x, y)

        def overview_preview(hit):
            if self.overview_card_box is not None or overview.data_freshness != "confirmed" or overview.png is None:
                return None
            return encode_map_preview(overview.png, hit)

        use_lookup = (self.profile.lookup_marker_location or self.profile.attach_map_preview
                      or self.profile.center_marker_location)
        yield Frame(self.area_id, self.name, image, read_card, locate, observation={
            "observed_at": self.snapshot.observed_at, "area_id": self.area_id, "origin": "live",
            "data_freshness": self.snapshot.data_freshness,
            "road_event_generation": self.road_event_generation.isoformat() if self.road_event_generation else None,
        }, lookup_location=lookup if use_lookup else None, capture_map_preview=self.profile.attach_map_preview,
            read_confirmed_card=read_card if self.profile.overview is not None and self.profile.attach_map_preview else None,
            overview_preview=overview_preview if self.profile.overview is not None and self.profile.attach_map_preview else None)

    def probe_overview_cards(self, detector):
        frame = next(self.frames())
        # A newly opened view can still be settling after the projection check.
        for _ in range(3):
            if self.snapshot.data_freshness not in ("loading", "partial"):
                break
            self.wait_between_views(self.profile.frame_interval_ms / 1000, None)
            frame = next(self.frames())
        overview = self.snapshot
        generation = self.road_event_generation
        result = {"candidates": 0, "freshness": overview.data_freshness, "passive_ids": 0,
                  "passive_verified": False, "direct_transition_verified": False,
                  "observed_at": overview.observed_at, "layer_version": generation.isoformat() if generation else None}
        if frame.image is None or overview.data_freshness != "confirmed":
            return {**result, "status": "fresh_overview_unavailable"}
        hits = detector(frame.image)
        result["candidates"] = len(hits)
        if not hits:
            return {**result, "status": "waiting_for_two_markers"}
        controller = self.controller
        adapter = controller.adapter
        page = controller.page
        region = controller.region
        box = overview.camera["capture_box_css"]

        def surface_at(hit):
            point = click_point(box, page.viewport_size, hit.x, hit.y)
            return region.evaluate("""(map, point) => {
                const element = document.elementFromPoint(...point);
                if (!map.contains(element)) return {canvas: false, href: null};
                const link = element.closest('a[href]');
                return {canvas: !!element.closest('canvas'), href: map.contains(link) ? link.href : null};
            }""", point)

        def visible_identifier(surface):
            href = surface["href"]
            return trfev_from_url(href) if href and is_city_traffic_page(urlsplit(href)) else None

        adapter.check_access(page)
        if trfev_from_url(page.url) or not controller.camera_matches(overview):
            return {**result, "status": "view_changed"}
        if len(hits) == 1:
            hit = hits[0]
            surface = surface_at(hit)
            public_id = visible_identifier(surface)
            result.update(passive_ids=int(public_id is not None), marker_on_canvas=surface["canvas"],
                          status="single_card_not_confirmed")

            def compare_single(card):
                if not controller.camera_matches(overview) or not self.road_event_batch_unchanged():
                    result["status"] = "view_changed"
                elif public_id is None:
                    result["status"] = "single_marker_no_public_id"
                elif public_id != card["trfev"]:
                    result["status"] = "single_marker_public_id_mismatch"
                else:
                    result.update(passive_verified=True, status="single_marker_public_id_verified")

            if not self.road_event_batch_unchanged():
                return {**result, "status": "view_changed"}
            reply = controller.read_card(hit.x, hit.y, self.card_timeout_ms, snapshot=overview,
                                         before_close=compare_single)
            if restriction := reply.get("halt_after_record"):
                raise restriction
            return result

        first, second = hits[:2]
        first_id, second_id = (visible_identifier(surface_at(hit)) for hit in (first, second))
        result["passive_ids"] = int(first_id is not None) + int(second_id is not None)
        reference = controller.read_card(second.x, second.y, self.card_timeout_ms, snapshot=overview)
        if restriction := reference.get("halt_after_record"):
            raise restriction
        if reference["status"] != "ok" or reference.get("view_invalidated"):
            return {**result, "status": "reference_not_confirmed"}
        result["status"] = "first_card_not_confirmed"

        def compare(first_card):
            if first_card["trfev"] == reference["trfev"] or first_card["card"] == reference["card"]:
                result["status"] = "pair_indistinguishable"
                return
            result["passive_verified"] = first_id == first_card["trfev"] and second_id == reference["trfev"]
            if not self.can_switch_overview_card(overview, second.x, second.y):
                result["status"] = "view_changed_or_target_obscured"
                return
            reply = self.read_overview(overview, second.x, second.y, previous_reply=first_card)
            if restriction := reply.get("halt_after_record"):
                raise restriction
            result["direct_transition_verified"] = (reply["status"] == "ok" and not reply.get("view_invalidated")
                                                    and reply["trfev"] == reference["trfev"]
                                                    and reply["card"] == reference["card"])
            result["status"] = "verified" if result["direct_transition_verified"] else reply["status"]

        if not self.road_event_batch_unchanged():
            return {**result, "status": "view_changed"}
        reply = controller.read_card(first.x, first.y, self.card_timeout_ms, snapshot=overview, before_close=compare)
        if restriction := reply.get("halt_after_record"):
            raise restriction
        return result

    def can_switch_overview_card(self, overview, x, y):
        controller = self.controller
        try:
            if not (controller.camera_matches(overview) and self.road_event_batch_unchanged()):
                return False
            box = overview.camera["capture_box_css"]
            if controller.region.bounding_box(timeout=self.card_timeout_ms) != box:
                return False
            point = click_point(box, controller.page.viewport_size, x, y)
            return controller.adapter.map_canvas_at(controller.region, point)
        except SourceHalted:
            raise
        except (PlaywrightError, ValueError):
            return False

    def read_overview(self, overview, x, y, before_close=None, *, keep_open=None, previous_reply=None,
                      defer_failed_close=False):
        if not self.controller.camera_matches(overview):
            return {**CARD_ERROR, "cleanup_pending": True} if previous_reply is not None else CARD_ERROR
        map_observation = {
            "marker_css": {"x": x, "y": y},
            "center": overview.camera["center"], "zoom": overview.camera["zoom"],
            "capture_box_css": overview.camera["capture_box_css"],
        }

        def add_overview_point(reply):
            if overview.camera.get("overview_projection_verified"):
                reply["overview_point"] = asdict(self.overview_focus_hint(overview, x, y))
                if sighting := self.overview_candidate_sightings.get((x, y)):
                    reply["first_candidate_at"] = sighting[1]

        def confirm(reply):
            if (self.controller.camera_matches(overview)
                    and (previous_reply is None or self.road_event_batch_unchanged())
                    and trfev_from_url(self.controller.page.url) == reply["trfev"]):
                reply["map_observation"] = map_observation
                add_overview_point(reply)
                before_close(reply)

        options = {"before_close": confirm} if before_close is not None else {}
        if defer_failed_close:
            options["defer_failed_close"] = True
        reply = self.controller.read_card(x, y, self.card_timeout_ms, snapshot=overview,
                                          keep_open=keep_open, previous_reply=previous_reply, **options)
        if reply["status"] == "card_error":
            # A late DOM response from this click must not be reused for the next candidate.
            self.controller.reload_required = True
            return reply
        if reply["status"] == "ok":
            reply["map_observation"] = map_observation
        try:
            same_view = (not reply.get("view_invalidated") and self.controller.camera_matches(overview)
                         and (previous_reply is None or self.road_event_batch_unchanged()))
        except (SourceHalted, PlaywrightError) as error:
            if reply["status"] != "ok":
                raise
            same_view = False
            if isinstance(error, SourceHalted):
                reply["halt_after_record"] = error
        if not same_view:
            # The verified card is still evidence, but the old view no longer supports a location estimate.
            self.controller.reload_required = True
            if reply["status"] != "ok":
                return {**CARD_ERROR, "cleanup_pending": True} if defer_failed_close else CARD_ERROR
            return {**reply, "view_invalidated": True, "verified_window_bounds": None}
        if reply["status"] == "ok":
            add_overview_point(reply)
        if (reply["status"] != "ok" or self.profile.attach_map_preview or self.detail_detector is None
                or self.profile.detail_zoom is None
                or reply["card"].get("coordinates")):
            return reply
        point = self.locate(overview, x, y)
        if point is None:
            return reply
        self.detail_checks += 1
        try:
            detailed = self.timings.measure("detail", self.read_detail, overview, point, reply)
        except (SourceHalted, PlaywrightError) as error:
            self.controller.reload_required = True
            if isinstance(error, SourceHalted):
                reply["halt_after_record"] = error
            return reply
        detailed["map_observation"] = reply["map_observation"]
        if "overview_point" in reply:
            detailed["overview_point"] = reply["overview_point"]
        return detailed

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
                    reply = self.controller.read_card(hits[0].x, hits[0].y, self.card_timeout_ms, snapshot=detail)
                    halt_after_record = reply.get("halt_after_record")
                    if (reply["status"] == "ok" and reply["trfev"] == original["trfev"]
                            and (halt_after_record is not None or self.controller.camera_matches(detail))):
                        improved = {**reply, "card": original["card"] | {
                            key: value for key, value in reply["card"].items() if value is not None
                        }}
                    if halt_after_record is not None:
                        return {**improved, "halt_after_record": halt_after_record}
        except SourceHalted:
            raise
        except (PlaywrightError, ValueError):
            pass
        self.restore_overview(overview)
        return improved
