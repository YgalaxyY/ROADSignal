"""Run ROADSignal on a local source or a configured Yandex Maps profile."""

import argparse
import json
import logging
import math
import sqlite3
import statistics
import sys
import time
from collections import defaultdict, deque
from contextlib import ExitStack
from dataclasses import asdict, replace
from hashlib import sha256
from itertools import cycle as repeat
from pathlib import Path

import cv2 as cv
import numpy as np
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.core import CycleConfig, DetectorConfig, Processor, SourceHalted, monitor
from experiments.traffic_canvas.coverage import Bounds
from experiments.traffic_canvas.probe import decode_image
from experiments.traffic_canvas.state import event_store

from .browser import Measurements, NavigationHTTPError, network_error_code, open_controller
from .card_text import russian_card_text
from .detail_jobs import CityDetailJobs
from .history import ParserState, utc_now
from .live_profile import VIEW_MIN_INTERVAL_MS, LiveProfile
from .overview_archive import CityOverviewArchive
from .removal_watch import RemovalWatch
from .sector_refine import MAX_QUEUED
from .tile_detection import TileDetection
from .vector_alerts import VectorAlerts
from .sources import CITY_SCENARIO, DEFAULT_REPLAY_MANIFEST, PILOT, REPLAY_RECORDING_DIR, pilot_steps, plan_report
from .yandex import ROAD_EVENT_MAX_AGE, YandexMapAdapter, YandexMapsSource


DEFAULT_TEMPLATE = REPLAY_RECORDING_DIR / "template-light.png"
LOG = logging.getLogger(__name__)


def emit(record):
    print(json.dumps(record, ensure_ascii=False), flush=True)


def emit_text(record):
    if record["kind"] == "cycle":
        print(f"{record['cycle']} · {record['frame']} · {record['status']} · "
              f"кандидаты {len(record['candidates'])} · новые {record['new']} · {record['ms']['total']} мс", flush=True)
    elif record["kind"] == "new_event":
        card = record["card"]
        if record.get("source") in {"yandex_live", "yandex_diagnostic"}:
            card = russian_card_text(card)
        location = record["location"] or {}
        place = location.get("address") or card.get("address")
        if not place and (point := location.get("coordinates")):
            place = f"{point['latitude']:.6f}, {point['longitude']:.6f}"
            if location.get("accuracy") == "unknown":
                place += " (точность неизвестна)"
        if place and location.get("accuracy") == "approximate":
            place += " (приблизительно)"
        lines = [card["title"], f"Место · {place or 'точное место неизвестно'}"]
        if card.get("description"):
            lines.append(card["description"])
        if card.get("shown_time"):
            lines.append(f"Время на карте · {card['shown_time']}")
        if record.get("event_url"):
            lines.append(f"Открыть на карте · {record['event_url']}")
        for line in lines:
            print("".join(character for character in line if character.isprintable()), flush=True)
    else:
        emit(record)


def diagnostics(directory, sequence, snapshot, candidates):
    if snapshot.png is None:
        return
    (directory / f"{sequence:04d}-raw.png").write_bytes(snapshot.png)
    if not snapshot.available:
        return
    overlay = cv.imdecode(np.frombuffer(snapshot.png, dtype=np.uint8), cv.IMREAD_COLOR)
    for hit in candidates:
        if hit.width and hit.height:
            top_left = hit.x - hit.width // 2, hit.y - hit.height // 2
            bottom_right = top_left[0] + hit.width - 1, top_left[1] + hit.height - 1
            cv.rectangle(overlay, top_left, bottom_right, (0, 40, 255), 2)
        else:
            cv.circle(overlay, (hit.x, hit.y), 14, (0, 40, 255), 2)
        cv.putText(overlay, f"{hit.score:.3f}", (hit.x + 15, max(hit.y - 4, 10)),
                   cv.FONT_HERSHEY_SIMPLEX, 0.4, (0, 40, 255), 1, cv.LINE_AA)
    encoded, data = cv.imencode(".png", overlay)
    if not encoded:
        raise ValueError("Не удалось сохранить диагностическое изображение.")
    (directory / f"{sequence:04d}-candidates.png").write_bytes(data.tobytes())


def initial_city_ids(source, result, full_frame, status):
    """Return all ID evidence for a clean baseline, or None for an incomplete pass."""
    if (not full_frame or status not in ("empty", "events") or source.deferred_candidates
            or result["invalidated_reads"] or result["unknown"] or result["read_errors"]
            or result["delivery_errors"] or not (source.snapshot.camera or {}).get("overview_projection_verified")):
        return None
    accounted = len(result["events"]) + source.rejected + source.cached_candidates + source.outside_candidates
    if accounted != len(source.candidates):
        return None
    identifiers = set(result["observed_ids"])
    for marker in source.confirmed_overview_markers.values():
        if not source.marker_checked_on_current_layer(marker):
            return None
        identifiers.add(marker.identifier)
    return identifiers


