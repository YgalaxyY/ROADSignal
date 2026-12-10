"""Keep the verified northern Krasnodar view warm in the shared map browser."""

import logging
import math
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlencode, urlsplit

import cv2 as cv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import SourceHalted
from experiments.traffic_canvas.coverage import project, unproject
from experiments.traffic_canvas.probe import decode_image, trfev_from_url

from .browser import ViewSnapshot
from .detail_preview import BackgroundMapPage, matches_css_box, matches_dpr
from .live_profile import REGIONAL_MAP_HOST, is_krasnodar_traffic_page
from .road_event_tiles import tiles_covering
from .yandex import (GRID_EDGE_X_CSS, GRID_EDGE_Y_CSS, ROAD_EVENT_MAX_AGE,
                     ROAD_EVENT_REFRESH_SECONDS, ROAD_EVENT_RENDER_SETTLE_SECONDS, camera_from_url, matches_camera)


LOG = logging.getLogger(__name__)
VIEWPORT = {"width": 1280, "height": 900}
MAP_SIZE = (860, 900)
MAP_BOX = {"x": VIEWPORT["width"] - MAP_SIZE[0], "y": 0, "width": MAP_SIZE[0], "height": MAP_SIZE[1]}
VERIFIED_CENTER = (45.1345, 39.0)
DETECTION_PAD_CSS = 32
READY_SECONDS = 35
RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 180
HEARTBEAT_SECONDS = 30
IO_BUDGET_MS = 600

_GEOMETRY = """(map, selectors) => {
    const visible = el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
    };
    const matches = selector => [...document.querySelectorAll(selector)].filter(visible);
    if (matches(selectors.map).length !== 1) return {issue: 'map_count'};
    if (matches(selectors.ready).length !== 1) return {issue: 'app_loading_' + document.visibilityState};
    const controls = matches('[role="checkbox"][aria-checked="true"]').filter(el =>
        /^(Дорожные события|Road events|Traffic alerts|Yol uyarıları)$/i.test(el.textContent.trim()));
    if (controls.length !== 1) return {issue: 'road_events_control_' + controls.length};
    const flat = matches(selectors.flat).length === 1;
    if (!flat && matches('.map-tilt-rotate-control__tilt').length) return {issue: 'visible_tilt_control'};
    const box = map.getBoundingClientRect();
    if (box.left < -0.5 || box.top < -0.5 || box.right > innerWidth + 0.5 || box.bottom > innerHeight + 0.5)
        return {issue: 'map_clipped_' + [box.left, box.top, box.width, box.height, innerWidth, innerHeight,
                                        scrollX, scrollY].map(Math.round).join('_')};
    return {box: {x: box.x, y: box.y, width: box.width, height: box.height},
            viewport: {width: innerWidth, height: innerHeight}, dpr: devicePixelRatio, flat};
}"""


@dataclass(frozen=True)
class SectorFrame:
    page: object
    region: object
    snapshot: ViewSnapshot
    batch: tuple
    hits: tuple


