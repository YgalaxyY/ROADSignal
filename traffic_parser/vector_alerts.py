"""Use the road-event objects already delivered to the owner's map.

No separate HTTP client or URL replay. A positive point may start a delivery.
An empty or unknown vector tile never supplies evidence for removal.
"""

import logging
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlencode

from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.probe import Coordinates, Location, trfev_from_url

from .geo import OVERVIEW_CITY_MARGIN_M
from .layer_clock import LayerClock
from .road_event_tiles import fractional_row
from .road_event_vector import decode_events


LOG = logging.getLogger(__name__)
MAX_SIGNAL_AGE = timedelta(minutes=4)
MAX_LOCAL_DELAY = 30
# The two paced camera moves at startup can occupy the entire local
# processing budget. Allow one short handoff to the initial delivery queue.
PROJECTION_HANDOFF_SECONDS = 5


def tile_point(key, event):
    """Invert the map's ellipsoidal Mercator row, not the screenshot projection."""
    side = 1 << key.z
    row = key.y + event.y / 256
    low, high = -86., 86.
    for _ in range(32):
        middle = (low + high) / 2
        if fractional_row(middle, side) > row:
            low = middle
        else:
            high = middle
    return Coordinates((low + high) / 2, (key.x + event.x / 256) * 360 / side - 180)