def run(source, detector, cycle_config, state_path, output_directory=None, output=emit, *, bounds=None,
        max_errors=5, diagnostic_limit=40, startup_ms=None, stop_event=None, quiet_first_pass=False,
        on_reobserved=None, retry_pending_details=None, force_reobserve=None, on_confirmed=None,
        fast_overview_preview=None, waiting_detail_ids=None, photo_location=None, sector_profile=None,
        sector_needs_location=None, save_sector_reference=False, first_delivery_pending=None, first_delivery_ready=None,
        vector_alerts=False, vector_rejection=None):
    if output_directory is not None:
        output_directory.mkdir(parents=True, exist_ok=True)
    timings = source.timings
    summary = {"kind": "summary", "source": source.name, "cycles": 0, "new": 0,
               "duplicates": 0, "unavailable": 0, "read_errors": 0, "delivery_errors": 0,
               "candidates": 0, "cached_candidates": 0, "confirmed": 0, "started_at": utc_now(), "last_success_at": None,
               "last_successful_frame_at": None, "consecutive_unavailable": 0, "consecutive_read_failures": 0,
               "consecutive_failed_cycles": 0, "startup_ms": startup_ms}
    measurements = defaultdict(lambda: deque(maxlen=256))
    last_removal_attempt = None
    first_empty_frame = None
    pending_presence_check = True
    removals = None
    paced_overview = fast_overview_preview is not None and isinstance(source, YandexMapsSource)
    city_archive = None
    startup_order = None

    def detect(image):
        nonlocal pending_presence_check, startup_order
        source.candidates = timings.measure("detect", detector, image)
        if isinstance(source, YandexMapsSource):
            partial = source.overview_card_box is not None
            if partial:
                source.candidates = [hit for hit in source.candidates if not source.overview_card_covers(
                    (hit.x, hit.y), radius=max(hit.width or 18, hit.height or 18) / 2 + 5,
                )]
            generation = source.road_event_generation
            fresh_batch = (not partial and generation is not None
                           and (source.area_id, generation) != last_removal_attempt)
            pending_presence_check = fresh_batch and removals is None
            if pending_presence_check and paced_overview and source.profile.overview is not None:
                cached = source.cached_overview_ids(source.candidates, image)
                # All hits are potential neighbours here. The exact removal check still requires confirmed reads.
                controls = [{"x": hit.x, "y": hit.y} for hit in source.candidates]
                pending_presence_check = state.has_missing_overview_event(
                    source.area_id, source.profile.overview, cached,
                    lambda event: source.absence_visible(event, controls, empty_overview=not cached),
                )
                if not pending_presence_check:
                    state.absent.clear()
            ready_for_recheck = not paced_overview or source.controller.adapter.action_ready(time.monotonic())
            explicit_recheck = on_reobserved is not None or (ready_for_recheck and force_reobserve is not None
                                                            and force_reobserve())
            old_positions = ()
            if (paced_overview and not partial and generation is not None
                    and len(source.candidates) > 1 and not source.overview_recent_attempts
                    and source.snapshot.camera.get("overview_projection_verified")):
                camera = source.snapshot.camera
                geometry = (source.area_id, camera["center"], camera["zoom"], camera["capture_box_css"])
                if startup_order is None:
                    positions = state.recent_city_positions(source.area_id, source.snapshot, ROAD_EVENT_MAX_AGE)
                    startup_order = (geometry, source.snapshot.captured_monotonic, positions)
                    LOG.info("overview_startup_read_order matched=%d candidates=%d",
                             sum((hit.x, hit.y) in positions for hit in source.candidates), len(source.candidates))
                elapsed = source.snapshot.captured_monotonic - startup_order[1]
                if geometry == startup_order[0] and elapsed < 2 * source.profile.min_interval_ms / 1000:
                    old_positions = startup_order[2]
            selected = source.select_candidates(
                source.candidates, image, retry_details if retry_pending_details is not None else None,
                force_reobserve=explicit_recheck or pending_presence_check, limit_detail_rechecks=on_confirmed is not None,
                paced=paced_overview, reuse_batch=paced_overview and pending_presence_check and not explicit_recheck,
                startup_positions=old_positions,
            )
            if city_archive is not None and not partial and source.coverage_ids == {source.area_id}:
                city_archive.observe(source.snapshot, source.area_id, generation, source.road_event_layer,
                                     source.candidates, selected)
            return selected
        return source.candidates

    with event_store(state_path) as db, ExitStack() as cleanup:
        state = ParserState(db, timings, source.name)
        city_overview = isinstance(source, YandexMapsSource) and source.profile.overview is not None
        verified_areas = state.successful_areas()
        covered = verified_areas if quiet_first_pass else None
        initial_vector_cutoffs = {}
        recovery_area = None
        recovery_batches = None
        recovery_candidates = deque()
        detail_jobs = None
        if paced_overview and waiting_detail_ids is not None and photo_location is not None:
            if source.profile.overview is not None and source.profile.camera.zoom in (11, 12):
                try:
                    city_archive = CityOverviewArchive(state_path)
                except (RuntimeError, OSError) as error:
                    LOG.warning("city_frame_archive_start_failed error=%s · "
                                "городской монитор продолжает работу без архива кадров", type(error).__name__)
                else:
                    cleanup.callback(city_archive.close)
            detail_jobs = CityDetailJobs(source, state, waiting_detail_ids, photo_location, stop_event,
                                         sector_profile=sector_profile, enable_refinement=sector_needs_location is not None,
                                         reference_path=state_path if save_sector_reference else None,
                                         first_delivery_pending=first_delivery_pending)
            cleanup.callback(detail_jobs.close)
            if source.profile.overview is not None and source.profile.camera.zoom in (11, 12):
                source.tile_detection = TileDetection(source, detector, detail_jobs.sector)
                cleanup.callback(setattr, source, "tile_detection", None)
                cleanup.callback(source.tile_detection.close)
                if bounds is None:
                    removals = RemovalWatch(source, state)
                    cleanup.callback(removals.close)
            if detail_jobs.sector is not None:
                cleanup.callback(detail_jobs.sector.close_archives)
            source.background_before_city = detail_jobs.background_before_city
            cleanup.callback(setattr, source, "background_before_city", None)
            if sector_profile is not None or sector_needs_location is not None:
                source.service_before_capture = detail_jobs.service_before_capture
                cleanup.callback(setattr, source, "service_before_capture", None)
                source.sector_has_priority = detail_jobs.sector_has_priority
                source.sector_before_city = detail_jobs.sector_before_city
                source.first_delivery_before_city = detail_jobs.first_delivery_before_city
                cleanup.callback(setattr, source, "sector_has_priority", None)
                cleanup.callback(setattr, source, "sector_before_city", None)
                cleanup.callback(setattr, source, "first_delivery_before_city", None)

        def coverage_ready():
            return covered is None or bool(source.coverage_ids and source.coverage_ids <= covered)

        def baseline_vector(event):
            # A tile can finish before the first full screenshot yet be decoded
            # only after the gate opens. Keep these IDs in history, silently.
            cutoff = initial_vector_cutoffs.get(event.get("area_id"))
            signal = event.get("vector_signal")
            return cutoff and signal and signal["received_at"] <= cutoff

        def publish(event):
            # A durable notification from an initialized area can survive a restart
            # whose first frame is unavailable. Use the event's area when draining it.
            area = event.get("area_id")
            initialized = covered is None or (area in covered if area else coverage_ready())
            if initialized and not baseline_vector(event):
                timings.measure("terminal", output, {"kind": "new_event", "source": source.name, **event})

        def request_city_location(event, *, recovering=False):
            if (detail_jobs is None or sector_needs_location is None or not coverage_ready()
                    or (stop_event is not None and stop_event.is_set())
                    or event.get("observation_valid") is not True
                    or (event.get("map_observation") or {}).get("detail_only") or not sector_needs_location(event)):
                return
            identifier = event["trfev"]
            if recovering:
                pending = first_delivery_pending or retry_pending_details
                if pending is None or pending(identifier) is not True:
                    return
            active = state.active_event(identifier)
            if active is not None and sector_needs_location(active):
                queued = detail_jobs.request_location(active)
                if queued and not recovering and detail_jobs.sector is not None:
                    detail_jobs.sector.prefer_boundary_view(active)

        def recover_boundary_locations(frame_at, full):
            nonlocal recovery_area, recovery_batches
            if first_delivery_pending is None or sector_needs_location is None:
                return
            if first_delivery_ready is not None and not first_delivery_ready():
                recovery_area = recovery_batches = None
                recovery_candidates.clear()
                return
            if not full or not coverage_ready() or (stop_event is not None and stop_event.is_set()):
                return
            if source.area_id != recovery_area:
                recovery_area = source.area_id
                recovery_candidates.clear()
                recovery_batches = state.recent_overview_batches(recovery_area, frame_at, ROAD_EVENT_MAX_AGE, MAX_QUEUED)
            if not detail_jobs.refinement.has_room():
                return
            if not recovery_candidates and recovery_batches is not None:
                recent = next(recovery_batches, None)
                if recent is None:
                    recovery_batches = None
                else:
                    recovery_candidates.extend(event["trfev"] for event in recent if sector_needs_location(event))
            while recovery_candidates and detail_jobs.refinement.has_room():
                identifier = recovery_candidates[0]
                pending = first_delivery_pending(identifier)
                if pending is None:
                    return
                recovery_candidates.popleft()
                if pending:
                    active = state.active_event(identifier)
                    if active is not None and sector_needs_location(active):
                        detail_jobs.request_location(active, restoring=True)

        def publish_confirmed(event):
            if coverage_ready() and not baseline_vector(event):
                on_confirmed(event)
                if event.get("new") is True:
                    request_city_location(event)

        def background_refinement():
            return (sector_needs_location is not None and detail_jobs is not None
                    and detail_jobs.refinement is not None and detail_jobs.on_sector_location is not None)

        def retry_details(identifier):
            if background_refinement():
                budget = state.refinement_budget(identifier)
                if budget is not None and budget.status == "exhausted":
                    return False
            return (state.can_retry_details(identifier, overview_sufficient=fast_overview_preview is not None)
                    and retry_pending_details(identifier))

        retry_delay = 0.0
        sleep = time.sleep if stop_event is None else stop_event.wait

        def wait(seconds):
            nonlocal retry_delay
            delay = max(seconds, retry_delay)
            wake_on_layer = cycle_config.cycles is None and retry_delay == 0
            retry_delay = 0.0
            if isinstance(source, YandexMapsSource):
                source.wait_between_views(delay, stop_event, wake_on_layer=wake_on_layer)
            else:
                sleep(delay)

        def defer_enrichment():
            if not paced_overview:
                return False
            # The dedicated window owns every attempt, including cooldown,
            # exhaustion and recovery. A quiet queue must not let the old
            # blocking zoom navigate the city page away from the next incident.
            if background_refinement():
                return True
            return (source.deferred_candidates > 0 or source.overview_recheck_due(time.monotonic())
                    or source.parked_overview_card is not None
                    or (detail_jobs and detail_jobs.refinement and detail_jobs.refinement.due))

        processor = Processor(detect, state, publish, bounds, measure=timings.measure,
                              enrich_new=coverage_ready if retry_pending_details is not None else None,
                              retry_details=retry_details if retry_pending_details is not None else None,
                              record_detail_attempt=state.record_detail_attempt if isinstance(source, YandexMapsSource) else None,
                              on_confirmed=publish_confirmed if on_confirmed is not None else None,
                              enrichment_limit=1 if on_confirmed is not None else None,
                              fast_overview_preview=fast_overview_preview,
                              defer_enrichment=defer_enrichment)
        if paced_overview and on_confirmed is not None:
            if (vector_alerts and source.tile_detection is not None and detail_jobs is not None
                    and source.overview_filter is not None and fast_overview_preview is not None):
                def vector_ready():
                    return (coverage_ready() and (stop_event is None or not stop_event.is_set())
                            and (first_delivery_ready is None or first_delivery_ready()))

                def pending_boundary(identifier):
                    if (first_delivery_pending is None or sector_needs_location is None
                            or first_delivery_pending(identifier) is not True):
                        return None
                    active = state.active_event(identifier)
                    if active is not None and sector_needs_location(active):
                        return active
                    return None

                source.tile_detection.enable_vectors(VectorAlerts(
                    source, state, processor, vector_ready, fast_overview_preview, detail_jobs,
                    pending=pending_boundary, on_refined=publish_confirmed, rejection=vector_rejection))
                source.layer_clock = source.tile_detection.vectors.clock
                LOG.info("vector_monitor_enabled views=%s", ",".join(source.tile_detection.views))

            def record_detail_card(reply, observation, location, preview):
                if not coverage_ready() or state.has_seen(reply["trfev"]):
                    return False
                return processor.record_detail_card(reply, source.name, observation, location, preview)

            def publish_refined_location(event, location):
                if ((stop_event is not None and stop_event.is_set()) or not coverage_ready()):
                    return False
                return processor.publish_refined_location(event, location)

            if detail_jobs is not None and (sector_profile is not None or sector_needs_location is not None):
                def accept_boundary_location(event, location):
                    if first_delivery_pending is not None and first_delivery_pending(event["trfev"]) is not True:
                        return False
                    active = state.active_event(event["trfev"])
                    if active is None:
                        return False
                    if fast_overview_preview(active):
                        publish_confirmed(active)
                    elif not publish_refined_location(active, location):
                        return False
                    state.queue_detail_preview(active["trfev"])
                    return True

                detail_jobs.on_sector_location = accept_boundary_location

            if sector_profile is not None and detail_jobs is not None:
                def record_sector_card(reply, observation, location):
                    identifier = reply["trfev"]
                    if (not coverage_ready() or (stop_event is not None and stop_event.is_set())
                            or not state.sector_after_removal(identifier, observation["road_event_generation"])):
                        return False
                    prior = state.active_event(identifier)

                    def after_sector_card(event):
                        active = state.active_event(identifier)
                        if active is not None and fast_overview_preview(active):
                            detail_jobs.note_sector_confirmation(identifier)
                            if prior is not None and (not fast_overview_preview(prior) or (
                                    first_delivery_pending is not None and first_delivery_pending(identifier) is True)):
                                publish_confirmed(active)
                            state.queue_detail_preview(identifier)
                        elif sector_needs_location is not None and sector_needs_location(event):
                            detail_jobs.request_location(event)

                    return processor.record_detail_card(reply, source.name, observation, location, None,
                                                        after_record=after_sector_card)

                source.on_sector_card = record_sector_card
                cleanup.callback(setattr, source, "on_sector_card", None)

            source.on_detail_card = record_detail_card
            source.on_detail_location = publish_refined_location
            cleanup.callback(setattr, source, "on_detail_card", None)
            cleanup.callback(setattr, source, "on_detail_location", None)
        for cycle, name, result in monitor(source, processor, cycle_config, sleep=wait, stop_event=stop_event):
            snapshot = source.snapshot
            candidate_count = len(source.candidates)
            cached_candidates = source.cached_candidates if city_overview else 0
            deferred_candidates = source.deferred_candidates if city_overview else 0
            outside_candidates = source.outside_candidates if city_overview else 0
            selected_candidates = getattr(source, "selected_candidates", None) if city_overview else None
            attempted_candidates = (candidate_count - cached_candidates - outside_candidates
                                    if selected_candidates is None else selected_candidates)
            read_failed = result["available"] and 0 < result["read_errors"] == attempted_candidates
            partial_overview = isinstance(source, YandexMapsSource) and source.overview_card_box is not None
            resting_overview = snapshot.error == "OverviewCardCleanupPending"
            if resting_overview:
                status = "loading"
            elif not result["available"]:
                status = "unavailable"
            elif read_failed:
                status = "read_error"
            elif result["read_errors"] or result["delivery_errors"]:
                status = "degraded"
            else:
                status = "events" if result["events"] or cached_candidates or deferred_candidates else "empty"
            area_status = None if partial_overview or resting_overview else status
            full_frame = bool(city_overview and result["available"] and not partial_overview
                              and snapshot.application_ready and snapshot.data_freshness == "confirmed"
                              and source.coverage_ids == {source.area_id})
            if city_overview:
                initial_ids = None
                if source.area_id not in verified_areas and bounds is None:
                    initial_ids = initial_city_ids(source, result, full_frame, area_status)
                recovered = timings.measure(
                    "sqlite", state.record_area, source.area_id, area_status,
                    frame_at=snapshot.observed_at or utc_now(), full_frame=full_frame,
                    deferred=deferred_candidates > 0, errors=status in ("unavailable", "degraded", "read_error"),
                    verify_initial=initial_ids is not None, observed_ids=initial_ids if quiet_first_pass and initial_ids else (),
                )
                if initial_ids is not None:
                    verified_areas.add(source.area_id)
                    if quiet_first_pass and recovered is None:
                        initial_vector_cutoffs[source.area_id] = snapshot.observed_at
                    LOG.info("city_initial_coverage_verified area=%s ids=%d restored=%d",
                             source.area_id, len(initial_ids), len(recovered or ()))
                    if recovered and on_confirmed is not None:
                        for event in recovered:
                            publish_confirmed(event)
            elif area_status is not None:
                timings.measure("sqlite", state.record_area, source.area_id, area_status)
                if covered is not None and status in ("empty", "events"):
                    covered.add(source.area_id)
            coverage_ids = source.coverage_ids if covered is not None else ()
            observed_ids = result["observed_ids"]
            removed_ids = []
            road_event_layer = None
            if removals is not None:
                road_event_layer = source.road_event_layer
                complete = (full_frame and status in ("empty", "events") and not result["invalidated_reads"]
                            and not result["unknown"] and not resting_overview)
                removals.observe(snapshot, observed_ids, complete)
                if stop_event is None or not stop_event.is_set():
                    removed_ids = timings.measure(
                        "removal", removals.tick, allow_start=complete and not result["notified"])
                if not partial_overview and not resting_overview:
                    source.update_removal_recheck(len(state.absent), source.road_event_generation is not None)
            elif isinstance(source, YandexMapsSource):
                road_event_layer = source.road_event_layer
                generation = source.road_event_generation
                complete_read = (not partial_overview and bounds is None and status in ("empty", "events")
                                 and snapshot.application_ready is True
                                 and source.coverage_ids == {source.area_id}
                                 and not (result["invalidated_reads"] or result["unknown"]))
                # The geographic filter excludes distant candidates, but they still block nearby
                # absence checks through the unfiltered source.candidates in absence_visible().
                empty_overview = (source.profile.overview is not None and status == "empty"
                                  and candidate_count == outside_candidates)
                if (paced_overview and full_frame and complete_read and empty_overview
                        and source.road_event_batch is not None):
                    # The first full tile batch can still show the basemap while Chrome paints the icons.
                    batch = source.area_id, generation, source.road_event_batch
                    if first_empty_frame is None or first_empty_frame[0] != batch:
                        first_empty_frame = batch, snapshot.captured_monotonic
                        LOG.info("overview_empty_awaiting_next_frame generation=%s", generation.isoformat())
                    if snapshot.captured_monotonic - first_empty_frame[1] < source.profile.frame_interval_ms / 1000:
                        pending_presence_check = False
                else:
                    first_empty_frame = None
                if (not partial_overview and not resting_overview
                        and (not complete_read or (generation is None and snapshot.data_freshness != "loading"))):
                    state.absent.clear()
                if (pending_presence_check and generation is not None and (observed_ids or cached_candidates or empty_overview)
                        and (source.area_id, generation) != last_removal_attempt):
                    confirmed_reads = sum(event.get("observation_valid") is True for event in result["events"])
                    controls = [marker for event in result["events"]
                                if (marker := (event.get("map_observation") or {}).get("marker_css")) is not None]
                    proof_ids = observed_ids
                    all_read = not cached_candidates and confirmed_reads == len(observed_ids)
                    if paced_overview:
                        evidence = {position: marker.identifier for position, marker in source.confirmed_overview_markers.items()
                                    if source.road_event_batch is not None and marker.batch == source.road_event_batch}
                        for event in result["events"]:
                            marker = (event.get("map_observation") or {}).get("marker_css")
                            if marker is not None and event.get("observation_valid") is True and event["trfev"] in observed_ids:
                                evidence[marker["x"], marker["y"]] = event["trfev"]
                        proof_ids = set(evidence.values())
                        controls = [{"x": x, "y": y} for x, y in evidence]
                        all_read = len(proof_ids) == len(evidence) == candidate_count - outside_candidates
                        if (any(count >= source.profile.removal_observations - 1 for count in state.absent.values())
                                and (not source.controller.adapter.action_ready(time.monotonic())
                                     or (source.sector_has_priority and source.sector_has_priority(time.monotonic())))):
                            all_read = False
                    if complete_read and all_read and source.road_event_batch_unchanged():
                        last_removal_attempt = source.area_id, generation
                        evidence_bounds = source.profile.overview or source.profile.verified_window.bounds
                        removed_ids = timings.measure(
                            "sqlite", lambda: state.record_presence(source.area_id, snapshot.observed_at, proof_ids,
                                                                    evidence_bounds, source.profile.removal_observations,
                                                                    generation=generation,
                                                                    absence_visible=lambda event: source.absence_visible(
                                                                        event, controls, empty_overview=empty_overview),
                                                                    confirm_removal=source.confirm_removal_link),
                        )
                        if paced_overview and (state.absent or removed_ids):
                            source.invalidate_absent_overview_attempts(state.absent.keys() | removed_ids)
                        for identifier, count in state.absent.items():
                            LOG.info("live_marker_absence_confirmed trfev=%s generation=%s observations=%d/%d empty=%s",
                                     identifier, generation.isoformat(), count, source.profile.removal_observations,
                                     empty_overview)
                        for identifier in removed_ids:
                            LOG.info("live_marker_removal_confirmed trfev=%s generation=%s empty=%s",
                                     identifier, generation.isoformat(), empty_overview)
                    elif not paced_overview:
                        last_removal_attempt = source.area_id, generation
                        state.absent.clear()
                if not partial_overview and not resting_overview:
                    source.update_removal_recheck(len(state.absent), generation is not None)
            detail_preview_ready = False
            if detail_jobs is not None:
                # Resume an existing first delivery only after the same city card was read again.
                for event in result["events"]:
                    if event["new"] is False:
                        request_city_location(event, recovering=True)
                complete = (full_frame and status in ("empty", "events") and not result["invalidated_reads"]
                            and not result["unknown"] and snapshot.camera.get("overview_projection_verified"))
                recover_boundary_locations(snapshot.observed_at, complete)
                detail_preview_ready = timings.measure(
                    "background_detail", detail_jobs.tick, full=complete,
                    observed_ids=observed_ids, removed_ids=removed_ids,
                )
            if output_directory is not None and cycle <= diagnostic_limit:
                timings.measure("diagnostics", diagnostics, output_directory, cycle, source.snapshot, source.candidates)
            ms = timings.report()
            for stage, duration in ms.items():
                measurements[stage].append(duration)
            if result["available"]:
                summary["last_successful_frame_at"] = utc_now()
            if status in ("empty", "events"):
                summary["last_success_at"] = utc_now()
            summary["consecutive_unavailable"] = 0 if result["available"] else summary["consecutive_unavailable"] + 1
            summary["consecutive_read_failures"] = summary["consecutive_read_failures"] + 1 if read_failed else 0
            failed = status in ("unavailable", "read_error")
            summary["consecutive_failed_cycles"] = summary["consecutive_failed_cycles"] + 1 if failed else 0
            summary["data_freshness"] = snapshot.data_freshness
            first_reads = {event["trfev"] for event in result["events"] if event["new"] is True}
            reobserved = (set(result["duplicates"]) - first_reads) & observed_ids
            if on_reobserved is not None:
                on_reobserved(cycle, source.area_id, reobserved)
            output({
                "kind": "cycle", "source": source.name, "cycle": cycle, "frame": name, "status": status,
                "area_id": source.area_id, "observed_at": source.snapshot.observed_at,
                "source_state": snapshot.source_state, "frame_available": result["available"],
                "partial_overview": partial_overview,
                "full_overview": full_frame,
                "application_ready": snapshot.application_ready, "data_freshness": snapshot.data_freshness,
                "camera": snapshot.camera, "source_error": snapshot.error,
                "road_event_layer": road_event_layer,
                "sector_health": detail_jobs.sector.health() if detail_jobs and detail_jobs.sector else {},
                "candidates": [asdict(hit) for hit in source.candidates], "cached_candidates": cached_candidates,
                "deferred_candidates": deferred_candidates,
                "outside_candidates": outside_candidates, "rejected": source.rejected,
                "detail_checks": getattr(source, "detail_checks", 0),
                "detail_preview_ready": detail_preview_ready,
                "observed_ids": sorted(observed_ids), "removed_ids": removed_ids,
                "invalidated_reads": result["invalidated_reads"],
                "confirmed": len(result["events"]), "new": len(result["notified"]),
                "duplicates": len(result["duplicates"]), "reobserved": len(reobserved), "unknown": result["unknown"],
                "read_errors": result["read_errors"], "delivery_errors": result["delivery_errors"],
                "coverage": [len(covered & coverage_ids), len(coverage_ids)] if coverage_ids else None,
                "last_success_at": summary["last_success_at"],
                "consecutive_unavailable": summary["consecutive_unavailable"],
                "consecutive_read_failures": summary["consecutive_read_failures"],
                "consecutive_failed_cycles": summary["consecutive_failed_cycles"],
                "ms": ms,
            })
            summary["cycles"] += 1
            summary["new"] += len(result["notified"])
            summary["duplicates"] += len(result["duplicates"])
            summary["unavailable"] += not result["available"]
            summary["candidates"] += candidate_count
            summary["cached_candidates"] += cached_candidates
            summary["confirmed"] += len(result["events"])
            for key in ("read_errors", "delivery_errors"):
                summary[key] += result[key]
            if summary["consecutive_failed_cycles"] >= max_errors:
                if summary["consecutive_read_failures"] >= max_errors:
                    summary["stop_reason"] = "card_read_failed"
                elif summary["consecutive_unavailable"] >= max_errors:
                    summary["stop_reason"] = "source_unavailable"
                else:
                    summary["stop_reason"] = "processing_failed"
                break
            if failed and (cycle_config.cycles is None or cycle < cycle_config.cycles):
                retry_delay = min(8, 0.25 * 2 ** min(summary["consecutive_failed_cycles"], 5))
                # monitor() skips the interval entirely when configured for immediate local cycles.
                if not cycle_config.interval_ms:
                    wait(0)
    summary["performance_ms"] = {}
    for stage, samples in measurements.items():
        ordered = sorted(samples)
        summary["performance_ms"][stage] = {
            "samples": len(ordered), "min": ordered[0], "median": round(statistics.median(ordered), 2),
            "p95": ordered[math.ceil(0.95 * len(ordered)) - 1], "max": ordered[-1],
            "mean": round(statistics.fmean(ordered), 2),
        }
    output(summary)
    return summary