class SectorWatch:
    def __init__(self, source, profile):
        if (profile.camera.zoom != 15 or profile.overview is None
                or (profile.camera.latitude, profile.camera.longitude) != VERIFIED_CENTER
                or urlsplit(profile.url).hostname != REGIONAL_MAP_HOST
                or profile.map_selector != source.profile.map_selector):
            raise ValueError("Северный сектор требует проверенный профиль карты z15.")
        self.source = source
        self.profile = profile
        self.background = BackgroundMapPage(source.controller, slot="sector")
        self.adapter = self.background.adapter
        self.detector = profile.overview_detector_config.detector([decode_image(profile.template.read_bytes())])
        self.required = tiles_covering(profile.overview, 15)
        self.center = project(profile.camera.longitude, profile.camera.latitude)
        bounds = profile.overview
        left, top = project(bounds.west, bounds.north)
        right, bottom = project(bounds.east, bounds.south)
        self.projected_bounds = left, top, right, bottom
        self.interval = profile.frame_interval_ms / 1000
        self.next_at = 0.0
        self.started_at = self.navigated_at = self.last_frame_at = None
        self.version = self.unavailable_since = None
        self.latest_city_generation = None
        self.refresh_version = None
        self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        self.refresh_requested_at = None
        self.retry_seconds = RETRY_SECONDS
        self.frames = 0
        self.last_log_at = self.last_log_batch = None
        self.last_log_frames = 0
        self.longest_gap = 0.0
        self.last_wait_log = None
        self.window_issue = None

    def close(self):
        self.background.close()
        self.started_at = self.navigated_at = self.unavailable_since = None
        self.refresh_version = None
        self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        self.refresh_requested_at = None

    def navigation_wait_since(self, now):
        page = self.background.page
        if page is None:
            return self.started_at
        if page.is_closed():
            return None
        if self.navigated_at is None:
            return self.started_at
        first_mismatch = self.behind_city and self.refresh_version is None
        if (first_mismatch or now - self.navigated_at >= self.refresh_delay) and not trfev_from_url(page.url):
            return self.refresh_requested_at
        return None

    def _retry(self, reason):
        LOG.info("sector_north_unavailable reason=%s retry_s=%d", reason, self.retry_seconds)
        self.close()
        self.next_at = monotonic() + self.retry_seconds
        self.retry_seconds = min(self.retry_seconds * 2, MAX_RETRY_SECONDS)

    @property
    def behind_city(self):
        return (self.navigated_at is not None and self.version is not None and self.latest_city_generation is not None
                and self.latest_city_generation.strftime("%Y.%m.%d.%H.%M.%S") > self.version)

    def tick(self, *, allow_action, allow_frame, stop_event=None, refresh_only=False):
        """Advance at most one setup, navigation or capture step during a healthy city cycle."""
        try:
            self.adapter.check_halted()
            if stop_event is not None and stop_event.is_set():
                self.close()
                return None
            if refresh_only:
                # The last sector observation requested this reload. Revalidate it
                # before changing its page; the layer may have advanced naturally.
                page = self.background.page
                now = monotonic()
                if (not self.behind_city or self.navigation_wait_since(now) is None
                        or not self.adapter.action_ready(now) or self._geometry() is None):
                    return None
                batch, generation, reason = self._batch()
                if generation is not None and generation < self.latest_city_generation and (batch or reason == "stale_version"):
                    self._request_refresh(page, generation, "behind_city", now, allow_action, stop_event)
                return None
            return self._tick(allow_action, allow_frame, stop_event)
        except SourceHalted:
            self.close()
            raise
        except (OSError, PlaywrightError, ValueError, cv.error) as error:
            if self.adapter.blocked:
                self.close()
            self.adapter.check_halted()
            self._retry(type(error).__name__)
            return None

    def _tick(self, allow_action, allow_frame, stop_event):
        now = monotonic()
        city = self.source.road_event_generation
        if city is not None and (self.latest_city_generation is None or city > self.latest_city_generation):
            self.latest_city_generation = city
        if now < self.next_at and not (allow_action and self.navigation_wait_since(now) is not None):
            return None
        page = self.background.page
        if self.started_at is None:
            self.started_at = now
        if page is None:
            if not allow_action or not self.adapter.action_ready(now) or not self.background.open():
                return None
            page = self.background.page
        if page.is_closed():
            self._retry("page_closed")
            return None
        if self.navigated_at is None:
            if allow_action and self.adapter.action_ready(now):
                self._navigate(page, stop_event)
            return None
        if not allow_frame:
            return None
        self.next_at = now + self.interval
        geometry = self._geometry()
        batch, generation, reason = self._batch()
        if geometry is None or batch is None:
            self.unavailable_since = self.unavailable_since or now
            reason = reason if geometry is not None else self.window_issue
            if self.last_wait_log is None or now - self.last_wait_log >= HEARTBEAT_SECONDS:
                age = (datetime.now(timezone.utc) - generation).total_seconds() if generation else None
                LOG.info("sector_north_wait reason=%s version=%s age_s=%s", reason, self.version, age)
                self.last_wait_log = now
            if reason == "stale_version":
                self._request_refresh(page, generation, reason, now, allow_action, stop_event)
            elif now - self.unavailable_since >= READY_SECONDS:
                self._retry(reason)
            return None
        self.unavailable_since = None
        self.version = batch[0]
        if self.refresh_version is not None and generation > self.refresh_version:
            self.refresh_version = None
            self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        if self.latest_city_generation is not None and generation < self.latest_city_generation:
            if self._request_refresh(page, generation, "behind_city", now, allow_action, stop_event):
                return None
        else:
            self.refresh_requested_at = None
        return self._capture(geometry, batch, generation, stop_event)

    def _request_refresh(self, page, generation, reason, now, allow_action, stop_event):
        if self.refresh_requested_at is None:
            self.refresh_requested_at = now
            LOG.info("sector_north_refresh_requested reason=%s version=%s city_version=%s",
                     reason, generation, self.latest_city_generation)
        if not (allow_action and self.navigation_wait_since(now) is not None
                and self.adapter.action_ready(monotonic())):
            return False
        if self.refresh_version is not None and generation <= self.refresh_version:
            self.refresh_delay = min(MAX_RETRY_SECONDS, 2 * self.refresh_delay)
        else:
            self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        self.refresh_version = generation
        LOG.info("sector_north_refresh reason=%s version=%s city_version=%s retry_not_before_s=%d",
                 reason, generation, self.latest_city_generation, self.refresh_delay)
        self.unavailable_since = None
        self.refresh_requested_at = None
        self._navigate(page, stop_event, reload=True)
        return True

    def _navigate(self, page, stop_event, *, reload=False):
        camera = self.profile.camera
        query = urlencode({"ll": f"{camera.longitude:.8f},{camera.latitude:.8f}", "z": int(camera.zoom)})
        if page.viewport_size != VIEWPORT:
            page.set_viewport_size(VIEWPORT)
        if stop_event is not None and stop_event.is_set():
            self.close()
            return
        self.navigated_at = monotonic()
        LOG.info("sector_north_navigate zoom=%s reload=%s", camera.zoom, reload)
        try:
            operation, args = (page.reload, ()) if reload else (page.goto, (f"{self.profile.url}?{query}",))
            response = self.adapter.perform_action(page, operation, *args,
                                                   wait_until="commit", timeout=IO_BUDGET_MS)
        except PlaywrightTimeout:
            self.adapter.check_halted()
            return
        self.adapter.check_halted()
        if response is not None and response.status >= 400:
            self._retry(f"http_{response.status}")

    def _geometry(self):
        page = self.background.page
        if page is None or page.is_closed() or page.url == "about:blank":
            self.window_issue = "page_loading"
            return None
        self.adapter.check_access(page)
        parts = urlsplit(page.url)
        if parts.hostname != REGIONAL_MAP_HOST or not is_krasnodar_traffic_page(parts):
            self.window_issue = "map_route"
            return None
        actual = camera_from_url(page.url)
        if not matches_camera(actual, self.profile.camera):
            self.window_issue = f"camera_{actual}"
            return None
        try:
            geometry = self.background.region.evaluate(_GEOMETRY, {
                "map": self.profile.map_selector, "ready": self.profile.ready_selector,
                "flat": self.profile.flat_selector,
            }, timeout=80)
        except PlaywrightTimeout:
            self.adapter.check_halted()
            self.window_issue = "map_dom_timeout"
            return None
        if geometry is None or "issue" in geometry:
            self.window_issue = geometry["issue"] if geometry else "map_dom_missing"
            return None
        if geometry["viewport"] != VIEWPORT or not matches_dpr(geometry["dpr"], 1):
            viewport = geometry["viewport"]
            self.window_issue = f"viewport_{viewport['width']}x{viewport['height']}_dpr_{geometry['dpr']}"
            return None
        box = geometry["box"]
        if not matches_css_box(box, MAP_BOX):
            self.window_issue = f"map_{box['x']}_{box['y']}_{box['width']}x{box['height']}"
            return None
        # Chromium may report CSS pixel 1 as 1.000000015; capture the verified integral rectangle.
        geometry["box"] = box = MAP_BOX.copy()
        geometry["dpr"] = 1
        cx, cy = self.center
        left, top, right, bottom = self.projected_bounds
        if (max(cx - left, right - cx) > box["width"] / 2 - GRID_EDGE_X_CSS
                or max(cy - top, bottom - cy) > box["height"] / 2 - GRID_EDGE_Y_CSS):
            self.window_issue = "sector_outside_frame"
            return None
        self.window_issue = None
        return geometry

    def _batch(self):
        coverage = self.adapter.sector_road_event_tiles.inspect(self.required)
        if (coverage.state != "complete" or coverage.version is None or coverage.revision is None
                or coverage.finished_at is None):
            return None, None, coverage.state
        if monotonic() - coverage.finished_at < ROAD_EVENT_RENDER_SETTLE_SECONDS:
            return None, None, "settling"
        generation = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        if (not timedelta() <= datetime.now(timezone.utc) - generation <= ROAD_EVENT_MAX_AGE
                or (self.version is not None and coverage.version < self.version)):
            return None, generation, "stale_version"
        return (coverage.version, coverage.revision), generation, None

    def _capture(self, geometry, batch, generation, stop_event):
        page, region = self.background.page, self.background.region
        if trfev_from_url(page.url):
            return None
        captured_at = monotonic()
        observed_at = datetime.now(timezone.utc).isoformat()
        png = page.screenshot(clip=geometry["box"], scale="css", timeout=IO_BUDGET_MS)
        if self._geometry() != geometry or self._batch()[0] != batch or trfev_from_url(page.url):
            return None
        if stop_event is not None and stop_event.is_set():
            return None
        image = decode_image(png)
        width, height = MAP_SIZE
        if image.shape != (height, width):
            raise ValueError("Размер кадра северного сектора отличается от проверенного окна.")
        origin_x, origin_y = self.center[0] - width / 2, self.center[1] - height / 2
        area_left, area_top, area_right, area_bottom = self.projected_bounds
        left = max(0, math.floor(area_left - origin_x) - DETECTION_PAD_CSS)
        top = max(0, math.floor(area_top - origin_y) - DETECTION_PAD_CSS)
        right = min(width, math.ceil(area_right - origin_x) + DETECTION_PAD_CSS)
        bottom = min(height, math.ceil(area_bottom - origin_y) + DETECTION_PAD_CSS)
        hits = tuple(replace(hit, x=hit.x + left, y=hit.y + top) for hit in self.detector(image[top:bottom, left:right])
                     if self.profile.overview.contains(unproject(origin_x + hit.x + left, origin_y + hit.y + top)))
        self.adapter.check_halted()
        if stop_event is not None and stop_event.is_set():
            return None
        camera = self.profile.camera
        state = {"url": page.url, "center": {"latitude": camera.latitude, "longitude": camera.longitude},
                 "zoom": camera.zoom, "capture_box_css": geometry["box"], "viewport": geometry["viewport"],
                 "device_pixel_ratio": geometry["dpr"], "flat": geometry["flat"], "layer_enabled": True,
                 "application_ready": True, "overview_projection_verified": True,
                 "sector_bounds": asdict(self.profile.overview)}
        snapshot = ViewSnapshot(True, state, camera, png, observed_at=observed_at, source_state="ready",
                                application_ready=True, data_freshness="confirmed", captured_monotonic=captured_at)
        self.source.note_sector_generation(generation)
        age = (datetime.fromisoformat(observed_at) - generation).total_seconds()
        self._record_frame(captured_at, batch, len(hits), age)
        return SectorFrame(page, region, snapshot, batch, hits)

    def _record_frame(self, captured_at, batch, count, age):
        gap = None if self.last_frame_at is None else captured_at - self.last_frame_at
        if gap is not None:
            self.longest_gap = max(self.longest_gap, gap)
        self.last_frame_at = captured_at
        self.frames += 1
        self.retry_seconds = RETRY_SECONDS
        if (self.last_log_at is not None and batch == self.last_log_batch
                and captured_at - self.last_log_at < HEARTBEAT_SECONDS):
            return
        LOG.info("sector_north_frame frames=%d delta_frames=%d zoom=15 tiles=%d version=%s revision=%d "
                 "candidates=%d age_s=%.3f gap_s=%s max_gap_s=%.3f", self.frames, self.frames - self.last_log_frames,
                 len(self.required), batch[0], max(batch[1]), count,
                 age, f"{gap:.3f}" if gap is not None else "first", self.longest_gap)
        self.last_log_at, self.last_log_batch, self.last_log_frames = captured_at, batch, self.frames
        self.longest_gap = 0.0

    def frame_is_current(self, frame):
        if frame.page is not self.background.page:
            return False
        try:
            geometry = self._geometry()
            return (geometry is not None and geometry["box"] == frame.snapshot.camera["capture_box_css"]
                    and geometry["flat"] == frame.snapshot.camera["flat"] and self._batch()[0] == frame.batch)
        except (PlaywrightError, ValueError):
            self.adapter.check_halted()
            return False
