"""Observe fixed Krasnodar sectors in the shared map browser."""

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
from experiments.traffic_canvas.coverage import Bounds, project, unproject
from experiments.traffic_canvas.probe import decode_image, trfev_from_url

from .browser import ViewSnapshot
from .detail_preview import ANCHOR_MATCH_CSS, BackgroundMapPage, matches_css_box, matches_dpr
from .live_profile import REGIONAL_MAP_HOST, is_city_traffic_page
from .overview_archive import CityOverviewArchive
from .road_event_tiles import RoadEventTile, tiles_covering
from .sector_plan import LOCAL_VIEWPORT, SIDEBAR_WIDTH_CSS
from .yandex import (GRID_EDGE_X_CSS, GRID_EDGE_Y_CSS, ROAD_EVENT_INCOMPLETE_GRACE_SECONDS, ROAD_EVENT_MAX_AGE,
                     ROAD_EVENT_REFRESH_SECONDS, ROAD_EVENT_RENDER_SETTLE_SECONDS, SECTOR_ZOOMS,
                     camera_from_url, matches_camera)


LOG = logging.getLogger(__name__)
VERIFIED_CENTER = (45.1345, 39.0)
DETECTION_PAD_CSS = 32
READY_SECONDS = 35
RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 180
HEARTBEAT_SECONDS = 30
NO_FRAME_SECONDS = 3 * HEARTBEAT_SECONDS
LAYER_RECHECK_SECONDS = 4 * ROAD_EVENT_REFRESH_SECONDS
# Allow one whole 60 s batch period plus one normal map action for a
# healthy district to catch up naturally. Two newer batches end this wait.
PEER_GRACE_SECONDS = 75
DISTRICT_LOAD_SPACING_SECONDS = 15
DISTRICT_PRIORITY_SECONDS = 60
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
    detector: object
    local_tiles: frozenset[RoadEventTile] | None = None