def run_diagnostic_pilot(source, detector, cycle_config, state_path, output_directory, output, **options):
    reobserved = 0

    def report(record):
        nonlocal reobserved
        if record["kind"] == "new_event":
            output({
                "kind": "diagnostic_event", "source": source.name,
                "card_confirmed": record["confirmed"], "trfev_read": bool(record["trfev"]),
                "fields_present": [key for key, value in record["card"].items() if value is not None],
                "location_read": record["location"] is not None, "event_url_read": bool(record.get("event_url")),
            })
        elif record["kind"] == "cycle":
            reobserved = record["reobserved"]
            camera = record["camera"]
            public = {key: value for key, value in record.items()
                      if key not in {"camera", "observed_ids", "removed_ids"}}
            public["camera"] = {key: value for key, value in camera.items() if key != "url"} if camera else None
            output(public)
        else:
            output(record)

    summary = run(source, detector, cycle_config,
                  state_path if state_path is not None else ":memory:", output_directory, report, **options)
    verified = (summary["cycles"] == 2 and summary["new"] > 0 and reobserved > 0
                and not (summary["unavailable"] or summary["read_errors"] or summary["delivery_errors"]
                         or summary.get("stop_reason")))
    output({
        "kind": "diagnostic_result", "source": source.name, "repeat_verified": verified,
        "reason": (None if verified else summary.get("stop_reason") or "same_accident_not_confirmed_twice"),
        "state_on_disk": state_path is not None, "images_on_disk": output_directory is not None,
    })
    return int(not verified)