class VectorAlerts:
    def __init__(self, source, state, processor, ready, accept, detail_jobs):
        self.source = source
        self.state = state
        self.processor = processor
        self.ready = ready
        self.accept = accept
        self.detail_jobs = detail_jobs
        self.waiting = {}
        self.latest = {}
        self.last_layer = {}
        self.initial_city_layer = None
        self.clock = LayerClock()
        self.positives = {}
        self.errors = 0

    def receive(self, view):
        tracker = view.tracker
        key, (version, response, timing) = tracker.ready_vectors.popitem(last=False)
        finished = timing.finished_monotonic
        slot = (view.name, key)
        self.waiting.pop(slot, None)
        try:
            generation = datetime.strptime(version, "%Y.%m.%d.%H.%M.%S").replace(tzinfo=timezone.utc)
            if view.name == "city" and self.initial_city_layer is None:
                self.initial_city_layer = generation
            if not self._fresh(slot, generation, finished):
                tracker.vector_counts["stale"] += 1
                view.vector_outcomes[key] = version + "/stale"
                return
            read_started = monotonic()
            data = response.body()
            self.source.controller.adapter.check_halted()
            if not tracker.vector_current(key, response.request):
                tracker.vector_counts["superseded"] += 1
                view.vector_outcomes[key] = version + "/superseded"
                return
            decode_started = monotonic()
            events = decode_events(data)
            decoded = monotonic()
        except (ValueError, PlaywrightError) as error:
            self.source.controller.adapter.check_halted()
            tracker.vector_counts["invalid"] += 1
            view.vector_outcomes[key] = "invalid"
            self.errors += 1
            if self.errors <= 3 or self.errors % 100 == 0:
                LOG.warning("vector_skip view=%s error=%s count=%d", view.name, type(error).__name__, self.errors)
            return
        # East and west request some of the same z13 tiles, but have
        # different bounds and independent request lifetimes. One window
        # cannot supersede the other's pending observation.
        tracker.vector_counts["positive" if events else "empty"] += 1
        self.latest[slot] = generation
        view.vector_outcomes[key] = f"{version}/{len(events)}"
        # A seen ID still matters to a waiting photo. Keep at most one
        # positive set per camera and tile, never a request, response or body.
        if events:
            self.positives[slot] = (generation, frozenset(e.identifier for e in events))
        else:
            self.positives.pop(slot, None)
        first = generation > self.last_layer.get(view.name, datetime.min.replace(tzinfo=timezone.utc))
        if not first and not events:
            return
        elapsed = decoded - finished
        tile = f"{key.z}/{key.x}/{key.y}"
        fields = timing.fields(read_started_at=read_started, decode_started_at=decode_started, decoded_at=decoded)
        times = " ".join(f"{name}={value}" for name, value in fields.items())
        if first:
            self.last_layer[view.name] = generation
            age = timing.received - generation.timestamp()
            self.clock.observe(view.name, generation, finished, age)
            LOG.info("vector_layer view=%s version=%s age_at_receipt_s=%.2f read_ms=%d tile=%s count=%d %s",
                     view.name, version, age, round(1000 * elapsed), tile, len(events), times)
        if not events:
            return
        signal = {"view": view.name, "version": version, "zoom": key.z, "tile": tile, **fields}
        LOG.info("vector_accident view=%s version=%s count=%d read_ms=%d tile=%s %s ids=%s",
                 view.name, version, len(events), round(1000 * elapsed), tile, times,
                 ",".join(e.identifier[:13] for e in events))
        self.waiting[slot] = (view, response.request, generation, finished, signal, events)

    def _fresh(self, slot, generation, finished):
        delay_limit = MAX_LOCAL_DELAY
        if (slot[0] == "city" and generation == self.initial_city_layer
                and self.last_layer.get("city", generation) == generation
                and self.source.controller.adapter.grid_projection_verified is True):
            delay_limit += PROJECTION_HANDOFF_SECONDS
        return (monotonic() - finished <= delay_limit
                and timedelta() <= datetime.now(timezone.utc) - generation <= MAX_SIGNAL_AGE
                and generation >= self.latest.get(slot, generation))

    def photo_candidates(self):
        """Prioritize a public-link check only. Never infer a removal here."""
        now = datetime.now(timezone.utc)
        return {identifier for generation, identifiers in self.positives.values()
                if timedelta() <= now - generation <= MAX_SIGNAL_AGE
                for identifier in identifiers}

    def flush(self):
        for slot, (view, request, generation, finished, signal, events) in list(self.waiting.items()):
            key = slot[1]
            if not view.tracker.vector_current(key, request) or not self._fresh(slot, generation, finished):
                del self.waiting[slot]
                continue
            if not self.ready() or len(self.source.coverage_ids) != 1:
                continue
            age = monotonic() - finished
            if age > MAX_LOCAL_DELAY:
                LOG.info("vector_projection_handoff view=%s age_s=%.3f count=%d", view.name, age, len(events))
            retry = []
            for event in events:
                try:
                    if self.state.has_seen(event.identifier):
                        continue
                    # The same ID can be suppressed in both z12 and z13
                    # imagery. The typed feature carries its own point and
                    # two matching IDs, independent of symbol placement.
                    self._offer(key, event, dict(signal, feature_index=event.feature_index),
                                generation, view, request)
                except (sqlite3.Error, PlaywrightError) as error:
                    self.source.controller.adapter.check_halted()
                    LOG.warning("vector_deferred view=%s error=%s", view.name, type(error).__name__)
                    retry.append(event)
            if retry:
                self.waiting[slot] = (view, request, generation, finished, signal, retry)
            else:
                del self.waiting[slot]

    def _offer(self, key, event, signal, generation, view, request):
        source = self.source
        area, = source.coverage_ids
        point = tile_point(key, event)
        coords = asdict(point)
        if (not area.startswith("overview:") or not source.profile.overview.contains(coords)
                or not view.bounds.contains(coords) or not source.overview_filter(point)):
            return
        # A map-layer position is approximate. Keep the existing location
        # checks and let the usual card/photo pipeline refine it by ID.
        location = Location(None, point, "map_overview_projection", "approximate", OVERVIEW_CITY_MARGIN_M)
        url = source.profile.url + "?" + urlencode({
            "ll": f"{point.longitude:.7f},{point.latitude:.7f}", "trfev": event.identifier, "z": key.z})
        if trfev_from_url(url) != event.identifier:
            return
        card = {"title": "ДТП", "description": event.description, "shown_time": None,
                "source": None, "address": None, "coordinates": None}
        reply = {"status": "ok", "trfev": event.identifier, "card": card, "event_url": url,
                 "overview_point": coords, "map_observation": {
                     "vector": True, "detail_only": True, "zoom": key.z}}
        observation = {"observed_at": signal["received_at"], "area_id": area, "origin": "live",
                       "data_freshness": "confirmed", "road_event_generation": generation.isoformat(),
                       "vector_signal": signal}
        candidate = {**reply, **observation, "location": asdict(location), "source": source.name,
                     "confirmed": True, "observation_valid": True}
        if not self.accept(candidate):
            self.state.remember_initial_vector(event.identifier, signal)
            LOG.info("vector_needs_card view=%s trfev=%s", view.name, event.identifier)
            return
        adapter = source.controller.adapter
        adapter.require_event_access()
        page = request.frame.page
        if page.is_closed() or adapter._tiles_for_page(page) is not view.tracker:
            return
        adapter.check_access(page)
        if not view.tracker.vector_current(key, request) or not self.ready():
            return
        if self.processor.record_detail_card(reply, source.name, observation, location, None):
            LOG.info("vector_registered view=%s trfev=%s version=%s received_at=%s",
                     view.name, event.identifier, signal["version"], signal["received_at"])
            self.state.queue_detail_preview(event.identifier)
            self.detail_jobs.note_sector_confirmation(event.identifier)
