"""Verify one separately visible accident while an already confirmed detail tab is idle."""

import math
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from playwright.sync_api import ElementHandle, Error as PlaywrightError, Locator, Page

from experiments.traffic_canvas.coverage import Bounds, project, unproject
from experiments.traffic_canvas.probe import BALLOON, Detection, decode_image, parse_card_fields, trfev_from_url

from .browser import ViewSnapshot, click_point
from .detail_preview import ANCHOR_MATCH_CSS, _remaining_ms, capture_card_png, read_card_geometry
from .live_profile import Camera
from .road_event_tiles import WGS84_ECCENTRICITY, RoadEventTile, tiles_covering
from .yandex import (
    DIRECT_CARD_SWITCH_TIMEOUT_MS, MIN_CENTERED_PREVIEW_ZOOM, ROAD_EVENT_MAX_AGE, ROAD_EVENT_RENDER_SETTLE_SECONDS,
)


_MAP_KEYS = ("width", "height", "left", "top", "dpr", "viewportWidth", "viewportHeight")


def _view_tiles(camera, geometry):
    x, y = project(camera.longitude, camera.latitude)
    scale = 2 ** (camera.zoom - 15)
    half_width = geometry["width"] / (2 * scale)
    # Spherical pixel offsets need this conservative bound for an ellipsoidal tile viewport.
    half_height = geometry["height"] / (2 * scale * (1 - WGS84_ECCENTRICITY**2))
    sw = unproject(x - half_width, y + half_height)
    ne = unproject(x + half_width, y - half_height)
    return tiles_covering(Bounds(sw["longitude"], sw["latitude"], ne["longitude"], ne["latitude"]), int(camera.zoom))


def _separate_hit(hits, geometry):
    left, top = geometry["cardLeft"], geometry["cardTop"]
    right, bottom = left + geometry["cardWidth"], top + geometry["cardHeight"]
    candidates = []
    for hit in hits:
        radius = max(hit.width or 18, hit.height or 18) / 2 + 5
        if not (radius < hit.x < geometry["width"] - radius and radius < hit.y < geometry["height"] - radius):
            continue
        if left - radius <= hit.x <= right + radius and top - radius <= hit.y <= bottom + radius:
            continue
        offset = math.hypot(hit.x - geometry["anchorX"], hit.y - geometry["anchorY"])
        if offset <= ANCHOR_MATCH_CSS + radius:
            continue
        if all(other is hit or math.hypot(other.x - hit.x, other.y - hit.y) > 2 * radius for other in hits):
            candidates.append((offset, hit))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


@dataclass
class _Candidate:
    page: Page
    region: Locator
    camera: Camera
    parent_id: str
    parent_card: dict
    geometry: dict
    hit: Detection | None
    overview: ViewSnapshot
    area: str
    required: frozenset[RoadEventTile]
    revision: tuple[str, tuple[int, ...]]
    expires: float
    first_candidate_at: str
    previous_root: ElementHandle | None = None
    observed_at: str | None = None


