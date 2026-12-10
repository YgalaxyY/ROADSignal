"""Coordinate the fixed sector and optional close-ups between city frames."""

import logging
import sqlite3
from contextlib import suppress
from time import monotonic

from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.core import SourceHalted
from .detail_neighbor import DetailNeighborRead
from .detail_preview import DetailPreviewStepper
from .sector_card import SectorCardReader
from .sector_refine import SectorRefinement
from .sector_watch import SectorWatch


LOG = logging.getLogger(__name__)
PHOTO_PRIORITY_WAIT_SECONDS = 8


class CityDetailJobs:
    def __init__(self, source, state, waiting_ids, photo_location, stop_event, *, sector_profile=None,
                 reference_path=None, enable_refinement=False):
        self.source = source
        self.state = state
        self.waiting_ids = waiting_ids
        self.photo_location = photo_location
        self.stop_event = stop_event
        self.stepper = DetailPreviewStepper(source, neighbor_reader=DetailNeighborRead(source))
        self.sector = SectorWatch(source, sector_profile) if sector_profile is not None else None
        self.reader = SectorCardReader(source) if self.sector is not None else None
        self.refinement = SectorRefinement(source) if enable_refinement or self.sector is not None else None
        self.on_sector_location = None
        self.sector_priority_until = 0.0
        self.last_sector_attempt = 0.0
        self.reference_path = reference_path
        self.event = None
        self.attempt = None
        self.photo_selected_at = None
        self.last_photo_navigation_at = None
        self.assigned = set()
        self.next_queue_check = 0.0

    def close(self):
        if self.sector is not None:
            self.reader.reset()
            self.sector.close()
        if self.refinement is not None:
            self.refinement.close()
        self.sector_priority_until = 0.0
        self.close_photo("monitor_stopped")

    def close_photo(self, reason=None):
        if reason and self.event is not None and self.attempt is not None:
            with suppress(sqlite3.Error):
                self.state.finish_detail_preview_attempt(self.event["trfev"], self.attempt, reason)
        self.event = None
        self.attempt = None
        self.photo_selected_at = None
        self.stepper.close()

    def sector_has_priority(self, now):
        return bool(((self.reader is not None and self.reader.awaiting_click)
                     or (self.refinement is not None and self.refinement.due))
                    and now < self.sector_priority_until)

    def request_location(self, event):
        if self.refinement is not None and self.refinement.offer(event):
            self.sector_priority_until = monotonic() + 2 * self.source.profile.min_interval_ms / 1000

    def sector_before_city(self, now):
        return self.sector_has_priority(now) and self.source.last_city_attempt > self.last_sector_attempt

    def photo_before_city(self, now):
        """Reserve at most one aged photo slot after first reads and sector priority."""
        interval = self.source.profile.min_interval_ms / 1000
        return (self.photo_selected_at is not None and self.event is not None and self.stepper.navigation_prepared
                and now - self.photo_selected_at >= PHOTO_PRIORITY_WAIT_SECONDS
                and (self.last_photo_navigation_at is None or now - self.last_photo_navigation_at >= 2 * interval)
                and not (self.refinement is not None and self.refinement.due)
                and not self.sector_has_priority(now))

    def save_reference(self, frame):
        city = self.source.snapshot
        generation = self.source.road_event_generation
        if (self.reference_path is None or city.png is None or generation is None
                or generation.strftime("%Y.%m.%d.%H.%M.%S") != frame.batch[0]):
            return
        prefix, self.reference_path = self.reference_path, None
        try:
            for name, image in (("city", city.png), ("north", frame.snapshot.png)):
                path = prefix.with_name(f"{prefix.stem}-reference-{name}.png")
                temporary = path.with_suffix(".tmp")
                temporary.write_bytes(image)
                temporary.replace(path)
            LOG.info("sector_reference_saved city_at=%s north_at=%s version=%s", city.observed_at,
                     frame.snapshot.observed_at, frame.batch[0])
        except OSError as error:
            LOG.warning("sector_reference_save_failed error=%s", type(error).__name__)

    def tick(self, *, full, observed_ids, removed_ids):
        if self.stop_event is not None and self.stop_event.is_set():
            return False
        try:
            self.source.controller.adapter.check_halted()
            return self._tick(full, observed_ids, removed_ids)
        except SourceHalted:
            self.close_photo("source_halted")
            raise
        except (sqlite3.Error, PlaywrightError, ValueError) as error:
            self.close_photo(f"error:{type(error).__name__}")
            self.close()
            self.source.controller.adapter.check_halted()
            LOG.warning("detail_preview_deferred reason=%s", type(error).__name__)
            return False

    def _tick(self, full, observed_ids, removed_ids):
        source = self.source
        now = monotonic()
        maintenance_due = any(
            deadline is not None and deadline <= now
            for deadline in (source.overview_recheck_at(), source.removal_recheck_at)
        )
        city_clear = (full and not source.unread_overview_positions and not source.deferred_candidates
                      and not source.parked_overview_card and not source.controller.reload_required)
        allow_action = city_clear and not maintenance_due
        confirmed = set(observed_ids) if full else set()
        if full:
            confirmed.update(marker.identifier for marker in source.confirmed_overview_markers.values()
                             if source.marker_checked_on_current_layer(marker))
        refinement_due = self.refinement is not None and self.refinement.due
        if not (self.sector or refinement_due or confirmed or self.event or self.stepper.neighbor_pending
                or now >= self.next_queue_check):
            return False
        self.next_queue_check = now + min(2, source.profile.frame_interval_ms / 1000)
        waiting = self.waiting_ids()
        if waiting is None:
            self.close()
            return False
        waiting.difference_update(removed_ids)
        self.assigned.intersection_update(waiting)
        for identifier in (confirmed & waiting) - self.assigned:
            self.state.queue_detail_preview(identifier)
            self.assigned.add(identifier)
        if self.event and self.event["trfev"] not in waiting:
            self.close_photo("no_longer_eligible")
        if self.refinement is not None:
            for identifier in removed_ids:
                self.refinement.discard(identifier)
            if self.refinement.due and self.stepper.navigated_at is None:
                self.close_photo()
        refinement_due = self.refinement is not None and self.refinement.due
        if self.event is None and not refinement_due:
            self.event = self.state.next_detail_preview(source.area_id, waiting)
            if self.event is not None:
                self.photo_selected_at = now
                LOG.info("background_marker_job_ready trfev=%s city_full=%s", self.event["trfev"], full)
        if self.sector is not None:
            if not self.reader.busy:
                # The warm sector can capture pixels even while the city or a photo owns the next action.
                frame = self.sector.tick(allow_action=allow_action and self.event is None and not refinement_due,
                                         allow_frame=True, stop_event=self.stop_event)
                if frame is not None:
                    if self.reader.offer(frame, self.sector.frame_is_current):
                        self.sector_priority_until = monotonic() + 2 * source.profile.min_interval_ms / 1000
                    elif full and not frame.hits and not source.candidates:
                        self.save_reference(frame)
        sector_turn = (full and not source.parked_overview_card and not source.controller.reload_required
                       and self.sector_before_city(now))
        initial_action = allow_action or sector_turn or (city_clear and self.sector_has_priority(now))
        if refinement_due and self.event is None and self.on_sector_location is not None:
            if self.stepper.neighbor_pending:
                self.close_photo()
            before = source.controller.adapter.last_action
            self.refinement.step(allow_action=initial_action, stop_event=self.stop_event,
                                 on_location=self.on_sector_location)
            if source.controller.adapter.last_action != before:
                self.last_sector_attempt = source.controller.adapter.last_action
                initial_action = allow_action = False
        if self.reader is not None:
            if self.reader.busy:
                before = source.controller.adapter.last_action
                clicking = self.reader.awaiting_click
                result = self.reader.step(allow_action=initial_action and (clicking or not refinement_due),
                                          stop_event=self.stop_event)
                if clicking and source.controller.adapter.last_action != before:
                    self.last_sector_attempt = source.controller.adapter.last_action
                if result == "failed":
                    self.reader.reset()
                    self.sector.close()
                if self.reader.busy and self.stepper.navigated_at is None:
                    allow_action = False
        if self.event is None:
            if self.stepper.neighbor_pending:
                self.stepper.step_neighbor(allow_action=allow_action, stop_event=self.stop_event)
            return False
        identifier = self.event["trfev"]
        location_ready = False
        new_city_candidate = any(pos not in source.overview_attempt_times for pos in source.unread_overview_positions)
        photo_turn = (full and getattr(source, "photo_city_slot", False)
                      and not source.parked_overview_card and not source.controller.reload_required
                      and source.incomplete_recheck_at is None and source.stale_generation is None
                      and not new_city_candidate and not refinement_due and self.photo_before_city(monotonic()))

        def begin_attempt():
            if self.stop_event is not None and self.stop_event.is_set():
                return False
            current = self.waiting_ids()
            if not current:
                return False
            self.attempt = self.state.record_detail_preview_attempt(identifier, current)
            if self.attempt:
                self.last_photo_navigation_at = monotonic()
                LOG.info("background_marker_action_slot trfev=%s attempt=%d reserved=%s queued_s=%.2f",
                         identifier, self.attempt, photo_turn, self.last_photo_navigation_at - self.photo_selected_at)
            return self.attempt

        def on_location(location):
            nonlocal location_ready
            if self.stop_event is not None and self.stop_event.is_set():
                return False
            point = self.photo_location(self.event, location)
            if point is None or not self.state.refine_active_photo_location(identifier, point):
                return False
            location_ready = True
            LOG.info("background_marker_location_stored trfev=%s method=%s", identifier, location.method)
            return True

        result = self.stepper.step(self.event, allow_action=(allow_action or photo_turn), begin_attempt=begin_attempt,
                                   allow_setup=True, allow_capture=True, on_location=on_location,
                                   stop_event=self.stop_event)
        if result.state == "waiting":
            return location_ready
        event = self.event
        if result.state != "done" or identifier not in (self.waiting_ids() or ()):
            if result.state == "failed":
                self.state.defer_detail_preview(identifier)
            self.close_photo(result.reason or "no_longer_eligible")
            return location_ready
        location = self.photo_location(event, result.location)
        if location is None:
            self.close_photo("location_rejected")
            return location_ready
        saved = self.state.complete_detail_preview(identifier, result.preview, location=location)
        if saved:
            LOG.info("detail_preview_stored trfev=%s", identifier)
            self.event = self.attempt = self.photo_selected_at = None
        else:
            self.close_photo("storage_rejected")
        return saved or location_ready