def run_browser_check(controller, output, startup_ms):
    """Open one public view, check the layer controls and report interface metadata."""
    timings = Measurements()
    timings.reset()
    adapter = controller.adapter
    result = {
        "kind": "browser_check", "source": "yandex_browser_check", "scope": "page_only",
        "commercial_access": "unconfirmed", "browser_started": True, "page_opened": False,
        "http_status": None, "application_ready": None, "layer_enabled": None, "flat": None,
        "frames_captured": 0, "cards_read": 0, "state_on_disk": False, "data_freshness": "unverified",
        "startup_ms": startup_ms, "local_interval_ms": adapter.profile.min_interval_ms,
    }
    try:
        timings.measure("new_page", controller.reset)
        page = controller.page
        response = timings.measure("navigation", adapter.open_public_view, page)
        result.update(page_opened=True, http_status=response.status if response is not None else None)
        try:
            timings.measure("readiness", page.locator(adapter.profile.ready_selector).wait_for,
                            state="visible", timeout=controller.timeout_ms)
            timings.measure("layer", adapter.wait_layer_enabled, page, controller.timeout_ms)
        except PlaywrightTimeout:
            result["error_kind"] = "TimeoutError"
        ready, camera, _ = timings.measure("inspect", adapter.inspect, page)
        adapter.check_access(page)
        result.update(status="ready" if ready else "not_ready",
                      application_ready=camera["application_ready"], layer_enabled=camera["layer_enabled"],
                      flat=camera["flat"], region_css=camera["region"], device_pixel_ratio=camera["device_pixel_ratio"])
    except SourceHalted as error:
        result.update(status="stopped", error_kind="SourceHalted", reason=str(error))
        if restriction := adapter.http_restriction:
            result["access_restriction"] = restriction
            if restriction["main_document"] is True:
                result["http_status"] = restriction["status"]
    except NavigationHTTPError as error:
        result.update(status="unavailable", error_kind="http_response", reason=f"HTTP {error.status}",
                      http_status=error.status, page_opened=True)
    except PlaywrightTimeout:
        result.update(status="unavailable", error_kind="TimeoutError", reason="TimeoutError")
    except PlaywrightError as error:
        result.update(status="unavailable", error_kind="PlaywrightError",
                      reason=network_error_code(str(error)) or "PlaywrightError")
    result["network"] = adapter.network_report()
    if result["http_status"] is None:
        for response in reversed(result["network"]["document_responses"]):
            if not 300 <= response["status"] < 400:
                result["http_status"] = response["status"]
                break
    output({**result, "ms": timings.report()})
    return int(result["status"] != "ready")


