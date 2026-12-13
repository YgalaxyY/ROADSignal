"""Recenter a confirmed accident near the city boundary before its first notification."""

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from time import monotonic
from urllib.parse import urlsplit

from experiments.traffic_canvas.probe import Location, trfev_from_url

from .detail_preview import DetailPreviewStepper
from .geo import distance_m, verified_overview_location
from .history import MAX_DETAIL_ATTEMPTS, same_covered_area
from .live_profile import Camera, is_krasnodar_traffic_page
from .yandex import (
    DETAIL_PROJECTION_MARGIN_M, ROAD_EVENT_MAX_AGE, ROAD_EVENT_REFRESH_SECONDS, SECTOR_ZOOMS,
    camera_from_url, matches_camera,
)


LOG = logging.getLogger(__name__)
MAX_QUEUED = 32


@dataclass
class _Job:
    event: dict
    expires: float
    queued_at: float
    attempts: int = 0
    ready_at: float = 0.0
    hint: Location | None = None
    finished: bool = False
    prepared_view: dict | None = None
    attempted_view: dict | None = None

    def target(self):
        return {**self.event, "location": asdict(self.hint)} if self.hint is not None else self.event

    def cooldown_record(self):
        # A newer city frame may have arrived while zooming in from a sector.
        # Use the latest freshness floor but keep the tightest attempted camera.
        # This reduced record is only for suppression, never for delivery.
        view = self.attempted_view or self.event
        return {
            "trfev": self.event["trfev"],
            "observed_at": self.event["observed_at"],
            "road_event_generation": self.event["road_event_generation"],
            "map_observation": {"zoom": view["map_observation"]["zoom"]},
            "overview_point": view["overview_point"],
        }


