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

from .geo import OVERVIEW_CITY_MARGIN_M, distance_m, vector_margin_m, verified_overview_location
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
    def __init__(self, source, state, processor, ready, accept, detail_jobs, *, pending=None, on_refined=None,
                 rejection=None):
        self.source = source
        self.state = state
        self.processor = processor
        self.ready = ready
        self.accept = accept
        self.detail_jobs = detail_jobs
        self.pending = pending
        self.on_refined = on_refined
        self.rejection = rejection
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
        if tracker.note_decoded(key, version, generation):
            LOG.info("vector_view_complete view=%s version=%s decoded=%d age_s=%.2f", view.name, version,
                     len(tracker.watch_images), timing.received - generation.timestamp())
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
        # A tile can repeat one ID per lane. Keep one feature per distinct
        # point, preserving all positive IDs for the photo queue above.
        grouped = {}
        for event in events:
            grouped.setdefault(event.identifier, {}).setdefault((event.x, event.y), event)
        positions = [tuple(group.values()) for group in grouped.values()]
        self.waiting[slot] = (view, response.request, generation, finished, signal, positions)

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
            for positions in events:
                event = positions[0]
                try:
                    active = None
                    if self.state.has_seen(event.identifier):
                        if self.pending is None or self.on_refined is None:
                            continue
                        active = self.pending(event.identifier)
                        if active is None or not self._can_refine(active, event.identifier, generation):
                            continue
                    # The same ID can be suppressed in both z12 and z13
                    # imagery. The typed feature carries its own point and
                    # two matching IDs, independent of symbol placement.
                    self._offer(key, event, dict(signal, feature_index=event.feature_index),
                                generation, view, request, active, positions[1:])
                except (sqlite3.Error, PlaywrightError) as error:
                    self.source.controller.adapter.check_halted()
                    LOG.warning("vector_deferred view=%s error=%s", view.name, type(error).__name__)
                    retry.append(positions)
            if retry:
                self.waiting[slot] = (view, request, generation, finished, signal, retry)
            else:
                del self.waiting[slot]

    def _can_refine(self, active, identifier, generation):
        if (active.get("trfev") != identifier or active.get("origin") != "live"
                or active.get("source") != "yandex_live" or active.get("confirmed") is not True
                or active.get("observation_valid") is not True or active.get("status") == "REMOVED"
                or active.get("event_status") == "REMOVED"):
            return False
        try:
            previous = datetime.fromisoformat(active["road_event_generation"])
            if evidence := active.get("boundary_check"):
                previous = max(previous, datetime.fromisoformat(evidence["generation"]))
            city = self.source.road_event_generation
            return generation >= previous and (city is None or generation >= city)
        except (KeyError, ValueError, TypeError):
            return False

    def _offer(self, key, event, signal, generation, view, request, active=None, alternatives=()):
        source = self.source
        area, = source.coverage_ids
        point = tile_point(key, event)
        coords = asdict(point)
        if (not area.startswith("overview:") or not source.profile.overview.contains(coords)
                or not view.bounds.contains(coords) or not source.overview_filter(point)):
            return
        signal["point"] = coords
        radius = OVERVIEW_CITY_MARGIN_M if alternatives else vector_margin_m(key.z, point.latitude)
        location = Location(None, point, "map_overview_projection", "approximate", radius)
        if active is not None:
            old = active.get("location") or {}
            # Reconsider a coarse card only. Do not move an explicit location,
            # a confirmed close-up, or an ID that shifted to an unrelated road.
            if (not isinstance(old, dict) or old.get("method") not in (None, "map_overview_projection")
                    or not isinstance(active.get("card"), dict) or active["card"].get("coordinates")):
                return
            previous = old.get("coordinates") or active.get("overview_point")
            accuracy = old.get("accuracy_m") or OVERVIEW_CITY_MARGIN_M
            if (not verified_overview_location({**active, "overview_point": previous})
                    or type(accuracy) not in (int, float) or not radius < accuracy <= OVERVIEW_CITY_MARGIN_M
                    or distance_m((point.latitude, point.longitude),
                                  (previous["latitude"], previous["longitude"])) > accuracy):
                return
        url = source.profile.url + "?" + urlencode({
            "ll": f"{point.longitude:.7f},{point.latitude:.7f}", "trfev": event.identifier, "z": key.z})
        if trfev_from_url(url) != event.identifier:
            return
        card = {"title": "ДТП", "description": event.description, "shown_time": None,
                "source": None, "address": None, "coordinates": None}
        reply = {"status": "ok", "trfev": event.identifier, "card": card, "event_url": url,
                 "overview_point": coords, "map_observation": {
                     "vector": True, "detail_only": True, "zoom": key.z}}
        if not alternatives:
            reply["map_observation"]["vector_point"] = {
                "trfev": event.identifier, "tile_x": key.x, "tile_y": key.y, "x": event.x, "y": event.y}
        observation = {"observed_at": signal["received_at"], "area_id": area, "origin": "live",
                       "data_freshness": "confirmed", "road_event_generation": generation.isoformat(),
                       "vector_signal": signal}
        candidate = {**reply, **observation, "location": asdict(location), "source": source.name,
                     "confirmed": True, "observation_valid": True}
        rejected = not self.accept(candidate) or any(
            not self._compatible_alternative(candidate, key, alternate, view) for alternate in alternatives)
        reason = None
        if rejected:
            self.state.remember_initial_vector(event.identifier, signal)
            LOG.info("vector_needs_card view=%s trfev=%s", view.name, event.identifier)
            if alternatives or self.rejection is None:
                return
            reason = self.rejection("live:" + event.identifier, candidate)
            # A single typed point whose error circle crosses the boundary
            # can start verification before its icon becomes clickable. A
            # conflicting or exterior point cannot create a new outbox row.
            if active is None and (reason != "live_boundary_uncertain" or self.pending is None
                                   or self.on_refined is None or radius >= OVERVIEW_CITY_MARGIN_M
                                   or (source.road_event_generation is not None
                                       and generation < source.road_event_generation)):
                return
        adapter = source.controller.adapter
        adapter.require_event_access()
        page = request.frame.page
        if page.is_closed() or adapter._tiles_for_page(page) is not view.tracker:
            return
        adapter.check_access(page)
        if not view.tracker.vector_current(key, request) or not self.ready():
            return
        if active is not None:
            # The old card is already in both databases. Preserve its time
            # and text and refresh only on a current positive observation.
            if self.pending(event.identifier) != active or not self._can_refine(active, event.identifier, generation):
                return
            if rejected:
                if reason in ("outside_live_boundary", "live_boundary_uncertain"):
                    evidence = dict(generation=generation.isoformat(), received_at=signal["received_at"],
                                    point=coords, radius_m=radius, reason=reason, zoom=key.z,
                                    proof=reply["map_observation"]["vector_point"])
                    if self.state.note_boundary_check(active, evidence):
                        LOG.info("vector_boundary_wait view=%s trfev=%s reason=%s radius_m=%d",
                                 view.name, event.identifier, reason, radius)
                return
            # Missing fields merge with the existing card. Replaying a
            # relative shown_time would falsely reset its card_time_read_at.
            if active["card"].get("description"):
                reply["card"]["description"] = None
            prior_view = active.get("map_observation") or {}
            # ParserState marks the first accepted replacement of an uncertain
            # sector card for Processor._register_observation to publish itself.
            sector_handoff = (prior_view.get("detail_only") is True
                              and prior_view.get("needs_overview_location") is True)
            self.processor.record_detail_card(reply, source.name, observation, location, None)
            updated = self.state.active_event(event.identifier)
            if updated is not None and self.accept(updated):
                if not sector_handoff:
                    self.on_refined(updated)
                self.state.queue_detail_preview(event.identifier)
                self.detail_jobs.note_sector_confirmation(event.identifier)
                LOG.info("vector_boundary_refined view=%s trfev=%s version=%s accuracy_m=%d",
                         view.name, event.identifier, signal["version"], radius)
            return
        if self.processor.record_detail_card(reply, source.name, observation, location, None):
            if rejected:
                # The normal confirmation callback queues this as unsent.
                # Only a subsequent accepted point can promote it to text.
                waiting = self.pending(event.identifier)
                if waiting is not None and self.detail_jobs.request_location(waiting):
                    LOG.info("vector_boundary_started view=%s trfev=%s radius_m=%d",
                             view.name, event.identifier, radius)
                return
            LOG.info("vector_registered view=%s trfev=%s version=%s received_at=%s",
                     view.name, event.identifier, signal["version"], signal["received_at"])
            self.state.queue_detail_preview(event.identifier)
            self.detail_jobs.note_sector_confirmation(event.identifier)

    def _compatible_alternative(self, candidate, key, alternate, view):
        # A conflicting set can only use the original coarse allowance, and
        # only when every position independently passes the city checks.
        point = tile_point(key, alternate)
        coords = asdict(point)
        original = candidate["overview_point"]
        return (self.source.profile.overview.contains(coords) and view.bounds.contains(coords)
                and self.source.overview_filter(point)
                and distance_m((point.latitude, point.longitude),
                               (original["latitude"], original["longitude"])) <= OVERVIEW_CITY_MARGIN_M
                and self.accept({**candidate, "overview_point": coords,
                                 "location": {**candidate["location"], "coordinates": coords}}))