def check_page(args, profile, started):
    permit = profile.view_permit()
    if args.check_config:
        emit({"kind": "config", "source": "yandex_browser_check", "valid": True, "state": None,
              "scope": "page_only", "cycles": 1, "headed": args.headed, "network_used": False,
              "local_interval_ms": profile.min_interval_ms, "profile": str(args.live_profile)})
        return 0
    output = emit_text if args.format == "text" else emit
    with open_controller(args.channel, args.width, args.height, args.timeout_ms,
                         headless=not args.headed, theme=args.theme, adapter=YandexMapAdapter(profile),
                         live_permit=permit) as controller:
        return run_browser_check(controller, output, round((time.perf_counter() - started) * 1000, 2))


def prepare_pilot(state_path, steps, resume):
    route = sha256("\n".join(step["area_id"] for step in steps).encode()).hexdigest()
    with event_store(state_path) as db:
        ParserState(db, None, "local_pilot")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS parser_pilot_routes (
                route TEXT PRIMARY KEY NOT NULL, started_at TEXT NOT NULL
            )""")
            started = db.execute("SELECT started_at FROM parser_pilot_routes WHERE route = ?", (route,)).fetchone()
            if resume and started:
                completed = {row[0] for row in db.execute("""
                    SELECT area_id FROM parser_areas
                    WHERE status IN ('events', 'empty') AND last_success_at >= ?
                """, started)}
                remaining = [step for step in steps if step["area_id"] not in completed]
                if remaining:
                    return remaining
            db.execute("""
                INSERT INTO parser_pilot_routes VALUES (?, ?)
                ON CONFLICT(route) DO UPDATE SET started_at = excluded.started_at
            """, (route, utc_now()))
        return steps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("chrome", "msedge"))
    parser.add_argument("--source", choices=("local", "replay", "live"), default="local")
    parser.add_argument("--live-profile", type=Path)
    diagnostic_mode = parser.add_mutually_exclusive_group()
    diagnostic_mode.add_argument("--check-page", action="store_true",
                                 help="однократно проверить страницу и дорожный слой без сбора событий")
    diagnostic_mode.add_argument("--diagnostic-pilot", action="store_true",
                                 help="дважды прочитать события по профилю LIVE")
    parser.add_argument("--probe-overview-cards", action="store_true",
                        help="проверить публичную ссылку отметки и переход между двумя карточками в одном LIVE-виде")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--replay-speed", type=float, default=0)
    parser.add_argument("--state", type=Path)
    count = parser.add_mutually_exclusive_group()
    count.add_argument("--cycles", type=int)
    count.add_argument("--continuous", action="store_true")
    parser.add_argument("--interval-ms", type=float)
    parser.add_argument("--timeout-ms", type=int, default=1500)
    parser.add_argument("--card-timeout-ms", type=int, default=320)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--seed", type=int, default=47)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--theme", choices=("light", "dark"), default="light")
    parser.add_argument("--template", type=Path, action="append")
    parser.add_argument("--threshold", type=float)
    parser.add_argument("--scale", type=float, action="append")
    parser.add_argument("--diagnostics", type=Path)
    parser.add_argument("--diagnostic-limit", type=int, default=40)
    parser.add_argument("--max-source-errors", type=int, default=5,
                        help="предел последовательных циклов без кадра или без успешно прочитанной карточки")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument("--log-level", choices=("ERROR", "WARNING", "INFO"), default="ERROR")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--plan", choices=("pilot", "city"))
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--two-level", action="store_true")
    parser.add_argument("--bounds", type=float, nargs=4, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--zoom", type=float)
    parser.add_argument("--overlap", type=float, default=0.25)
    args = parser.parse_args()
    mode = {"live": "yandex_live", "replay": "replay"}.get(args.source, "local_canvas")
    try:
        started = time.perf_counter()
        logging.basicConfig(level=args.log_level)
        live = args.source == "live"
        pilot = args.diagnostic_pilot
        if args.probe_overview_cards and (not live or not pilot
                                          or args.state is not None or args.diagnostics is not None):
            raise ValueError("Пробе карточек нужен --diagnostic-pilot без файлов состояния и снимков.")
        view_only = args.check_page or (pilot and args.check_config)
        if (pilot or view_only) and not live:
            raise ValueError("Диагностика страницы и пилот применяются только с --source live.")
        if live and args.live_profile is None:
            raise ValueError("Для --source live нужен профиль --live-profile.")
        if live and args.plan:
            raise ValueError("Модельный расчёт --plan запускается отдельно от LIVE.")
        if not live and args.live_profile:
            raise ValueError("Профиль используется только с --source live.")
        if min(args.width, args.height, args.timeout_ms, args.card_timeout_ms,
               args.max_source_errors, args.diagnostic_limit) <= 0:
            raise ValueError("Размеры окна, тайм-ауты и пределы должны быть положительными.")
        if args.resume and (not args.pilot or args.continuous):
            raise ValueError("--resume доступен только для конечного локального пилота.")
        bounds = Bounds(*args.bounds) if args.bounds else None
        if args.plan:
            zooms = [args.zoom] if args.zoom is not None else range(13, 17)
            area = bounds or (CITY_SCENARIO if args.plan == "city" else PILOT)
            emit(plan_report(area, zooms, args.overlap, (args.width, args.height)))
            return 0
        if not args.pilot and (args.zoom is not None or args.overlap != 0.25):
            raise ValueError("Масштаб и перекрытие задаются в --plan или --pilot.")
        replay_source = None
        profile = permit = None
        if live:
            if args.manifest or args.pilot or args.resume or args.plan:
                raise ValueError("Для LIVE используются камера и сетка профиля. Локальные сценарии неприменимы.")
            if view_only:
                if args.state is not None or args.diagnostics is not None:
                    raise ValueError("Проверка публичной страницы не сохраняет кадры и SQLite.")
                if (args.interval_ms is None or not math.isfinite(args.interval_ms)
                        or args.interval_ms < VIEW_MIN_INTERVAL_MS):
                    raise ValueError(f"Для проверки страницы явно задайте --interval-ms не ниже {VIEW_MIN_INTERVAL_MS}. "
                                     "Это локальная пауза, а не лимит Яндекса.")
            profile = LiveProfile.load(args.live_profile, view_interval_ms=math.ceil(args.interval_ms) if view_only else None)
            available_cycles = 1 if view_only or args.probe_overview_cards else 2
            if args.probe_overview_cards and profile.overview is None:
                raise ValueError("Пробе карточек нужен профиль с фиксированным обзором.")
            if (pilot or view_only) and (profile.grid is not None or profile.refresh != "in_place" or args.two_level
                                         or args.continuous or args.cycles not in (None, available_cycles)
                                         or args.theme != "light" or bounds is not None):
                raise ValueError(f"Диагностике нужен один светлый вид с refresh = in_place и числом циклов {available_cycles}.")
            if view_only:
                mode = "yandex_browser_check"
                return check_page(args, profile, started)
            if args.two_level and (profile.detail_zoom is None or not profile.calibrations):
                raise ValueError("Детальный LIVE-режим требует детального масштаба и проверенной калибровки.")
            templates = [] if args.template else [decode_image(profile.template.read_bytes())]
        elif args.source == "replay":
            if args.continuous or args.pilot or args.two_level:
                raise ValueError("Replay выполняет конечный проход по сохранённой записи.")
            from experiments.traffic_canvas.replay import ReplaySource

            replay_source = ReplaySource(args.manifest or DEFAULT_REPLAY_MANIFEST, args.replay_speed)
            available_cycles = len(replay_source.manifest["frames"])
            if args.cycles and args.cycles > available_cycles:
                raise ValueError("Запрошено больше циклов, чем кадров в записи.")
            templates = replay_source.templates()
        else:
            if args.manifest is not None:
                raise ValueError("Манифест используется только с --source replay.")
            if args.pilot:
                steps = pilot_steps(bounds or PILOT, args.zoom if args.zoom is not None else 15, args.overlap)
            else:
                from experiments.traffic_canvas.stand import seeded_scenario

                steps = seeded_scenario(args.seed)
            available_cycles = len(steps)
            templates = [decode_image(DEFAULT_TEMPLATE.with_name(f"template-{args.theme}.png").read_bytes())]
        if args.template:
            templates = [decode_image(path.read_bytes()) for path in args.template]
        defaults = profile.detector_config if profile is not None else DetectorConfig()
        config = DetectorConfig(
            args.threshold if args.threshold is not None else defaults.threshold,
            tuple(args.scale) if args.scale is not None else defaults.scales,
        )
        detector = config.detector(templates)
        overview_config = config
        if profile is not None and args.threshold is None:
            overview_config = replace(config, threshold=profile.overview_detector_config.threshold)
        overview_detector = detector if overview_config == config else overview_config.detector(templates)
        cycles = None if args.continuous else available_cycles if args.cycles is None else args.cycles
        interval_ms = args.interval_ms if args.interval_ms is not None else profile.frame_interval_ms if live else 250
        if live and interval_ms < profile.frame_interval_ms:
            raise ValueError("Интервал захвата ниже заданного интервала профиля.")
        cycle_config = CycleConfig(cycles, interval_ms)
        if pilot:
            profile = replace(profile, min_interval_ms=max(profile.min_interval_ms, math.ceil(interval_ms)),
                              lookup_marker_location=False,
                              attach_map_preview=False, center_marker_location=False, osm_roads=None)
        if live and not args.check_config:
            permit = profile.authorize()
        if live:
            mode = "yandex_diagnostic" if pilot else "yandex_live"
        elif replay_source is not None:
            mode = replay_source.source
        else:
            mode = "local_pilot" if args.pilot else "local_canvas"
        state_path = args.state
        if state_path is None and not pilot:
            state_path = Path({"local_canvas": "parser-demo.db", "local_pilot": "parser-pilot.db"}
                              .get(mode, f"parser-{mode}.db"))
        if pilot and any(path.exists() for path in (state_path, args.diagnostics) if path is not None):
            raise ValueError("Для диагностического пилота выберите новый файл состояния и новый каталог снимков.")
        if args.check_config:
            if state_path is not None and not state_path.parent.is_dir():
                raise ValueError("Папка для SQLite не существует.")
            if replay_source is not None:
                for _ in replay_source.frames():
                    pass
            emit({"kind": "config", "source": mode, "valid": True,
                  "state": str(state_path or ":memory:"),
                  "threshold": config.threshold, "scales": config.scales, "cycles": cycles,
                  **({"overview_threshold": overview_config.threshold} if live and profile.overview else {}),
                  **({"network_used": False, "profile": str(args.live_profile)} if live else {})})
            return 0
        output = emit_text if args.format == "text" else emit
        options = {"bounds": (bounds or PILOT) if args.pilot else bounds,
                   "max_errors": 1 if pilot else args.max_source_errors, "diagnostic_limit": args.diagnostic_limit}
        if replay_source is not None:
            from .sources import RecordedSource

            source = RecordedSource(replay_source, bool(args.diagnostics))
            summary = run(source, detector, cycle_config, state_path, args.diagnostics, output, **options)
        elif live:
            if pilot:
                if state_path is not None:
                    with state_path.open("xb"):
                        pass
                if args.diagnostics is not None:
                    args.diagnostics.mkdir(parents=True, exist_ok=False)
            with open_controller(args.channel, args.width, args.height, args.timeout_ms, bool(args.diagnostics),
                                 headless=not args.headed, theme=args.theme, adapter=YandexMapAdapter(profile),
                                 live_permit=permit) as ctl:
                use_detail = (args.two_level or profile.lookup_marker_location or profile.attach_map_preview
                              or profile.center_marker_location)
                source = YandexMapsSource(ctl, profile, args.card_timeout_ms, detector if use_detail else None)
                if args.probe_overview_cards:
                    try:
                        result = source.probe_overview_cards(overview_detector)
                    except SourceHalted:
                        emit({"kind": "overview_cards_probe", "status": "source_halted"})
                        raise
                    emit({"kind": "overview_cards_probe", **result})
                    if result["candidates"] == 1:
                        return int(not result["passive_verified"])
                    return int(not result["direct_transition_verified"])
                if pilot:
                    source.name = mode
                    return run_diagnostic_pilot(source, overview_detector, cycle_config, state_path, args.diagnostics,
                                                output, **options)
                summary = run(source, overview_detector, cycle_config, state_path, args.diagnostics, output,
                              startup_ms=round((time.perf_counter() - started) * 1000, 2), **options)
        else:
            from .canvas import BrowserSource

            if args.pilot and not args.continuous:
                if args.cycles is not None and args.cycles > len(steps):
                    raise ValueError("В конечном пилоте число циклов ограничено числом окон.")
                steps = prepare_pilot(state_path, steps, args.resume)
                if args.cycles is None or args.cycles > len(steps):
                    cycle_config = CycleConfig(len(steps), interval_ms)
            with open_controller(args.channel, args.width, args.height, args.timeout_ms, bool(args.diagnostics),
                                 headless=not args.headed, theme=args.theme) as ctl:
                source = BrowserSource(ctl, repeat(steps) if args.pilot else steps, args.card_timeout_ms,
                                       estimate=ctl.adapter.estimate, detail_detector=detector if args.two_level else None)
                source.name = mode
                summary = run(source, detector, cycle_config, state_path, args.diagnostics, output,
                              startup_ms=round((time.perf_counter() - started) * 1000, 2), **options)
        return int(bool(summary["delivery_errors"] or summary.get("stop_reason")))
    except KeyboardInterrupt:
        emit({"kind": "stopped", "source": mode})
        return 130
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, PlaywrightError, cv.error) as error:
        print(f"Ошибка парсера: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
