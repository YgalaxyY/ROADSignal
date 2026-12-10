"""Fit optional close-ups between primary city observations after a real text receipt."""

import logging
import sqlite3
from time import monotonic

from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.core import SourceHalted
from .detail_neighbor import DetailNeighborRead
from .detail_preview import DetailPreviewStepper


LOG = logging.getLogger(__name__)


class CityDetailJobs:
    def __init__(self, source, state, waiting_ids, photo_location, stop_event):
        self.source = source
        self.state = state
        self.waiting_ids = waiting_ids
        self.photo_location = photo_location
        self.stop_event = stop_event
        self.stepper = DetailPreviewStepper(source, neighbor_reader=DetailNeighborRead(source))
        self.event = None
        self.assigned = set()
        self.next_queue_check = 0.0

    def close(self):
        self.event = None
        self.stepper.close()

    def tick(self, *, full, observed_ids, removed_ids):
        if self.stop_event is not None and self.stop_event.is_set():
            return False
        self.source.controller.adapter.check_halted()
        try:
            return self._tick(full, observed_ids, removed_ids)
        except SourceHalted:
            raise
        except (sqlite3.Error, PlaywrightError, ValueError) as error:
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
        allow_action = (full and not source.unread_overview_positions and not source.deferred_candidates
                        and not source.parked_overview_card and not maintenance_due
                        and not source.controller.reload_required)
        confirmed = set(observed_ids) if full else set()
        if full:
            confirmed.update(marker.identifier for marker in source.confirmed_overview_markers.values()
                             if source.marker_checked_on_current_layer(marker))
        if not (confirmed or self.event or self.stepper.neighbor_pending or now >= self.next_queue_check):
            return False
        self.next_queue_check = now + source.profile.min_interval_ms / 1000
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
            self.close()
        if self.event is None and allow_action and source.controller.adapter.action_ready(now):
            self.event = self.state.next_detail_preview(source.area_id, waiting)
        if self.event is None:
            if self.stepper.neighbor_pending:
                self.stepper.step_neighbor(allow_action=allow_action, stop_event=self.stop_event)
            return False
        identifier = self.event["trfev"]

        def begin_attempt():
            if self.stop_event is not None and self.stop_event.is_set():
                return False
            current = self.waiting_ids()
            if not current:
                return False
            return bool(self.state.record_detail_preview_attempt(identifier, current))

        result = self.stepper.step(self.event, allow_action=allow_action, begin_attempt=begin_attempt,
                                   stop_event=self.stop_event)
        if result.state == "waiting":
            return False
        event, self.event = self.event, None
        if result.state != "done" or identifier not in (self.waiting_ids() or ()):
            if result.state == "failed":
                self.state.defer_detail_preview(identifier)
            self.close()
            return False
        location = self.photo_location(event, result.location)
        if location is None:
            self.close()
            return False
        saved = self.state.complete_detail_preview(identifier, result.preview, location=location)
        if saved:
            LOG.info("detail_preview_stored trfev=%s", identifier)
        else:
            self.close()
        return saved