class SectorWatch:
    def __init__(self, source, profile, name="north", reference_path=None):
        if (profile.camera.zoom != SECTOR_ZOOMS.get(name) or profile.overview is None
                or (name == "north" and (profile.camera.latitude, profile.camera.longitude) != VERIFIED_CENTER)
                or urlsplit(profile.url).hostname != REGIONAL_MAP_HOST
                or profile.map_selector != source.profile.map_selector or profile.url != source.profile.url
                or profile.min_interval_ms != source.profile.min_interval_ms):
            raise ValueError("Нужен проверенный профиль участка карты.")
        self.source = source
        self.profile = profile
        self.name = name
        self.slot = "sector" if name == "north" else name
        self.background = BackgroundMapPage(source.controller, slot=self.slot, separate_window=True)
        self.adapter = self.background.adapter
        width, height = profile.overview_viewport or LOCAL_VIEWPORT
        self.viewport = {"width": width, "height": height}
        self.box = {"x": SIDEBAR_WIDTH_CSS, "y": 0, "width": width - SIDEBAR_WIDTH_CSS, "height": height}
        self.detector = profile.overview_detector_config.detector([decode_image(profile.template.read_bytes())])
        self.required = tiles_covering(profile.overview, int(profile.camera.zoom))
        self.scale = 2 ** (profile.camera.zoom - 15)
        self.center = project(profile.camera.longitude, profile.camera.latitude)
        bounds = profile.overview
        left, top = project(bounds.west, bounds.north)
        right, bottom = project(bounds.east, bounds.south)
        self.projected_bounds = left, top, right, bottom
        self.interval = profile.frame_interval_ms / 1000
        self.next_at = 0.0
        self.last_wake_batch = None
        self.last_phased_request = None
        self.started_at = self.navigated_at = self.last_frame_at = None
        self.last_full_at = self.last_full_batch = None
        self.waiting_for_full_since = None
        self.last_local_at = None
        self.watchdog_deferred = False
        self.awaiting_frame_since = None
        self.recovery_since = None
        self.version = self.unavailable_since = None
        self.partial_since = None
        self.latest_city_generation = None
        self.latest_city_at = None
        self.current_generation = None
        self.layer_updated_at = None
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
        self.archive = None
        if reference_path:
            try:
                self.archive = CityOverviewArchive(reference_path, sector=name)
            except (OSError, RuntimeError) as error:
                LOG.warning("sector_archive_unavailable view=%s error=%s", name, type(error).__name__)

    def close(self):
        self.background.close()
        self.last_wake_batch = None
        self.last_phased_request = None
        self.current_generation = None
        self.layer_updated_at = None
        self.started_at = self.navigated_at = self.unavailable_since = None
        self.waiting_for_full_since = None
        self.last_local_at = None
        self.watchdog_deferred = False
        self.awaiting_frame_since = None
        self.partial_since = None
        self.refresh_version = None
        self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        self.refresh_requested_at = None

    def stalled(self, now):
        return (self.waiting_for_full_since is not None
                and now - self.waiting_for_full_since >= NO_FRAME_SECONDS)

    def health(self, now):
        """Report memory-only transport counts and the last verified frame separately."""
        loaded = 0
        if self.navigated_at is None:
            state = "recovering" if self.recovery_since is not None else "starting"
        else:
            coverage = getattr(self.adapter, f"{self.slot}_road_event_tiles").inspect(self.required)
            loaded = coverage.loaded
            if self.stalled(now):
                state = "stalled"
            elif coverage.state == "partial":
                state = "partial"
            elif (coverage.version and self.last_full_batch and coverage.version < self.last_full_batch[0]) or (
                    self.current_generation and coverage.version == self.version
                    and datetime.now(timezone.utc) - self.current_generation > ROAD_EVENT_MAX_AGE):
                state = "stale"
            elif self.window_issue or self.unavailable_since is not None:
                state = "loading"
            elif self.current_generation is None or self.last_full_batch != (coverage.version, coverage.revision):
                state = "loading"
            else:
                state = "full"
        return {"loaded": loaded, "required": len(self.required), "state": state,
                "last_full_at": self.last_full_at,
                "version": self.last_full_batch[0] if self.last_full_batch else None}

    def _keep_until_navigation(self, now):
        """A usable partial page can receive new IDs while navigation is rate limited."""
        if not self.adapter.independent_views or self.navigated_at is None:
            return False
        # A hard limit independent of clicks protects against a reader or
        # repeated tile hints that never give a queued replacement its turn.
        limit = max(self.waiting_for_full_since + NO_FRAME_SECONDS,
                    self.navigated_at + self.retry_seconds) + DISTRICT_PRIORITY_SECONDS
        if now >= limit:
            return False
        if self.partial_since is not None and self.last_local_at is not None and (
                now - self.last_local_at <= READY_SECONDS):
            return True
        # Do not destroy a recovered page immediately before its first
        # passive capture. A settled batch still has to pass _capture.
        if self.window_issue is None:
            try:
                batch, _, reason = self._batch()
            except ValueError:
                return False
            if reason == "settling":
                return True
            if batch and batch != self.last_full_batch:
                if batch != self.last_wake_batch:
                    self.last_wake_batch = batch
                    self.next_at = min(self.next_at, now)
                return True
        return False

    def recover_stalled(self, now):
        """Retire an unusable page, or leave a readable one in the paced reload queue."""
        self.adapter.check_halted()
        page = self.background.page
        if page is None or not self.stalled(now):
            return False
        if not page.is_closed() and page.url != "about:blank":
            try:
                self.adapter.check_access(page)
            except PlaywrightError:
                self.adapter.check_halted()
            else:
                if self._keep_until_navigation(now):
                    if not self.watchdog_deferred:
                        self.watchdog_deferred = True
                        LOG.info("sector_watchdog_deferred view=%s without_frame_s=%.1f backoff_s=%d",
                                 self.name, now - self.waiting_for_full_since, self.retry_seconds)
                    return False
        elapsed = now - self.waiting_for_full_since
        LOG.warning("sector_watchdog view=%s without_frame_s=%.1f", self.name, elapsed)
        self._retry("watchdog_no_full", waited=now - self.navigated_at)
        return True

    def recover_reader(self):
        # A failed card read can leave a balloon covering the map. Retire
        # only this page and keep its place ahead of routine reloads.
        self.recovery_since = self.recovery_since or self.last_frame_at or self.started_at or monotonic()
        self.close()

    def _partial_interval(self):
        # A few cancelled PNGs can coexist with a whole, readable ID layer.
        # Once another view has a newer version, don't hold that healthy
        # channel in the failed-page backoff for up to three minutes.
        if (self.adapter.independent_views and self.last_local_at is not None
                and self.retry_seconds > 2 * ROAD_EVENT_REFRESH_SECONDS):
            tracker = getattr(self.adapter, f"{self.slot}_road_event_tiles")
            version = tracker.complete_vector_version
            clock = self.source.layer_clock
            if (isinstance(version, datetime) and clock is not None
                    and clock.catching_up(self.name, version, monotonic()) is not None):
                return 2 * ROAD_EVENT_REFRESH_SECONDS
        return self.retry_seconds

    def _partial_retry_at(self):
        deadline = self.partial_since + ROAD_EVENT_INCOMPLETE_GRACE_SECONDS
        if self.adapter.independent_views:
            deadline = max(deadline, self.navigated_at + self._partial_interval())
            last_action = self.adapter.last_window_action(self.slot)
            if last_action is not None:
                deadline = max(deadline, last_action + self.profile.min_interval_ms / 1000)
        return deadline

    def navigation_wait_since(self, now):
        page = self.background.page
        if page is None:
            return (self.recovery_since or self.started_at) if now >= self.next_at else None
        if page.is_closed():
            return None
        if self.navigated_at is None:
            return self.started_at
        if self.adapter.independent_views and self.partial_since is not None:
            due = self._partial_retry_at()
            return due if now >= due and not trfev_from_url(page.url) else None
        first_mismatch = self.behind_city and self.refresh_version is None
        if (first_mismatch or now - self.navigated_at >= self.refresh_delay) and not trfev_from_url(page.url):
            return self.refresh_requested_at
        return None

    def _retry(self, reason, *, waited=0.0):
        # Retain this window's place in the queue across a local failure,
        # while still honouring its backoff before the next navigation.
        self.recovery_since = (self.recovery_since or self.refresh_requested_at
                               or self.unavailable_since or monotonic())
        interval = self._partial_interval() if reason == "partial" else self.retry_seconds
        delay = max(0.0, interval - waited)
        LOG.info("sector_%s_unavailable reason=%s retry_s=%.2f backoff_s=%d",
                 self.name, reason, delay, interval)
        self.close()
        self.next_at = monotonic() + delay
        self.retry_seconds = min(self.retry_seconds * 2, MAX_RETRY_SECONDS)

    @property
    def behind_city(self):
        if self.source.layer_clock is not None and self.navigated_at is not None:
            clock = self.source.layer_clock
            now = monotonic()
            if clock.catching_up(self.name, self.current_generation, now) is not None:
                return True
            if clock.painting(self.name, self.current_generation, now):
                return False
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
                if (self.navigation_wait_since(now) is None
                        or not self.adapter.action_ready(now, self.slot) or self._geometry() is None):
                    return None
                batch, generation, reason = self._batch()
                if self.adapter.independent_views and self.partial_since is not None:
                    if reason == "partial" and allow_action:
                        self._retry(reason, waited=now - self.navigated_at)
                        return self._tick(True, False, stop_event)
                    self.partial_since = None
                    self.next_at = now
                    return None
                if generation is not None and (batch or reason == "stale_version"):
                    if batch and batch[0] != self.version:
                        # The browser already advanced. Inspect those pixels before reloading.
                        self.refresh_requested_at = None
                        self.next_at = now
                        return None
                    cause = reason or self._refresh_reason(generation, now)
                    if cause:
                        self._request_refresh(page, generation, cause, now, allow_action, stop_event)
                    else:
                        self.refresh_requested_at = None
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
            self.latest_city_at = now
        if now < self.next_at and not (allow_action and self.navigation_wait_since(now) is not None):
            return None
        page = self.background.page
        if self.started_at is None:
            self.started_at = now
        if page is None:
            if not allow_action or not self.adapter.action_ready(now, self.slot):
                return None
            if not self.background.open():
                self._retry("window_open")
                return None
            page = self.background.page
        if page.is_closed():
            self._retry("page_closed")
            return None
        if self.navigated_at is None:
            if allow_action and self.adapter.action_ready(now, self.slot):
                self._navigate(page, stop_event)
            return None
        if not allow_frame:
            return None
        self.next_at = now + self.interval
        geometry = self._geometry()
        batch, generation, reason = self._batch()
        if reason != "partial":
            self.partial_since = None
        if geometry is None or batch is None:
            self.unavailable_since = self.unavailable_since or now
            reason = reason if geometry is not None else self.window_issue
            if self.last_wait_log is None or now - self.last_wait_log >= HEARTBEAT_SECONDS:
                age = (datetime.now(timezone.utc) - generation).total_seconds() if generation else None
                coverage = getattr(self.adapter, f"{self.slot}_road_event_tiles").inspect(self.required)
                LOG.info("sector_%s_wait reason=%s version=%s age_s=%s tiles=%d/%d pending=%d failed=%d causes=%s",
                         self.name, reason, self.version, age, coverage.loaded, coverage.required,
                         coverage.pending, coverage.failed, coverage.failure_reasons)
                self.last_wait_log = now
            if reason == "stale_version":
                self._request_refresh(page, generation, reason, now, allow_action, stop_event)
            elif reason == "partial":
                # Verified controls and geometry are available. A transient
                # DOM timeout on a later pass starts its own readiness timer.
                self.unavailable_since = None
                self.partial_since = self.partial_since or now
                retry_at = self._partial_retry_at()
                # Keep the partial page readable until it owns a navigation
                # turn. Recheck the missing tiles just before replacing it.
                if self.adapter.independent_views and now < retry_at:
                    self.next_at = min(self.next_at, retry_at)
                if now >= retry_at and not self.adapter.independent_views:
                    self._retry(reason, waited=now - self.navigated_at)
                elif self.name in ("west", "east") or self.source.tile_priority_pending(self.name):
                    # Incomplete frames never establish absence or full coverage.
                    tracker = getattr(self.adapter, f"{self.slot}_road_event_tiles")
                    local = tracker.completed_tiles(self.required)
                    if local:
                        batch, generation, _ = self._batch(local)
                        if batch is not None:
                            return self._capture(geometry, batch, generation, stop_event, local_tiles=local)
            elif now - self.unavailable_since >= READY_SECONDS:
                self._retry(reason)
            return None
        self.unavailable_since = None
        self.version = batch[0]
        if self.current_generation is None or generation > self.current_generation:
            self.layer_updated_at = now
        self.current_generation = generation
        if self.refresh_version is not None and generation > self.refresh_version:
            self.refresh_version = None
            self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        cause = self._refresh_reason(generation, now)
        if cause:
            if self._request_refresh(page, generation, cause, now, allow_action, stop_event):
                return None
        else:
            self.refresh_requested_at = None
        frame = self._capture(geometry, batch, generation, stop_event)
        if frame is None and not (stop_event and stop_event.is_set()):
            # Time spent displaying a card, awaiting a navigation turn or
            # waiting for a newer layer is not a failed screenshot.
            self.awaiting_frame_since = self.awaiting_frame_since or now
            if now - self.awaiting_frame_since >= NO_FRAME_SECONDS:
                self.adapter.check_access(page)
                self._retry("no_verified_frame")
        return frame

    def _refresh_reason(self, generation, now):
        clock = self.source.layer_clock
        if self.adapter.independent_views and self.refresh_version is None:
            if clock is not None:
                if clock.wait_for_sector(self.name, generation, self.latest_city_generation,
                                         self.latest_city_at, now, PEER_GRACE_SECONDS,
                                         full_frame=self.last_full_batch is not None):
                    return None
            elif (self.latest_city_generation is not None and self.latest_city_at is not None
                  and 0 < (self.latest_city_generation - generation).total_seconds() <= 60
                  and now - self.latest_city_at < PEER_GRACE_SECONDS):
                return None
        if clock is not None:
            peer_at = clock.catching_up(self.name, generation, now)
            if peer_at is not None:
                return "newer_peer"
            if clock.painting(self.name, generation, now):
                return None
        if (self.latest_city_generation is not None and generation < self.latest_city_generation
                and (clock is None or not clock.followed(self.name, self.latest_city_generation))):
            return "behind_city"
        # A late but advancing layer is not stationary. Repeated frames
        # of the same version cannot postpone the fallback indefinitely.
        since = self.navigated_at
        if self.adapter.independent_views and self.layer_updated_at is not None:
            since = max(since, self.layer_updated_at)
        if (now - since >= LAYER_RECHECK_SECONDS and
                (datetime.now(timezone.utc) - generation).total_seconds() >= LAYER_RECHECK_SECONDS):
            return "stationary_layer"
        return None

    def _request_refresh(self, page, generation, reason, now, allow_action, stop_event):
        if self.refresh_requested_at is None:
            self.refresh_requested_at = now
            LOG.info("sector_%s_refresh_requested reason=%s version=%s city_version=%s",
                     self.name, reason, generation, self.latest_city_generation)
        if not (allow_action and self.navigation_wait_since(now) is not None
                and self.adapter.action_ready(monotonic(), self.slot)):
            return False
        if self.refresh_version is not None and generation <= self.refresh_version:
            self.refresh_delay = min(MAX_RETRY_SECONDS, 2 * self.refresh_delay)
        else:
            self.refresh_delay = ROAD_EVENT_REFRESH_SECONDS
        self.refresh_version = generation
        LOG.info("sector_%s_refresh reason=%s version=%s city_version=%s retry_not_before_s=%d",
                 self.name, reason, generation, self.latest_city_generation, self.refresh_delay)
        self.unavailable_since = None
        self.refresh_requested_at = None
        if self.source.layer_clock is not None:
            self.source.layer_clock.navigating(self.name, generation, now)
        self._navigate(page, stop_event, reload=True)
        return True

    def _navigate(self, page, stop_event, *, reload=False):
        camera = self.profile.camera
        query = urlencode({"ll": f"{camera.longitude:.8f},{camera.latitude:.8f}", "z": int(camera.zoom)})
        if page.viewport_size != self.viewport:
            page.set_viewport_size(self.viewport)
        if stop_event is not None and stop_event.is_set():
            self.close()
            return
        self.navigated_at = monotonic()
        self.last_local_at = None
        self.watchdog_deferred = False
        # A reload is not proof of recovery. Refreshes cannot reset this
        # deadline while the page only produces partial or invalid frames.
        if self.waiting_for_full_since is None:
            self.waiting_for_full_since = self.navigated_at
        self.awaiting_frame_since = None
        self.partial_since = None
        self.last_wait_log = None
        LOG.info("sector_%s_navigate zoom=%s reload=%s", self.name, camera.zoom, reload)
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
        if parts.hostname != REGIONAL_MAP_HOST or not is_city_traffic_page(parts):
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
        if geometry["viewport"] != self.viewport or not matches_dpr(geometry["dpr"], 1):
            viewport = geometry["viewport"]
            self.window_issue = f"viewport_{viewport['width']}x{viewport['height']}_dpr_{geometry['dpr']}"
            return None
        box = geometry["box"]
        if not matches_css_box(box, self.box):
            self.window_issue = f"map_{box['x']}_{box['y']}_{box['width']}x{box['height']}"
            return None
        # Chromium may report CSS pixel 1 as 1.000000015; capture the verified integral rectangle.
        geometry["box"] = box = self.box.copy()
        geometry["dpr"] = 1
        cx, cy = self.center
        left, top, right, bottom = self.projected_bounds
        if (max(cx - left, right - cx) * self.scale > box["width"] / 2 - GRID_EDGE_X_CSS
                or max(cy - top, bottom - cy) * self.scale > box["height"] / 2 - GRID_EDGE_Y_CSS):
            self.window_issue = "sector_outside_frame"
            return None
        self.window_issue = None
        return geometry

    def _batch(self, local_tiles=None):
        required = self.required if local_tiles is None else local_tiles
        coverage = getattr(self.adapter, f"{self.slot}_road_event_tiles").inspect(required)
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

    def wake_changed_batch(self, now):
        """Advance one passive capture per complete, settled transport batch."""
        try:
            batch, _, _ = self._batch()
        except ValueError:
            # Invalid versions still follow the normal tick/recovery path.
            return
        if batch is None or batch == self.last_full_batch or batch == self.last_wake_batch:
            return
        self.last_wake_batch = batch
        LOG.info("sector_%s_frame_wakeup version=%s timer_remaining_ms=%d",
                 self.name, batch[0], round((self.next_at - now) * 1000))
        self.next_at = now

    def _local_coverage(self, hit, origin_x, origin_y, local_tiles):
        # Cover the full click verification clip, including nearby markers,
        # plus a projection margin. Never infer absence from a partial sector.
        radius = DETECTION_PAD_CSS + 2 * ANCHOR_MATCH_CSS + max(hit.width or 18, hit.height or 18)
        x, y = origin_x + hit.x, origin_y + hit.y
        nw = unproject((x - radius) / self.scale, (y - radius) / self.scale)
        se = unproject((x + radius) / self.scale, (y + radius) / self.scale)
        bounds = Bounds(nw["longitude"], se["latitude"], se["longitude"], nw["latitude"])
        needed = tiles_covering(bounds, int(self.profile.camera.zoom))
        return bool(needed) and needed <= local_tiles

    def _capture(self, geometry, batch, generation, stop_event, *, local_tiles=None):
        page, region = self.background.page, self.background.region
        if trfev_from_url(page.url):
            return None
        captured_at = monotonic()
        observed_at = datetime.now(timezone.utc).isoformat()
        png = page.screenshot(clip=geometry["box"], scale="css", timeout=1200 if self.scale < 1 else IO_BUDGET_MS)
        if self._geometry() != geometry or self._batch(local_tiles)[0] != batch or trfev_from_url(page.url):
            return None
        if stop_event is not None and stop_event.is_set():
            return None
        image = decode_image(png)
        width, height = self.box["width"], self.box["height"]
        if image.shape != (height, width):
            raise ValueError("Размер кадра участка отличается от проверенного окна.")
        origin_x, origin_y = self.center[0] * self.scale - width / 2, self.center[1] * self.scale - height / 2
        area_left, area_top, area_right, area_bottom = (v * self.scale for v in self.projected_bounds)
        left = max(0, math.floor(area_left - origin_x) - DETECTION_PAD_CSS)
        top = max(0, math.floor(area_top - origin_y) - DETECTION_PAD_CSS)
        right = min(width, math.ceil(area_right - origin_x) + DETECTION_PAD_CSS)
        bottom = min(height, math.ceil(area_bottom - origin_y) + DETECTION_PAD_CSS)
        hits = tuple(replace(hit, x=hit.x + left, y=hit.y + top) for hit in self.detector(image[top:bottom, left:right])
                     if self.profile.overview.contains(unproject((origin_x + hit.x + left) / self.scale,
                                                                 (origin_y + hit.y + top) / self.scale)))
        if local_tiles is not None:
            hits = tuple(hit for hit in hits if self._local_coverage(hit, origin_x, origin_y, local_tiles))
        self.adapter.check_halted()
        if stop_event is not None and stop_event.is_set():
            return None
        camera = self.profile.camera
        state = {"url": page.url, "center": {"latitude": camera.latitude, "longitude": camera.longitude},
                 "zoom": camera.zoom, "capture_box_css": geometry["box"], "viewport": geometry["viewport"],
                 "device_pixel_ratio": geometry["dpr"], "flat": geometry["flat"], "layer_enabled": True,
                 "application_ready": True, "overview_projection_verified": True,
                 "sector_bounds": asdict(self.profile.overview), "sector_name": self.name}
        snapshot = ViewSnapshot(True, state, camera, png, observed_at=observed_at, source_state="ready",
                                application_ready=True, data_freshness="confirmed", captured_monotonic=captured_at)
        if self.source.tile_detection is not None:
            matched = self.source.tile_detection.views[self.name].match(
                snapshot, hits, version=batch[0], revisions=batch[1])
            if matched:
                state["tile_positions"] = sorted(matched)
        if local_tiles is not None:
            # No full-frame counter, refresh signal, comparison archive or
            # reference image for these observations. Only a public card can
            # confirm the identity of a detected icon.
            self.last_local_at = captured_at
            LOG.info("sector_%s_local_scan frame=%s version=%s tiles=%d/%d candidates=%d positions=%s",
                     self.name, observed_at, batch[0], len(local_tiles), len(self.required), len(hits),
                     ",".join(f"{h.x}:{h.y}" for h in hits) or "-")
            if not hits:
                return None
            return SectorFrame(page, region, snapshot, batch, hits, self.detector, local_tiles)
        self.source.note_sector_generation(generation, self.name)
        if self.archive:
            layer = {"state": "complete", "version": batch[0], "transport_revision": max(batch[1]),
                     "loaded": len(self.required), "required": len(self.required), "pending": 0, "failed": 0}
            self.archive.observe(snapshot, self.name, generation, layer, hits, ())
        age = (datetime.fromisoformat(observed_at) - generation).total_seconds()
        self._record_frame(captured_at, observed_at, batch, len(hits), age)
        return SectorFrame(page, region, snapshot, batch, hits, self.detector)

    def _record_frame(self, captured_at, observed_at, batch, count, age):
        gap = None if self.last_frame_at is None else captured_at - self.last_frame_at
        if gap is not None:
            self.longest_gap = max(self.longest_gap, gap)
        self.last_frame_at = captured_at
        self.waiting_for_full_since = captured_at
        self.last_local_at = None
        self.watchdog_deferred = False
        self.last_full_at, self.last_full_batch = observed_at, batch
        self.awaiting_frame_since = self.recovery_since = None
        self.frames += 1
        self.retry_seconds = RETRY_SECONDS
        if (self.last_log_at is not None and batch == self.last_log_batch
                and captured_at - self.last_log_at < HEARTBEAT_SECONDS):
            return
        LOG.info("sector_%s_frame frames=%d delta_frames=%d zoom=%g tiles=%d version=%s revision=%d "
                 "candidates=%d age_s=%.3f gap_s=%s max_gap_s=%.3f",
                 self.name, self.frames, self.frames - self.last_log_frames, self.profile.camera.zoom,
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
                    and geometry["flat"] == frame.snapshot.camera["flat"]
                    and self._batch(frame.local_tiles)[0] == frame.batch)
        except (PlaywrightError, ValueError):
            self.adapter.check_halted()
            return False


