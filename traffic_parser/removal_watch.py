"""Confirm local visual disappearances without navigating the city overview."""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.probe import BALLOON, trfev_from_url

from .detail_preview import BackgroundMapPage, _nearby_tiles
from .geo import verified_overview_location
from .live_profile import Camera, is_city_traffic_page
from .road_event_tiles import tiles_covering
from .yandex import ROAD_EVENT_LINK_SETTLE_SECONDS, ROAD_EVENT_MAX_AGE, camera_from_url, matches_camera


LOG = logging.getLogger(__name__)
# One shared browser tab for the backlog, at most two link openings per minute.
LINK_INTERVAL = 30
LINK_TIMEOUT = 30
LINK_RETRY = 300


@dataclass(frozen=True)
class Proof:
    identifier: str
    payload: str
    observed_at: str
    generation: datetime


class RemovalWatch(BackgroundMapPage):
    """Three fresh city layers -> a fair queue -> one verified public link at a time."""

    def __init__(self, source, state):
        super().__init__(source.controller, slot="removal")
        self.source = source
        self.state = state
        self.first_frame = None
        self.proofs = {}
        self.retry_at = {}
        self.current = None
        self.next_start = 0
        self.stable = None
        self.last_checked = None
        self.layer = None
        self.hits = {}
        self.seen = set()
        self.threshold = source.profile.removal_observations

    def _enqueue(self, identifier, payload, observed_at, generation):
        self.proofs[identifier] = Proof(identifier, payload, observed_at, generation)

    def _positive_ids(self):
        tiles = self.source.tile_detection
        return tiles.vectors.photo_candidates() if tiles and tiles.vectors else set()

    def observe(self, snapshot, observed, full):
        source = self.source
        generation = source.road_event_generation
        batch = source.road_event_batch
        if not (full and batch and generation and snapshot.camera.get("overview_projection_verified")):
            self.first_frame = None
            return
        if self.layer != (source.area_id, generation):
            self.layer = source.area_id, generation
            self.hits.clear()
            self.seen.clear()
        self.hits.update(((hit.x, hit.y), hit) for hit in source.candidates)
        self.seen.update(observed)
        self.seen.update(self._positive_ids())
        if self.current and not source.absence_visible(json.loads(self.current.payload), (), empty_overview=True):
            self._cancel(self.current.identifier)
        # A new batch may have arrived just before the icons were painted.
        # Require a second complete frame with identical camera and tile revisions.
        key = source.area_id, generation, batch, snapshot.view, snapshot.camera["capture_box_css"]
        if self.first_frame is None or self.first_frame[0] != key:
            self.first_frame = key, snapshot.captured_monotonic
            return
        _, first_at = self.first_frame
        if snapshot.captured_monotonic - first_at < source.profile.frame_interval_ms / 1000:
            return
        current = {(hit.x, hit.y) for hit in source.candidates}
        evidence = {pos: marker.identifier for pos, marker in source.confirmed_overview_markers.items()
                    if pos in current and source.marker_checked_on_current_layer(marker)}
        self.seen.update(evidence.values())
        signature = key, frozenset(self.hits), frozenset(evidence.items()), frozenset(self.seen)
        if signature == self.last_checked:
            return
        if not source.road_event_batch_unchanged():
            self.first_frame = None
            return
        self.last_checked = signature
        controls = [dict(x=x, y=y) for x, y in evidence]
        veto = self.seen
        # Distant unread pins do not block empty areas. A nearby pin must still
        # have a fresh control read. An icon at the target vetoes either frame.
        def visible(event):
            return source.absence_visible(event, controls, local_check=True, previous_hits=self.hits.values())

        self.state.record_presence(source.area_id, snapshot.observed_at, veto, source.profile.overview,
                                   self.threshold, generation=generation, absence_visible=visible,
                                   queue_removal=self._enqueue)
        self._prune()
        absent = self.state.absent
        source.invalidate_absent_overview_attempts(absent)
        LOG.info("removal_sweep version=%s controls=%d veto=%d observed_once=%d observed_twice=%d queued=%d",
                 generation.isoformat(), len(controls), len(veto), sum(n == 1 for n in absent.values()),
                 sum(n == 2 for n in absent.values()), len(self.proofs))

    def _prune(self):
        for identifier in list(self.proofs):
            if self.state.absent.get(identifier, 0) < self.threshold:
                del self.proofs[identifier]
                self.retry_at.pop(identifier, None)

    def _cancel(self, identifier):
        self.state.absent.pop(identifier, None)
        self.state.before_generation.pop(identifier, None)
        self.proofs.pop(identifier, None)
        self.retry_at.pop(identifier, None)

    def _start(self, proof, now):
        self.current = proof
        self.started = now
        self.stable = None
        event = json.loads(proof.payload)
        if not self.source.absence_visible(event, (), empty_overview=True, previous_hits=self.hits.values()):
            return "superseded"
        self.next_start = now + LINK_INTERVAL
        parts = urlsplit(event.get("event_url") or "")
        location = event.get("location") or verified_overview_location(event)
        if (not location or not is_city_traffic_page(parts)
                or trfev_from_url(parts.geturl()) != proof.identifier):
            return "invalid_target"
        point = location["coordinates"]
        radius = max(100, location.get("accuracy_m") or 0)
        if proof.identifier in self.retry_at:
            # Retry a mixed or incomplete close-up at the verified city scale.
            self.camera = self.source.profile.camera
            self.required = tiles_covering(self.source.profile.overview, int(self.camera.zoom))
        else:
            zoom = 14 if radius > 150 else 16
            self.camera = Camera(point["latitude"], point["longitude"], zoom)
            self.required = _nearby_tiles(self.camera.latitude, self.camera.longitude, zoom, radius)
        self.host = parts.hostname
        url = parts._replace(query=urlencode({
            "ll": f"{self.camera.longitude:.8f},{self.camera.latitude:.8f}",
            "z": int(self.camera.zoom), "trfev": proof.identifier,
        }), fragment="").geturl()
        if not self.required or not self.open():
            return "slot_unavailable"
        self.last_wait = "loading"
        LOG.info("removal_probe_start trfev=%s version=%s zoom=%g queued=%d",
                 proof.identifier, proof.generation.isoformat(), self.camera.zoom, len(self.proofs))
        response = self.adapter.perform_action(self.page, self.page.goto, url, wait_until="commit", timeout=1500)
        self.adapter.check_halted()
        if response is None or response.status >= 400:
            return "navigation_failed"
        return None

    def _inspect_link(self, now):
        page = self.page
        if page is None or page.is_closed():
            return "page_closed"
        self.adapter.check_access(page)
        if now - self.started >= LINK_TIMEOUT:
            return self.last_wait
        current = urlsplit(page.url)
        identifier = trfev_from_url(page.url)
        card = page.locator(BALLOON).filter(visible=True).count()
        if identifier == self.current.identifier and card:
            return "card_open"
        last = self.stable
        self.stable = None
        if identifier or card or "trfev" in current.query:
            self.last_wait = "link_not_cleared"
            return None
        if (current.hostname != self.host or not is_city_traffic_page(current)
                or not matches_camera(camera_from_url(page.url), self.camera) or not self.adapter.ready(page)):
            self.last_wait = "view_not_ready"
            return None
        coverage = self.adapter.removal_road_event_tiles.inspect(self.required)
        if coverage.state != "complete" or not coverage.version or not coverage.revision:
            self.last_wait = "layer_incomplete"
            return None
        self.last_wait = "layer_not_fresh"
        try:
            checked = datetime.strptime(coverage.version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if (checked < self.current.generation or not self._fresh(checked)
                or current.geturl() != page.url):
            return None
        self.last_wait = "view_unstable"
        view = (current.geturl(), coverage.version, coverage.revision)
        self.stable = last if last and last[0] == view else (view, now)
        if now - self.stable[1] >= ROAD_EVENT_LINK_SETTLE_SECONDS:
            return "card_removed"
        return None

    @staticmethod
    def _fresh(generation):
        return timedelta() <= datetime.now(timezone.utc) - generation <= ROAD_EVENT_MAX_AGE

    def tick(self, *, allow_start):
        now = monotonic()
        for identifier in self._positive_ids() & self.state.absent.keys():
            self._cancel(identifier)
        self._prune()
        try:
            if self.current is None:
                if (not allow_start or now < self.next_start or not self.proofs
                        or not self.adapter.action_ready(now, self.slot)):
                    return []
                # A failed check goes behind every ID that hasn't had a turn.
                eligible = (p for p in self.proofs.values()
                            if now >= self.retry_at.get(p.identifier, 0) and self._fresh(p.generation))
                proof = min(eligible, key=lambda p: self.retry_at.get(p.identifier, 0), default=None)
                if proof is None:
                    return []
                result = self._start(proof, now)
            else:
                proof = self.current
                latest = self.proofs.get(proof.identifier)
                if not latest or latest.payload != proof.payload or not self._fresh(proof.generation):
                    result = "superseded"
                else:
                    result = self._inspect_link(now)
        except PlaywrightError:
            self.adapter.check_halted()
            result = "browser_read_failed"
        if result is None:
            return []
        self.adapter.check_halted()
        tiles = self.source.tile_detection
        if result == "card_removed" and tiles and tiles.vectors:
            tiles.drain_vectors()
            if any(view.tracker.ready_vectors for view in tiles.rotation):
                # The time-bounded drain may leave responses unread. Revisit
                # the live link on another tick instead of assuming absence.
                return []
        self.close()
        self.adapter.check_halted()
        self.current = None
        confirmed = False
        identifier = proof.identifier
        if result == "card_removed":
            # Never close an ID that arrived during the tab's final UI check.
            if tiles and tiles.vectors and any(view.tracker.ready_vectors for view in tiles.rotation):
                result = "superseded"
            elif identifier not in self._positive_ids() and self.state.absent.get(identifier, 0) >= self.threshold:
                confirmed = self.state.mark_removed(identifier, proof.payload, proof.observed_at, proof.generation)
        if result in ("card_open", "card_removed", "superseded", "invalid_target"):
            self._cancel(identifier)
        else:
            self.retry_at[identifier] = now + LINK_RETRY
        LOG.info("marker_removal_public_link trfev=%s confirmed=%s reason=%s elapsed_s=%.1f queued=%d",
                 identifier, confirmed, result, now - self.started, len(self.proofs))
        if confirmed:
            LOG.info("live_marker_removal_confirmed trfev=%s generation=%s background=True",
                     identifier, proof.generation.isoformat())
            return [identifier]
        return []