class DetailNeighborRead:
    def __init__(self, source):
        self.source = source
        self.adapter = source.controller.adapter
        self.job = None

    def reset(self):
        if self.job is not None and self.job.previous_root is not None:
            with suppress(PlaywrightError):
                self.job.previous_root.dispose()
        self.job = None

    def _fresh_revision(self, required):
        coverage = self.adapter.detail_road_event_tiles.inspect(required)
        if (coverage.state != "complete" or coverage.version is None or coverage.revision is None
                or coverage.finished_at is None
                or time.monotonic() - coverage.finished_at < ROAD_EVENT_RENDER_SETTLE_SECONDS):
            return None
        try:
            version = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if ((self.source.road_event_generation is not None and version < self.source.road_event_generation)
                or not timedelta() <= datetime.now(timezone.utc) - version <= ROAD_EVENT_MAX_AGE):
            return None
        return coverage.version, coverage.revision

    def prepare(self, *, page, region, camera, parent_id, parent_card, geometry):
        """Bind the capture to its original layer *before* handing the pixels to OpenCV."""
        self.reset()
        self.adapter.require_event_access()
        overview = self.source.snapshot
        if (self.source.detail_detector is None or self.source.on_detail_card is None
                or geometry["card"] != parent_card or trfev_from_url(geometry["href"]) != parent_id
                or overview is None or not overview.camera or not overview.camera.get("overview_projection_verified")
                or overview.data_freshness != "confirmed" or geometry["dpr"] != overview.camera["device_pixel_ratio"]
                or page is not self.adapter.detail_page or camera.zoom < MIN_CENTERED_PREVIEW_ZOOM
                or camera.zoom != int(camera.zoom)):
            return False
        required = _view_tiles(camera, geometry)
        revision = self._fresh_revision(required)
        if revision is None:
            return False
        expires = time.monotonic() + (self.source.profile.min_interval_ms + DIRECT_CARD_SWITCH_TIMEOUT_MS) / 1000
        self.job = _Candidate(page, region, camera, parent_id, parent_card, geometry, None, overview,
                              self.source.area_id, required, revision, expires, datetime.now(timezone.utc).isoformat())
        return True

    def offer(self, hits):
        job = self.job
        if (job is None or not hits or time.monotonic() >= job.expires
                or job.page is not self.adapter.detail_page or self._fresh_revision(job.required) != job.revision):
            return False
        job.hit = _separate_hit(hits, job.geometry)
        return job.hit is not None

    def step(self, *, allow_action, budget_ms, stop_event=None):
        job = self.job
        self.adapter.require_event_access()
        now = time.monotonic()
        if (job is None or job.hit is None or now >= job.expires or self.source.area_id != job.area
                or self.source.on_detail_card is None or (stop_event is not None and stop_event.is_set())
                or job.page is not self.adapter.detail_page or job.page.is_closed()):
            return "failed"
        self.adapter.check_access(job.page)
        if not allow_action or budget_ms <= 0:
            return "waiting"
        deadline = min(job.expires, now + budget_ms / 1000)
        if self._fresh_revision(job.required) != job.revision:
            return "failed"
        if job.previous_root is None:
            if not self.adapter.action_ready(now, "detail"):
                return "waiting"
            return self._click(job, deadline, stop_event)
        return self._read(job, deadline, stop_event)

    def _click(self, job, deadline, stop_event):
        page, geo, hit = job.page, job.geometry, job.hit
        if read_card_geometry(self.adapter, page, job.camera, job.parent_id, deadline, poll=False) != geo:
            return "failed"
        box = {"x": geo["left"], "y": geo["top"], "width": geo["width"], "height": geo["height"]}
        point = click_point(box, page.viewport_size, hit.x, hit.y)
        if not self.adapter.map_canvas_at(job.region, point):
            return "failed"
        # Reconfirm the same visible icon on a fresh small crop before spending the one permitted click.
        radius = max(hit.width or 18, hit.height or 18) // 2 + 4
        clip = {"x": point[0] - radius, "y": point[1] - radius, "width": 2 * radius + 1, "height": 2 * radius + 1}
        png = page.screenshot(clip=clip, scale="css", timeout=_remaining_ms(deadline))
        nearby = [mark for mark in self.source.detail_detector(decode_image(png))
                  if math.hypot(mark.x - radius, mark.y - radius) <= 2]
        if len(nearby) != 1 or time.monotonic() >= deadline:
            return "failed"
        job.previous_root = page.locator(BALLOON).element_handle(timeout=_remaining_ms(deadline))
        if (job.previous_root is None
                or read_card_geometry(self.adapter, page, job.camera, job.parent_id, deadline, poll=False) != geo
                or self._fresh_revision(job.required) != job.revision
                or not self.adapter.map_canvas_at(job.region, point)
                or time.monotonic() >= deadline or (stop_event is not None and stop_event.is_set())):
            return "failed"
        job.observed_at = datetime.now(timezone.utc).isoformat()
        self.adapter.perform_action(page, page.mouse.click, *point)
        job.expires = min(job.expires, time.monotonic() + DIRECT_CARD_SWITCH_TIMEOUT_MS / 1000)
        return "waiting"

    def _read(self, job, deadline, stop_event):
        page = job.page
        identifier = trfev_from_url(page.url)
        if not identifier or identifier == job.parent_id:
            return "waiting"
        geo = read_card_geometry(self.adapter, page, job.camera, identifier, deadline, poll=False)
        if not geo:
            return "waiting"
        if any(geo[key] != job.geometry[key] for key in _MAP_KEYS):
            return "failed"
        if (math.hypot(geo["anchorX"] - job.hit.x, geo["anchorY"] - job.hit.y) > ANCHOR_MATCH_CSS
                or not any(geo["card"].get(k) and geo["card"][k] != job.parent_card.get(k)
                           for k in ("description", "shown_time", "address"))):
            return "waiting"
        card = parse_card_fields(geo["card"])
        if card is None or not page.locator(BALLOON).evaluate("(el, old) => el !== old", job.previous_root,
                                                               timeout=_remaining_ms(deadline)):
            return "failed"
        if time.monotonic() >= deadline:
            return "waiting"
        png = capture_card_png(page, job.region, deadline)
        if (png is None or time.monotonic() >= deadline
                or read_card_geometry(self.adapter, page, job.camera, identifier, deadline, poll=False) != geo
                or self._fresh_revision(job.required) != job.revision):
            return "failed"
        self.adapter.check_access(page)
        box = {"x": geo["left"], "y": geo["top"], "width": geo["width"], "height": geo["height"]}
        detail = ViewSnapshot(True, {"center": {"latitude": job.camera.latitude, "longitude": job.camera.longitude},
                                     "capture_box_css": box, "device_pixel_ratio": geo["dpr"]},
                              job.camera, png, observed_at=job.observed_at, data_freshness="confirmed")
        offset = math.hypot(job.hit.x - geo["width"] / 2, job.hit.y - geo["height"] / 2)
        reply = {"status": "ok", "trfev": identifier, "card": asdict(card), "event_url": geo["href"],
                 "first_candidate_at": job.first_candidate_at}
        if stop_event is not None and stop_event.is_set():
            return "failed"
        self.source.record_detail_neighbor(job.overview, detail, job.hit, offset, reply)
        return "done"