class SectorGroup:
    """Share one navigation turn across persistent windows and rotate passive captures."""

    def __init__(self, source, profiles, reference_path):
        if not isinstance(profiles, dict):
            profiles = {"north": profiles}
        self.views = {name: SectorWatch(source, profile, name, reference_path)
                      for name, profile in profiles.items()}
        self.source = source
        self.next_navigation = 0.0
        self.last_turn = {}
        self.first_center_attempt = None
        self.boundary_view = None
        self.boundary_until = 0.0

    def health(self):
        now = monotonic()
        return {name: view.health(now) for name, view in self.views.items()}

    def prefer_boundary_view(self, event):
        """Break ties among already due views for a newly confirmed city ID."""
        point = event.get("overview_point")
        if not point:
            return
        now = monotonic()
        if self.boundary_view is not None and now < self.boundary_until:
            return
        for view in sorted(self._eligible(), key=lambda item: -item.profile.camera.zoom):
            if view.profile.overview.contains(point):
                self.boundary_view = view
                self.boundary_until = now + 3 * self.source.profile.min_interval_ms / 1000
                LOG.info("sector_boundary_preference view=%s trfev=%s", view.name, event["trfev"])
                return

    def _eligible(self):
        if self.source.controller.adapter.independent_views:
            # The center is first in the profile. A slow first paint there
            # must not withhold the other views after the city is verified.
            return self.views.values()
        # Start with the center. A persistent local failure must not disable
        # both district views once the city overview itself is healthy.
        center = self.views.get("center")
        if center and not center.frames:
            if (self.first_center_attempt is None or monotonic() - self.first_center_attempt < NO_FRAME_SECONDS
                    or self.source.road_event_generation is None):
                return (center,)
        return self.views.values()

    def _target(self, now, except_page=None, *, exclude=()):
        pending = []
        for view in self._eligible():
            if view.name in exclude or (view.adapter.independent_views
                                        and not view.adapter.action_ready(now, view.slot)):
                continue
            if view.started_at is None and now >= view.next_at:
                view.started_at = now
                if view.name == "center" and self.first_center_attempt is None:
                    self.first_center_attempt = now
            if except_page is not None and view.background.page is except_page:
                continue
            since = view.navigation_wait_since(now)
            if since is not None:
                if self._wait_for_wave(view, since, now):
                    continue
                # Recovery keeps its original diagnostic timestamp. For
                # fairness, a failed window rejoins behind waiting peers.
                since = max(since, self.last_turn.get(view.name, since))
                pending.append((since, view))
        if now < self.next_navigation or not pending:
            return None
        oldest, target = min(pending, key=lambda item: item[0])
        if self.source.controller.adapter.independent_views and now - oldest >= DISTRICT_PRIORITY_SECONDS:
            return target
        if (now < self.boundary_until and now - oldest < 2 * NO_FRAME_SECONDS
                and any(view is self.boundary_view for _, view in pending)):
            return self.boundary_view
        # Once the per-view backoff expires, restore missing coverage before
        # refreshing a working map. Bound the preference if failures persist.
        if now - oldest < 2 * NO_FRAME_SECONDS:
            missing = [(since, view) for since, view in pending if view.background.page is None
                       or (view.adapter.independent_views and view.partial_since is not None)]
            if missing:
                return min(missing, key=lambda item: item[0])[1]
        clock = self.source.layer_clock
        if clock is not None and now - oldest < 2 * self.source.profile.min_interval_ms / 1000:
            lagging = [(since, view) for since, view in pending
                       if clock.catching_up(view.name, view.current_generation, now) is not None]
            if lagging:
                return min(lagging, key=lambda item: item[0])[1]
        return target

    def _wait_for_wave(self, view, since, now):
        clock = self.source.layer_clock
        if (clock is None or not view.adapter.independent_views or now < self.next_navigation
                or view.navigated_at is None or view.refresh_requested_at is None
                or view.unavailable_since is not None or view.partial_since is not None
                or view.awaiting_frame_since is not None or view.last_frame_at is None
                or view.last_frame_at < view.navigated_at
                or (view is self.boundary_view and now < self.boundary_until)):
            return False
        deadline = clock.sector_deadline(view.name, view.current_generation,
                                         self.source.road_event_generation, since)
        if now >= deadline:
            return False
        if view.last_phased_request != since:
            view.last_phased_request = since
            LOG.info("sector_%s_refresh_phased wait_s=%.2f requested_s_ago=%.2f",
                     view.name, deadline - now, now - since)
        return True

    def service_due(self, now, *, except_page, first_read, stop_event):
        """One aged request before routine clicks, even on a busy city view."""
        target = self._target(now, except_page)
        if target is None:
            return False
        since = target.navigation_wait_since(now)
        interval = self.source.profile.min_interval_ms / 1000
        if since is None or now - since < interval:
            return False
        # Leave room for genuinely new markers. An ever-changing cluster
        # cannot keep a whole district offline indefinitely.
        if first_read and target.recovery_since is None and now - since < 4 * interval:
            return False
        adapter = self.source.controller.adapter
        if not adapter.action_ready(now):
            return False
        before = adapter.last_action
        warmup = target.navigated_at is None
        target.tick(allow_action=True, allow_frame=False, refresh_only=not warmup, stop_event=stop_event)
        if adapter.last_action == before:
            return False
        self._navigation_used(adapter.last_action, target)
        LOG.info("sector_deadline_serviced view=%s waited_s=%.2f open=%s first_read=%s",
                 target.name, now - since, warmup, first_read)
        return True

    def _navigation_used(self, at, target):
        if target is self.boundary_view:
            self.boundary_view = None
        if self.source.controller.adapter.independent_views:
            self.last_turn[target.name] = at
            self.next_navigation = at + max(DISTRICT_LOAD_SPACING_SECONDS,
                                            self.source.profile.min_interval_ms / 1000)
        elif len(self.views) > 1:
            # Leave one shared turn for city work between sector loads.
            self.next_navigation = at + 2 * self.source.profile.min_interval_ms / 1000

    @property
    def started_at(self):
        target = self._target(monotonic())
        return target.started_at if target else None

    @property
    def navigated_at(self):
        target = self._target(monotonic())
        return target.navigated_at if target else None

    @property
    def refresh_requested_at(self):
        target = self._target(monotonic())
        return target.refresh_requested_at if target else None

    @property
    def behind_city(self):
        target = self._target(monotonic())
        return bool(target and target.behind_city)

    def navigation_wait_since(self, now):
        target = self._target(now)
        return target.navigation_wait_since(now) if target else None

    def tick(self, *, allow_action, allow_frame, stop_event, refresh_only=False, except_page=None,
             priority_only=False):
        now = monotonic()
        if allow_frame and self.source.tile_priority_pending():
            for view in self._eligible():
                if (view.navigated_at is not None and view.background.page is not except_page
                        and self.source.tile_priority_pending(view.name)):
                    view.next_at = min(view.next_at, now)
                    return view.tick(allow_action=False, allow_frame=True, stop_event=stop_event)
        if priority_only:
            return None
        target = self._target(now, except_page) if allow_action else None
        adapter = self.source.controller.adapter
        if target and adapter.action_ready(now):
            before = adapter.last_action
            frame = target.tick(allow_action=True, allow_frame=allow_frame,
                                stop_event=stop_event, refresh_only=refresh_only)
            if adapter.last_action != before:
                self._navigation_used(adapter.last_action, target)
                return frame
            if frame is not None:
                return frame
        if not allow_frame:
            return None
        due = [view for view in self._eligible() if view.background.page is not None
               and view.background.page is not except_page and now >= view.next_at]
        if not due:
            return None
        view = min(due, key=lambda item: item.next_at)
        return view.tick(allow_action=False, allow_frame=True, stop_event=stop_event)

    def frame_is_current(self, frame):
        return self.views[frame.snapshot.camera["sector_name"]].frame_is_current(frame)

    def close(self):
        for view in self.views.values():
            view.close()

    def close_archives(self):
        for view in self.views.values():
            if view.archive:
                view.archive.close()