class SectorRefinement:
    def __init__(self, source, first_delivery_pending=None, *, state=None):
        self.source = source
        self.first_delivery_pending = first_delivery_pending
        self.state = state
        self.stepper = DetailPreviewStepper(source, location_only=True)
        self.jobs = {}
        self.active_id = None
        self.delivery_waiting = False
        self.navigation_ready_at = None

    @property
    def pending(self):
        now = monotonic()
        return any(not job.finished and now < job.expires for job in self.jobs.values())

    @property
    def due(self):
        now = monotonic()
        return self.active_id is not None or any(
            not job.finished and job.ready_at <= now < job.expires for job in self.jobs.values()
        )

    @property
    def awaiting_navigation(self):
        job = self.jobs.get(self.active_id)
        return (job is not None and self.delivery_waiting and monotonic() < job.expires
                and self.stepper.navigation_prepared)

    @property
    def first_navigation_ready(self):
        return self.awaiting_navigation and self.jobs[self.active_id].attempts == 0

    def has_room(self):
        now = monotonic()
        return sum(not job.finished and now < job.expires for job in self.jobs.values()) < MAX_QUEUED

    def discard(self, identifier):
        if self.active_id == identifier:
            self._release()
        self.jobs.pop(identifier, None)

    def _release(self):
        self.stepper.close()
        self.active_id = None
        self.delivery_waiting = False
        self.navigation_ready_at = None

    def close(self):
        self._release()
        self.jobs.clear()

    def _expire(self, now):
        for identifier, job in list(self.jobs.items()):
            if now >= job.expires:
                self.discard(identifier)

    def _supported_view(self, event, *, restoring=False):
        observation = event.get("map_observation") or {}
        if observation.get("sector") is not None or observation.get("detail_only"):
            zoom = SECTOR_ZOOMS.get(observation.get("sector"))
            return zoom is not None and observation.get("zoom") == zoom
        area = event.get("area_id")
        area_now = getattr(self.source, "area_id", None)
        if self.source.profile.overview is None or not area or not same_covered_area(area, area_now):
            return False
        center = observation.get("center") or {}
        try:
            view = Camera(center["latitude"], center["longitude"], observation["zoom"])
            configured = self.source.profile.camera
            if area == area_now:
                return matches_camera(view, configured)
            if not restoring or not matches_camera(view, Camera(configured.latitude, configured.longitude, view.zoom)):
                return False
            # Validate the saved observation against its own public view and capture dimensions.
            box, marker = observation["capture_box_css"], observation["marker_css"]
            width, height = round(box["width"]), round(box["height"])
            old_area = (f"overview:{configured.latitude:.8f}:{configured.longitude:.8f}:z{view.zoom:g}:"
                        f"{width}x{height}:{area_now.rsplit(':', 1)[-1]}")
            return (area == old_area and self.source.profile.overview.contains(event["overview_point"])
                    and 0 <= marker["x"] < width and 0 <= marker["y"] < height
                    and matches_camera(camera_from_url(event["event_url"]), view))
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    def offer(self, event, *, restoring=False):
        now = monotonic()
        self._expire(now)
        identifier, url = event.get("trfev"), event.get("event_url")
        if (not identifier or event.get("origin") != "live" or event.get("confirmed") is not True
                or event.get("data_freshness") != "confirmed" or not self._supported_view(event, restoring=restoring)
                or (event.get("event_status") or event.get("status")) == "REMOVED"
                or not verified_overview_location(event) or not isinstance(url, str)):
            return False
        try:
            if not is_krasnodar_traffic_page(urlsplit(url)) or trfev_from_url(url) != identifier:
                return False
            observed = datetime.fromisoformat(event.get("observed_at") or "")
            version = datetime.fromisoformat(event.get("road_event_generation") or "")
        except (TypeError, ValueError):
            return False
        if (observed.utcoffset() is None or version.utcoffset() is None or version > observed
                or observed - version > ROAD_EVENT_MAX_AGE):
            return False
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        if not 0 <= age < ROAD_EVENT_MAX_AGE.total_seconds():
            return False
        expires = now + ROAD_EVENT_MAX_AGE.total_seconds() - age
        job = self.jobs.get(identifier)
        if job is None and self.state is not None:
            # A restart or eviction must not grant three more attempts at the same target.
            saved = self.state.refinement_cooldown(identifier)
            if saved is not None:
                remaining, previous = saved
                remaining = min(remaining, ROAD_EVENT_MAX_AGE.total_seconds())
                job = _Job(previous, now + remaining, now, attempts=MAX_DETAIL_ATTEMPTS, finished=True)
                if len(self.jobs) < MAX_QUEUED:
                    self.jobs[identifier] = job
                LOG.info("sector_refinement_cooldown_restored trfev=%s remaining_s=%.2f", identifier, remaining)
        if job is not None:
            # The sector can see a newer layer before the city. Keep that lower bound for the close-up.
            previous_version = datetime.fromisoformat(job.event["road_event_generation"])
            if version < previous_version or (
                    version == previous_version and observed <= datetime.fromisoformat(job.event["observed_at"])):
                return False
            if not job.finished:
                job.expires = expires
                job.event = event
                return True
            # A newer, tighter view can justify retrying an exhausted target.
            # Do not let a one-pixel shift or an older layer reset the attempt budget.
            old, new = job.event["overview_point"], event["overview_point"]
            zoom = event["map_observation"]["zoom"]
            previous_zoom = job.event["map_observation"]["zoom"]
            if job.attempts < MAX_DETAIL_ATTEMPTS or zoom < previous_zoom or (zoom == previous_zoom and distance_m(
                    (old["latitude"], old["longitude"]), (new["latitude"], new["longitude"])
            ) <= DETAIL_PROJECTION_MARGIN_M):
                return False
            self.discard(identifier)
        if len(self.jobs) >= MAX_QUEUED:
            finished = next((key for key, job in self.jobs.items() if job.finished), None)
            if finished is None:
                LOG.warning("sector_refinement_queue_full trfev=%s", identifier)
                return False
            self.discard(finished)
        if job is not None and self.state is not None:
            self.state.clear_refinement_cooldown(identifier)
        self.jobs[identifier] = _Job(event, expires, now)
        LOG.info("live_boundary_refinement_queued trfev=%s zoom=%s", identifier, event["map_observation"]["zoom"])
        return True

    def step(self, *, allow_action, stop_event=None, on_location):
        if stop_event is not None and stop_event.is_set():
            self.close()
            return False
        now = monotonic()
        self._expire(now)
        candidate = min((key for key, job in self.jobs.items() if not job.finished and job.ready_at <= now),
                        key=lambda key: self.jobs[key].attempts, default=None)
        if (self.active_id is not None and candidate is not None and self.stepper.navigated_at is None
                and self.jobs[self.active_id].attempts > 0 and self.jobs[candidate].attempts == 0):
            self._release()
        if self.active_id is None:
            self.active_id = candidate
        if self.active_id is None:
            return False
        identifier = self.active_id
        job = self.jobs[identifier]
        waiting = self.first_delivery_pending(identifier) if self.first_delivery_pending is not None else True
        self.delivery_waiting = waiting is True
        if not self.delivery_waiting:
            if waiting is False:
                self.discard(identifier)
            return False

        # The stepper prepares its target before an action slot is available.
        # A later city observation can update job.event without moving that target.
        if self.stepper.target is None and job.hint is None:
            job.prepared_view = job.event

        def begin_attempt():
            if (job.attempts >= MAX_DETAIL_ATTEMPTS or monotonic() >= job.expires
                    or (stop_event is not None and stop_event.is_set())
                    or (self.first_delivery_pending is not None and self.first_delivery_pending(identifier) is not True)):
                return False
            job.attempts += 1
            if job.hint is None and job.prepared_view is not None:
                if (job.attempted_view is None or job.prepared_view["map_observation"]["zoom"]
                        >= job.attempted_view["map_observation"]["zoom"]):
                    job.attempted_view = job.prepared_view
            self.navigation_ready_at = None
            LOG.info("sector_refinement_action_slot trfev=%s attempt=%d queued_s=%.2f",
                     identifier, job.attempts, monotonic() - job.queued_at)
            return True

        result = self.stepper.step(job.target(), allow_action=allow_action, allow_setup=True, allow_capture=True,
                                   begin_attempt=begin_attempt, stop_event=stop_event)
        if result.state == "waiting":
            if self.awaiting_navigation and self.navigation_ready_at is None:
                self.navigation_ready_at = monotonic()
                LOG.info("sector_refinement_navigation_ready trfev=%s queued_s=%.2f",
                         identifier, self.navigation_ready_at - job.queued_at)
            return False
        location = result.location
        if result.state == "done" and location is not None:
            if location.method == "map_center":
                # The actual selected icon is within the normal centering tolerance. Publish before closing the page.
                try:
                    accepted = (monotonic() < job.expires and (stop_event is None or not stop_event.is_set())
                                and on_location(job.event, location))
                except Exception:
                    self._release()
                    raise
                LOG.info("sector_refinement_centered trfev=%s accuracy_m=%.1f accepted=%s",
                         identifier, location.accuracy_m, bool(accepted))
                if accepted or self.stepper.target.camera.zoom >= 17 or job.attempts >= MAX_DETAIL_ATTEMPTS:
                    job.finished = True
                    self._release()
                    return bool(accepted)
            if job.attempts < MAX_DETAIL_ATTEMPTS:
                # An off-center pixel proposes the next camera. It never directly authorizes a boundary notification.
                job.hint = location
                if self.stepper.recenter_location(job.target()):
                    LOG.info("sector_refinement_recentering trfev=%s attempt=%d", identifier, job.attempts)
                    return False
        self._release()
        job.finished = job.attempts >= MAX_DETAIL_ATTEMPTS
        if job.finished and result.reason == "timeout:selected_marker_unverified":
            # Keep only a suppression record. A new attempt still requires a fresh observation.
            job.expires = monotonic() + ROAD_EVENT_MAX_AGE.total_seconds()
            job.event = job.cooldown_record()
            job.attempted_view = job.prepared_view = None
            if self.state is not None:
                self.state.save_refinement_cooldown(job.event, ROAD_EVENT_MAX_AGE.total_seconds())
            LOG.info("sector_refinement_exhausted trfev=%s retry_after_s=%d attempted_zoom=%s",
                     identifier, ROAD_EVENT_MAX_AGE.total_seconds(), job.event["map_observation"]["zoom"])
        job.ready_at = monotonic() + ROAD_EVENT_REFRESH_SECONDS
        return False
