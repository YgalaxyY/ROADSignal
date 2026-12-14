"""Coordinate the fixed sector and optional close-ups between city frames."""

import logging
import sqlite3
from contextlib import suppress
from time import monotonic

from playwright.sync_api import Error as PlaywrightError

from experiments.traffic_canvas.core import SourceHalted
from .detail_neighbor import DetailNeighborRead
from .detail_preview import MAX_STEP_MS, DetailPreviewStepper
from .sector_card import SectorCardReader
from .sector_refine import SectorRefinement
from .sector_watch import SectorGroup
from .window_schedule import WindowSchedule


LOG = logging.getLogger(__name__)
PHOTO_PRIORITY_WAIT_SECONDS = 8
PHOTO_UNCONFIRMED_WAIT_SECONDS = 90


class CityDetailJobs:
    def __init__(self, source, state, waiting_ids, photo_location, stop_event, *, sector_profile=None,
                 reference_path=None, enable_refinement=False, first_delivery_pending=None):
        self.source = source
        self.state = state
        self.waiting_ids = waiting_ids
        self.photo_location = photo_location
        self.stop_event = stop_event
        self.stepper = DetailPreviewStepper(source, neighbor_reader=DetailNeighborRead(source))
        self.sector = SectorGroup(source, sector_profile, reference_path) if sector_profile is not None else None
        self.windows = (WindowSchedule(source, self.sector, stop_event)
                        if self.sector and "south" in self.sector.views else None)
        self.reader = SectorCardReader(source) if self.sector is not None else None
        self.refinement = (SectorRefinement(source, first_delivery_pending, state=state)
                           if enable_refinement or self.sector is not None else None)
        self.on_sector_location = None
        self.sector_priority_until = 0.0
        self.last_sector_attempt = 0.0
        self.last_sector_refresh_slot_at = 0.0
        self.last_sector_photo_turn = None
        self.last_sector_yield_request = None
        self.last_refinement_attempt = 0.0
        self.reference_path = reference_path
        self.event = None
        self.attempt = None
        self.photo_selected_at = None
        self.photo_confirmed_at = None
        self.last_photo_navigation_at = None
        self.photo_wait_logged_at = None
        self.photo_blocker = None
        self.recent_card_ids = {}
        self.next_idle_capture = 0.0
        self.idle_location_ready = False
        self.assigned = set()
        self.next_queue_check = 0.0

    def close(self):
        if self.windows is not None:
            self.windows.close()
        if self.sector is not None:
            self.reader.reset()
            self.sector.close()
        if self.refinement is not None:
            self.refinement.close()
        self.sector_priority_until = 0.0
        self.close_photo("monitor_stopped")
        self.stepper.shutdown_encoder()

    def close_photo(self, reason=None):
        self.source.service_photo_idle = None
        if reason and self.event is not None and self.attempt is not None:
            with suppress(sqlite3.Error):
                self.state.finish_detail_preview_attempt(self.event["trfev"], self.attempt, reason)
        self.event = None
        self.attempt = None
        self.photo_selected_at = None
        self.photo_confirmed_at = None
        self.photo_blocker = None
        self.photo_wait_logged_at = None
        self.stepper.close()

    def checking_map(self):
        # A recovery check needs only the primary view. Do not start sector
        # or photo navigation before the bot has accepted a fresh city frame.
        return isinstance(getattr(self.source.controller.adapter, "resuming", None), dict)

    def sector_click_ready(self, now):
        return bool(self.reader is not None and self.reader.awaiting_click
                    and (self.reader.unread or now < self.sector_priority_until))

    def sector_has_priority(self, now):
        if self.windows is not None:
            return False
        return self.source.first_delivery_city_slot or self.sector_click_ready(now)

    def request_location(self, event, *, restoring=False):
        return self.refinement is not None and self.refinement.offer(event, restoring=restoring)

    def sector_before_city(self, now, *, first_read_waiting=False):
        if self.windows is not None:
            return False
        if self.reader is None or (first_read_waiting and (
                not self.reader.unread or self.source.fresh_city_read(now))):
            return False
        if self.reader.phase == "close":
            return True
        return self.sector_click_ready(now) and self.source.last_city_attempt > self.last_sector_attempt

    def _offer_sector_frames(self):
        now = monotonic()
        if self.reader.offer_pending(self.sector.frame_is_current,
                                     first_only=self.sector.navigation_wait_since(now) is not None):
            self.sector_priority_until = now + 2 * self.source.profile.min_interval_ms / 1000

    def _advance_reader(self, allow_action):
        adapter = self.source.controller.adapter
        before = adapter.last_action
        clicking = self.reader.awaiting_click
        active = self.sector.views[self.reader.frame.snapshot.camera["sector_name"]]
        result = self.reader.step(allow_action=allow_action, stop_event=self.stop_event)
        if clicking and adapter.last_action != before:
            self.last_sector_attempt = adapter.last_action
        if result == "failed":
            active.recover_reader()
        if not self.reader.busy:
            self._offer_sector_frames()
        return adapter.last_action != before

    def _service_aged_sector(self, now, first_read_waiting):
        source = self.source
        if (self.sector is None or source.overview_refresh_generation is None
                or source.incomplete_recheck_at is not None or source.stale_generation is not None
                or source.tile_priority_pending()):
            return False
        page = source.controller.page
        if page is None or page.is_closed():
            return False
        # A reader waiting for a click or a balloon owns just that page.
        # Do not let a queued repeat reserve a clean page indefinitely.
        reader = self.reader
        if reader.clean_page and not reader.unread and now >= self.sector_priority_until:
            reader.release_repeat()
        if reader.busy and reader.phase in ("read", "closing"):
            return False
        excluded = reader.frame.page if reader.busy else None
        adapter = source.controller.adapter
        try:
            adapter.check_access(page)
            serviced = self.sector.service_due(
                now, except_page=excluded, first_read=first_read_waiting or reader.unread,
                stop_event=self.stop_event)
        except PlaywrightError as error:
            adapter.check_halted()
            LOG.warning("sector_deadline_deferred reason=%s", type(error).__name__)
            return False
        if serviced:
            self.last_sector_refresh_slot_at = source.last_maintenance_city_slot = adapter.last_action
        return serviced

    def service_before_capture(self, *, first_read_waiting=False, known_startup=False):
        if self.windows is not None or self.checking_map():
            return
        source = self.source
        sector = self.sector
        adapter = source.controller.adapter
        now = monotonic()
        if (source.controller.reload_required or not adapter.action_ready(now)
                or (self.stop_event is not None and self.stop_event.is_set())):
            return
        # A receipt may arrive during the inter-frame wait. Its validated
        # public link needs neither a clean city camera nor an idle sector.
        if self._service_confirmed_photo(now, old_city_pins=first_read_waiting or known_startup):
            return
        # A first read on a verified sector must not expire behind a routine
        # city reload or a second/third boundary attempt. Alternate on contention.
        interval = source.profile.min_interval_ms / 1000
        city_had_turn = source.last_city_attempt > self.last_sector_attempt
        if (source.tile_priority_pending("city") or
                (first_read_waiting and not known_startup and source.fresh_city_read(now))):
            return
        # One auxiliary turn may fit between opening and closing a city
        # balloon. A chain of unrelated sector actions must not keep the
        # city obscured for minutes or block its next layer refresh.
        if source.parked_overview_card is not None and now - source.last_city_attempt >= 2 * interval:
            return
        first_sector = (self.reader is not None and self.reader.unread
                        and (city_had_turn or self.reader.frame.local_tiles is not None
                             or now - self.last_sector_attempt >= 2 * interval))
        # A parked sector card hides part of that camera and locks the shared reader.
        # Give new city marks one turn, then free the reader before routine work.
        close_due = (self.reader is not None and self.reader.phase == "close"
                     and (not first_read_waiting or now - self.last_sector_attempt >= 2 * interval))
        if first_sector or close_due:
            try:
                page = source.controller.page
                if page is not None and not page.is_closed():
                    adapter.check_access(page)
                    if self._advance_reader(True):
                        return
            except (PlaywrightError, sqlite3.Error) as error:
                adapter.check_halted()
                LOG.warning("sector_pre_capture_deferred reason=%s", type(error).__name__)
                return
        # A job without recent confirmation can still take an aged turn
        # when the city is complete and there are no untried pins.
        if (not first_read_waiting and self.photo_selected_at is not None
                and now - self.photo_selected_at >= 3 * interval
                and (self.reader is None or not self.reader.busy or self.reader.clean_page)
                and not source.parked_overview_card and self.photo_navigation_before_capture(now)):
            try:
                page = source.controller.page
                if page is not None and not page.is_closed():
                    adapter.check_access(page)
                    if self.navigate_waiting_photo(now):
                        return
            except PlaywrightError:
                adapter.check_halted()
                return
        # A district may have delivered the new layer before its full image.
        # Leave one navigation to the city without dropping older requests.
        if (not first_read_waiting and not first_sector and not close_due
                and source.follow_sector_before_maintenance(now)):
            return
        # A complete city read is not a prerequisite for servicing an
        # overdue window. The adapter still owns the common action interval.
        if self._service_aged_sector(now, first_read_waiting):
            return
        if sector is not None and self.reader.clean_page and not self.reader.unread:
            self._offer_sector_frames()
        sector_free = sector is not None and not self.reader.busy
        if source.tile_priority_pending():
            # Inspect the signalled view before spending the next shared action
            # on a reload or photo. Never navigate or scan unrelated sectors here.
            if sector_free and not first_read_waiting and not source.tile_priority_pending("city"):
                page = source.controller.page
                try:
                    if page is not None and not page.is_closed():
                        adapter.check_access(page)
                        frame = sector.tick(allow_action=False, allow_frame=True, priority_only=True,
                                            stop_event=self.stop_event)
                        if frame is not None:
                            self.reader.observe(frame)
                            self._offer_sector_frames()
                except (PlaywrightError, ValueError) as error:
                    adapter.check_halted()
                    LOG.warning("sector_priority_frame_deferred reason=%s", type(error).__name__)
            return
        warmup = (sector_free and sector.navigated_at is None and sector.started_at is not None
                  and source.overview_refresh_generation is not None
                  and (known_startup or source.last_city_attempt or source.overview_reloaded_at))
        turns_alternate = (adapter.last_action != self.last_refinement_attempt
                           or now - self.last_refinement_attempt >= 2 * source.profile.min_interval_ms / 1000)
        first_ready = (self.refinement is not None and self.on_sector_location is not None and self.event is None
                       and self.refinement.first_navigation_ready and turns_alternate)
        if first_read_waiting and not first_ready:
            return
        # A city balloon hides nearby arrivals. Leave the slot for the city
        # reader to switch to a new ID, close the card or refresh the layer.
        # First sector reads and first-delivery refinement retain priority.
        if source.parked_overview_card is not None and not first_ready:
            return
        photo_due = self.photo_navigation_before_capture(now)
        sector_lag = sector_free and sector.refresh_requested_at is not None and sector.behind_city
        if not (first_ready or photo_due or warmup or sector_lag):
            return
        page = source.controller.page
        try:
            requested = sector.navigation_wait_since(now) if warmup or sector_lag else None
            if page is None or page.is_closed() or not (requested is not None or first_ready or photo_due):
                return
            adapter.check_access(page)
        except PlaywrightError:
            adapter.check_halted()
            return
        previous = adapter.last_action
        yield_sector = requested is not None and requested != self.last_sector_yield_request
        if ((first_ready and (requested is None or yield_sector)) or
                (yield_sector and not warmup and not first_read_waiting and self.on_sector_location is not None
                 and self.first_delivery_before_city(now) == "due")):
            prepared = self.refinement.navigation_ready_at
            try:
                self.refinement.step(allow_action=True, stop_event=self.stop_event, on_location=self.on_sector_location)
            except (PlaywrightError, sqlite3.Error) as error:
                adapter.check_halted()
                LOG.warning("boundary_navigation_deferred reason=%s", type(error).__name__)
            if previous != adapter.last_action:
                self.last_refinement_attempt = adapter.last_action
                if requested is not None:
                    self.last_sector_yield_request = requested
                    LOG.info("sector_yield_first_delivery waited_s=%.2f", adapter.last_action - requested)
                if prepared is not None:
                    LOG.info("boundary_navigation_before_capture prepared_to_action_s=%.2f first_attempt=%s",
                             adapter.last_action - prepared, first_ready)
                return
        if first_read_waiting:
            return
        if photo_due and (requested is None or self.photo_selected_at <= requested
                          or now - self.photo_selected_at >= 2 * interval
                          or self.last_sector_refresh_slot_at > self.photo_selected_at):
            if self.navigate_waiting_photo(now):
                return
        if requested is None:
            return
        sector.tick(allow_action=True, allow_frame=False, refresh_only=not warmup, stop_event=self.stop_event)
        if previous != adapter.last_action:
            self.last_sector_refresh_slot_at = source.last_maintenance_city_slot = adapter.last_action
            LOG.info("sector_refresh_before_capture waited_s=%.2f city_popup=%s warmup=%s",
                     adapter.last_action - requested, source.parked_overview_card is not None, bool(warmup))

    def first_delivery_before_city(self, now):
        if self.windows is not None:
            return None
        interval = self.source.profile.min_interval_ms / 1000
        if (self.refinement is None or not self.refinement.awaiting_navigation or self.event is not None
                or not (self.source.last_city_attempt > self.last_refinement_attempt
                        or now - self.last_refinement_attempt >= 2 * interval)):
            return None
        prepared_at = self.refinement.navigation_ready_at
        return "waiting" if prepared_at is None or now - prepared_at < interval else "due"

    def photo_before_city(self, now):
        """Reserve at most one aged photo slot after first reads and sector priority."""
        interval = self.source.profile.min_interval_ms / 1000
        return (self.photo_selected_at is not None and self.event is not None and self.stepper.navigation_prepared
                and now - self.photo_selected_at >= PHOTO_PRIORITY_WAIT_SECONDS
                and (self.last_photo_navigation_at is None or now - self.last_photo_navigation_at >= 2 * interval)
                and not (self.refinement is not None and self.refinement.due)
                and not self.sector_has_priority(now) and not self.source.tile_priority_pending())

    def sector_navigation_before_photo(self, now):
        if self.sector is None or self.reader.busy or (self.refinement is not None and self.refinement.due):
            return False
        since = self.sector.navigation_wait_since(now)
        return since is not None and (not self.photo_before_city(now) or since <= self.photo_selected_at)

    def photo_navigation_before_capture(self, now):
        source = self.source
        if (not self.photo_before_city(now) or self.attempt is not None
                or source.road_event_batch is None or source.stale_generation is not None
                or source.incomplete_recheck_at is not None
                or (source.removal_recheck_at is not None and now >= source.removal_recheck_at)):
            return False
        # Both call sites already protect untried city markers. If tiles changed
        # after that frame, inspect their pixels before reserving a photo action.
        required, revision = source.road_event_batch
        current = source.controller.adapter.road_event_tiles.inspect(required)
        if current.state != "complete" or current.revision != revision:
            return False
        deadline = source.overview_recheck_at()
        interval = source.profile.min_interval_ms / 1000
        if deadline is None or now - deadline < interval:
            return True
        # The city has already refreshed during this photo's wait. Let one
        # queued photo use a turn before the next routine reload.
        return (source.sector_lead_since is None
                and (source.overview_reloaded_at or 0) > self.photo_selected_at)

    def vector_photo_ids(self):
        detection = self.source.tile_detection
        return detection.vectors.photo_candidates() if detection and detection.vectors else set()

    def _confirmed_photo_ids(self, now):
        ttl = 2 * self.source.profile.min_interval_ms / 1000
        self.recent_card_ids = {key: seen for key, seen in self.recent_card_ids.items() if now - seen <= ttl}
        return self.vector_photo_ids() | self.recent_card_ids.keys()

    def _queue_receipts(self, waiting):
        for identifier in waiting - self.assigned:
            self.state.queue_detail_preview(identifier)
            self.assigned.add(identifier)

    def _service_confirmed_photo(self, now, *, old_city_pins):
        source = self.source
        adapter = source.controller.adapter
        if (self.attempt is not None or not adapter.action_ready(now) or source.controller.reload_required
                or not source.coverage_ids or (self.refinement is not None and self.refinement.due)
                or (self.stop_event is not None and self.stop_event.is_set())):
            return False
        try:
            adapter.check_halted()
            interval = source.profile.min_interval_ms / 1000
            if self.event is None:
                # Only ID-matched links with an actual editable text in Telegram.
                confirmed = self._confirmed_photo_ids(now)
                if not confirmed:
                    return False
                waiting = confirmed.intersection(self.waiting_ids() or ())
                if not waiting:
                    return False
                self._queue_receipts(waiting)
                self.select_photo_job(waiting, confirmed, False, now)
            if self.event is None or not self.stepper.navigation_prepared:
                return False
            reason = self.photo_wait_reason(now)
            if reason:
                if (reason != self.photo_blocker or self.photo_wait_logged_at is None
                        or now - self.photo_wait_logged_at >= 2 * interval):
                    self.photo_blocker, self.photo_wait_logged_at = reason, now
                    LOG.info("background_marker_wait trfev=%s reason=%s queued_s=%.2f",
                             self.event["trfev"], reason, now - self.photo_selected_at)
                return False
            page = source.controller.page
            if page is None or page.is_closed():
                return False
            adapter.check_access(page)
            return self.navigate_waiting_photo(now, yield_old=old_city_pins)
        except SourceHalted:
            raise
        except (sqlite3.Error, PlaywrightError, ValueError) as error:
            adapter.check_halted()
            LOG.warning("background_marker_slot_deferred reason=%s", type(error).__name__)
            return False

    def _photo_turn_due(self, now):
        # Two contested action intervals for the other cameras, then
        # one exact-ID navigation. Do not clear any pending marker hints.
        interval = self.source.profile.min_interval_ms / 1000
        return (self.photo_selected_at is not None and now - self.photo_selected_at >= 2 * interval
                and (self.last_photo_navigation_at is None or now - self.last_photo_navigation_at >= 3 * interval))

    def photo_wait_reason(self, now):
        source = self.source
        interval = source.profile.min_interval_ms / 1000
        if (self.attempt is not None or (self.event["trfev"] not in self.vector_photo_ids()
                and (self.photo_confirmed_at is None or now - self.photo_confirmed_at > 3 * interval))):
            return "no_current_confirmation"
        # A burst of receipts must leave at least one shared action for
        # observation between consecutive priority close-ups.
        if self.last_photo_navigation_at is not None and now - self.last_photo_navigation_at < 2 * interval:
            return "alternate_turn"
        if (source.stale_generation is not None or source.incomplete_recheck_at is not None
                or source.road_event_batch is None or source.controller.reload_required):
            return "layer_recovery"
        if ((self.refinement is not None and self.refinement.due) or source.first_delivery_city_slot
                or source.first_delivery_navigation_priority(now)):
            return "first_delivery"
        if self._photo_turn_due(now):
            return None
        if source.tile_priority_pending():
            return "tile_priority"
        if self.reader is not None and (self.reader.unread or self.reader.phase == "read"):
            return "sector_read"
        if source.fresh_city_read(now) or source.parked_unread_positions(now):
            return "city_read"
        return None

    def navigate_waiting_photo(self, now, *, yield_old=False):
        source = self.source
        adapter = source.controller.adapter
        before = adapter.last_action
        selected_at = self.photo_selected_at
        identifier = self.event["trfev"]
        try:
            self._advance_photo(self._confirmed_photo_ids(now), allow_action=True, photo_turn=True, photo_reserved=True,
                                yield_old=yield_old)
        except SourceHalted:
            self.close_photo("source_halted")
            raise
        except (sqlite3.Error, PlaywrightError, ValueError) as error:
            self.close_photo(f"error:{type(error).__name__}")
            adapter.check_halted()
            LOG.warning("detail_preview_deferred reason=%s", type(error).__name__)
        if before == adapter.last_action:
            return False
        LOG.info("background_marker_navigation_before_capture trfev=%s queued_s=%.2f old_city_pins=%s",
                 identifier, now - selected_at, yield_old)
        return True

    def overdue_sector_refresh(self, now, *, recovery=False):
        if (self.sector is None or self.reader.busy
                or (not recovery and self.refinement is not None and self.refinement.due)):
            return None
        waiting_since = self.sector.navigation_wait_since(now)
        if not recovery and self.sector.behind_city:
            # The normal slot only displaces repeat reads. Cooldown is checked by the sector.
            return waiting_since
        interval = self.source.profile.min_interval_ms / 1000
        intervals = 6 if recovery and not self.sector.behind_city else 2
        if waiting_since is not None and now - max(waiting_since, self.last_sector_refresh_slot_at) >= intervals * interval:
            return waiting_since
        return None

    def background_before_city(self, now, *, overdue_background_only=False, overdue_sector_only=False):
        if self.windows is not None or self.checking_map():
            return None
        if overdue_sector_only:
            return self.overdue_sector_refresh(now, recovery=True)
        if overdue_background_only:
            since = self.overdue_sector_refresh(now)
            if self.photo_before_city(now):
                since = self.photo_selected_at if since is None else min(since, self.photo_selected_at)
            return since
        if self.refinement is not None and self.refinement.awaiting_navigation:
            return (self.source.reserved_overview_position(now) is None and not self.source.first_city_read_waiting()
                    and (self.source.last_city_attempt > self.last_refinement_attempt
                         or now - self.last_refinement_attempt >= 2 * self.source.profile.min_interval_ms / 1000))
        return self.photo_before_city(now) or self.sector_navigation_before_photo(now)

    def save_reference(self, frame):
        city = self.source.snapshot
        generation = self.source.road_event_generation
        if (self.reference_path is None or city.png is None or generation is None
                or generation.strftime("%Y.%m.%d.%H.%M.%S") != frame.batch[0]):
            return
        prefix, self.reference_path = self.reference_path, None
        try:
            sector_name = frame.snapshot.camera["sector_name"]
            for name, image in (("city", city.png), (sector_name, frame.snapshot.png)):
                path = prefix.with_name(f"{prefix.stem}-reference-{name}.png")
                temporary = path.with_suffix(".tmp")
                temporary.write_bytes(image)
                temporary.replace(path)
            LOG.info("sector_reference_saved city_at=%s %s_at=%s version=%s", city.observed_at, sector_name,
                     frame.snapshot.observed_at, frame.batch[0])
        except OSError as error:
            LOG.warning("sector_reference_save_failed error=%s", type(error).__name__)

    def note_sector_confirmation(self, identifier):
        # A verified secondary card remains evidence even when a city
        # balloon hides the corresponding marker from a full-frame check.
        now = monotonic()
        self.recent_card_ids[identifier] = now
        if self.event is not None and self.event["trfev"] == identifier and self.attempt is None:
            self.photo_confirmed_at = now
            LOG.info("background_marker_job_reconfirmed trfev=%s", identifier)

    def select_photo_job(self, waiting, confirmed, full, now):
        eligible = waiting - (self.state.absent.keys() - confirmed)
        current = self.event["trfev"] if self.event is not None else None
        if self.attempt is not None:
            return
        if current in confirmed:
            self.photo_confirmed_at = now
        must_replace = current is None or current not in eligible
        if current is not None and not must_replace:
            last_evidence = self.photo_confirmed_at or self.photo_selected_at
            interval = self.source.profile.min_interval_ms / 1000
            if now - last_evidence >= max(PHOTO_UNCONFIRMED_WAIT_SECONDS, 6 * interval):
                self.state.defer_detail_preview(current)
                eligible.discard(current)
                LOG.info("background_marker_job_yielded trfev=%s reason=no_recent_confirmation", current)
                must_replace = True
        if not must_replace and (self.photo_confirmed_at is not None or not confirmed):
            return
        pool = eligible if must_replace else eligible & confirmed
        # frames() temporarily resets area_id to "pilot" before capture.
        area = next(iter(self.source.coverage_ids)) if len(self.source.coverage_ids) == 1 else self.source.area_id
        candidate = self.state.next_detail_preview(area, pool, confirmed)
        if candidate is None:
            if must_replace and current is not None:
                self.close_photo()
            return
        identifier = candidate["trfev"]
        reused = current is not None and self.stepper.retarget_prepared(candidate)
        if not reused:
            self.close_photo()
        if not reused or identifier != current:
            self.photo_selected_at = now
        self.event = candidate
        self.photo_confirmed_at = now if identifier in confirmed else None
        self.stepper.prepare(candidate)
        next_action = (self.source.controller.adapter.last_window_action("detail") or 0) + self.source.profile.min_interval_ms / 1000
        LOG.info("background_marker_job_ready trfev=%s city_full=%s current_confirmation=%s reused_window=%s "
                 "shared_cooldown_s=%.2f", identifier, full, identifier in confirmed, reused, max(0, next_action - now))

    def tick(self, *, full, observed_ids, removed_ids):
        if (self.stop_event is not None and self.stop_event.is_set()) or self.checking_map():
            return False
        try:
            self.source.controller.adapter.check_halted()
            changed = self._tick(full, observed_ids, removed_ids)
            idle_update, self.idle_location_ready = self.idle_location_ready, False
            return changed or idle_update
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
        if full and observed_ids:
            self.recent_card_ids.update(dict.fromkeys(observed_ids, now))
        for identifier in removed_ids:
            self.recent_card_ids.pop(identifier, None)
        # PNG and screenshots can both suppress a real ID for its entire
        # lifetime. Only consider ID-matched jobs with a Telegram receipt.
        confirmed.update(waiting & self._confirmed_photo_ids(now))
        self.assigned.intersection_update(waiting)
        # A first Telegram receipt can arrive between frames. The original
        # confirmed observation is sufficient to queue its exact public link.
        self._queue_receipts(waiting)
        if self.event and self.event["trfev"] not in waiting:
            self.close_photo("no_longer_eligible")
        if self.refinement is not None:
            for identifier in removed_ids:
                self.refinement.discard(identifier)
            if self.refinement.due and self.stepper.navigated_at is None:
                self.close_photo()
        refinement_due = self.refinement is not None and self.refinement.due
        if not refinement_due:
            self.select_photo_job(waiting, confirmed, full, now)
        if self.windows is not None:
            # Only refinement and a photo share the detail page. Neither
            # reserves a city or district action, even during a close-up.
            changed = False
            if refinement_due and self.event is None and self.on_sector_location is not None:
                if self.stepper.neighbor_pending:
                    self.close_photo()
                changed = self.refinement.step(allow_action=True, stop_event=self.stop_event,
                                               on_location=self.on_sector_location)
            elif self.event is not None:
                changed = self._advance_photo(confirmed, allow_action=True, photo_turn=False, photo_reserved=False)
            elif self.stepper.neighbor_pending:
                self.stepper.step_neighbor(allow_action=True, stop_event=self.stop_event)
            self.windows.advance()
            return changed
        if not refinement_due:
            if self.event and self._service_confirmed_photo(now, old_city_pins=source.first_city_read_waiting()):
                # The photo is already navigating. Keep polling the other
                # views passively, never wait on their shared cooldown here.
                allow_action = False
        background_slot = (full and source.background_city_slot and not source.parked_overview_card
                           and not source.controller.reload_required and source.incomplete_recheck_at is None
                           and source.stale_generation is None and not source.first_city_read_waiting())
        first_delivery_slot = full and source.first_delivery_city_slot
        reserved_background = (full and source.maintenance_city_slot and not source.controller.reload_required
                               and (source.removal_recheck_at is None or now < source.removal_recheck_at))
        photo_reserved = reserved_background and self.photo_before_city(now)
        if self.sector is not None:
            if not self.reader.busy:
                # The warm sector can capture pixels even while the city or a photo owns the next action.
                sector_navigation = (allow_action or background_slot) and not refinement_due
                if self.event is not None:
                    sector_navigation = sector_navigation and self.sector_navigation_before_photo(now)
                refresh_since = None
                if (full and source.maintenance_city_slot and not source.parked_overview_card
                        and not source.controller.reload_required
                        and (source.sector_recovery_city_slot or source.removal_recheck_at is None
                             or now < source.removal_recheck_at)):
                    refresh_since = self.overdue_sector_refresh(now, recovery=source.sector_recovery_city_slot)
                if photo_reserved and not source.sector_recovery_city_slot and (
                        refresh_since is None or self.photo_selected_at < refresh_since):
                    sector_navigation = False
                    refresh_since = None
                # This turn already belongs to secondary work. A newer city layer can
                # take one photo turn; the next contested photo goes before another reload.
                photo_turn = photo_reserved or (background_slot and self.photo_before_city(now))
                shared_since = (self.sector.navigation_wait_since(now)
                                if photo_turn and not source.sector_recovery_city_slot and self.sector.behind_city else None)
                if shared_since is not None:
                    sector_navigation = (self.last_sector_photo_turn is None
                                         or (self.last_photo_navigation_at or 0) > self.last_sector_photo_turn)
                    refresh_since = shared_since if sector_navigation else None
                if refresh_since is not None:
                    before = source.controller.adapter.last_action
                    sector_navigation = True
                if source.tile_priority_pending():
                    sector_navigation = False
                frame = self.sector.tick(allow_action=sector_navigation,
                                         allow_frame=True, stop_event=self.stop_event)
                if refresh_since is not None:
                    used = source.controller.adapter.last_action != before
                    LOG.info("sector_refresh_slot waited_s=%.2f used=%s photo_slot=%s",
                             now - refresh_since, used, shared_since is not None)
                    if used:
                        self.last_sector_refresh_slot_at = source.controller.adapter.last_action
                        source.last_maintenance_city_slot = self.last_sector_refresh_slot_at
                        if shared_since is not None:
                            self.last_sector_photo_turn = self.last_sector_refresh_slot_at
                        photo_reserved = False
                        allow_action = False
                if frame is not None:
                    self.reader.observe(frame)
                    self._offer_sector_frames()
                    if full and not frame.hits and not source.candidates:
                        self.save_reference(frame)
            elif self.reader.phase != "read":
                # Other views can still record arrivals during a card's click cooldown.
                # Don't discard the verified neighbourhood for a pending click
                # when the rest of that district reaches its retry deadline.
                queued = self.reader.frame
                slot = (source.profile.min_interval_ms + source.profile.frame_interval_ms) / 1000
                if queued.local_tiles is not None and self.reader.unread:
                    # The previous reader may have spent our next slot closing
                    # its balloon. Give the verified clip one more turn, never
                    # an unbounded extension. _click revalidates the pixels.
                    last_action = source.controller.adapter.last_action or 0
                    age_at_action = max(0, last_action - queued.snapshot.captured_monotonic)
                    slot += min(slot, age_at_action)
                revisit = self.reader.clean_page and (
                    queued.local_tiles is None or monotonic() - queued.snapshot.captured_monotonic >= slot)
                frame = self.sector.tick(allow_action=False, allow_frame=True, stop_event=self.stop_event,
                                         except_page=None if revisit else self.reader.frame.page)
                if frame is not None:
                    self.reader.observe(frame)
                    self._offer_sector_frames()
        sector_turn = (full and not source.parked_overview_card and not source.controller.reload_required
                       and self.sector_before_city(now))
        initial_action = allow_action or sector_turn or (city_clear and self.sector_has_priority(now))
        if refinement_due and self.event is None and self.on_sector_location is not None:
            if self.stepper.neighbor_pending:
                self.close_photo()
            before = source.controller.adapter.last_action
            ordinary_refine_slot = ((allow_action or background_slot) and not source.first_city_read_waiting()
                                    and source.reserved_overview_position(monotonic()) is None)
            unread = self.reader is not None and self.reader.unread
            refine_action = (first_delivery_slot or ordinary_refine_slot) and (
                not unread or self.refinement.first_navigation_ready)
            self.refinement.step(allow_action=refine_action, stop_event=self.stop_event,
                                 on_location=self.on_sector_location)
            if source.controller.adapter.last_action != before:
                self.last_refinement_attempt = source.controller.adapter.last_action
                initial_action = allow_action = False
        if self.reader is not None:
            if self.reader.busy:
                self._advance_reader(initial_action)
                if self.reader.busy and self.stepper.navigated_at is None:
                    allow_action = False
        if self.event is None:
            if self.stepper.neighbor_pending:
                self.stepper.step_neighbor(allow_action=allow_action and not source.tile_priority_pending(),
                                           stop_event=self.stop_event)
            return False
        photo_turn = photo_reserved or (background_slot and not refinement_due and self.photo_before_city(monotonic()))
        return self._advance_photo(confirmed, allow_action=allow_action or photo_turn,
                                   photo_turn=photo_turn, photo_reserved=photo_reserved)

    def _capture_while_idle(self, deadline):
        """Use only the remaining inter-frame budget, never a click or navigation."""
        now = monotonic()
        if (self.attempt is None or self.event is None or self.stepper.navigated_at is None
                or self.stepper.photo is not None or now < self.next_idle_capture
                or now + MAX_STEP_MS / 1000 > deadline or self.source.tile_priority_pending()
                or (self.stop_event is not None and self.stop_event.is_set())):
            return False
        self.next_idle_capture = now + 0.5
        adapter = self.source.controller.adapter
        try:
            adapter.check_halted()
            identifier = self.event["trfev"]
            if identifier not in (self.waiting_ids() or ()):
                self.close_photo("no_longer_eligible")
                return False
            self.idle_location_ready |= self._advance_photo(set(), allow_action=False, photo_turn=False,
                                                            photo_reserved=False, deadline=deadline)
            if self.stepper.photo is not None:
                LOG.info("background_marker_idle_capture trfev=%s elapsed_s=%.3f frame_budget_left_s=%.3f",
                         identifier, monotonic() - now, deadline - monotonic())
        except SourceHalted:
            self.close_photo("source_halted")
            raise
        except (sqlite3.Error, PlaywrightError, ValueError) as error:
            self.close_photo(f"error:{type(error).__name__}")
            adapter.check_halted()
            LOG.warning("background_marker_idle_deferred reason=%s", type(error).__name__)
        return True

    def _advance_photo(self, confirmed, *, allow_action, photo_turn, photo_reserved, yield_old=False, deadline=None):
        source = self.source
        identifier = self.event["trfev"]
        location_ready = False

        def begin_attempt():
            if self.stop_event is not None and self.stop_event.is_set():
                return False
            current = self.waiting_ids()
            if not current or (identifier in self.state.absent and identifier not in confirmed):
                return False
            self.attempt = self.state.record_detail_preview_attempt(identifier, current)
            if self.attempt:
                self.last_photo_navigation_at = monotonic()
                self.source.service_photo_idle = self._capture_while_idle
                self.next_idle_capture = self.last_photo_navigation_at + 0.5
                LOG.info("background_marker_action_slot trfev=%s attempt=%d reserved=%s queued_s=%.2f "
                         "last_blocker=%s vector=%s",
                         identifier, self.attempt, photo_turn, self.last_photo_navigation_at - self.photo_selected_at,
                         self.photo_blocker or "none", identifier in self.vector_photo_ids())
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

        adapter = source.controller.adapter
        previous_action = adapter.last_action
        # A screenshot is passive but can still occupy the owner thread. Fit
        # it inside the shared cooldown if an unread marker is waiting. The
        # finished worker result can be collected even on a deferred turn.
        now = monotonic()
        unread = ((self.reader is not None and self.reader.unread)
                  or any(not source.recently_read_for_refresh(position, now)
                         for position in source.unread_overview_positions - source.overview_attempt_times.keys()))
        # Hand new vector IDs to the first-text path before a screenshot
        # or a contested navigation can occupy the Playwright owner.
        if adapter.drain_vectors is not None and (allow_action or self.stepper.navigated_at is not None):
            adapter.drain_vectors()
            adapter.check_halted()
        priority = source.tile_priority_pending()
        allow_capture = self.windows is not None or not (
            (priority or unread) and adapter.action_ready(monotonic() + MAX_STEP_MS / 1000))
        reserved_turn = (allow_action and photo_reserved and (yield_old or self._photo_turn_due(now))
                         and self.photo_wait_reason(now) is None)
        budget_ms = MAX_STEP_MS if deadline is None else min(MAX_STEP_MS, int((deadline - monotonic()) * 1_000))
        can_navigate = reserved_turn or (allow_action and (self.windows is not None or not (priority or unread)))
        result = self.stepper.step(self.event, allow_action=can_navigate,
                                   begin_attempt=begin_attempt, allow_setup=True, allow_capture=allow_capture,
                                   on_location=on_location, budget_ms=budget_ms,
                                   stop_event=self.stop_event)
        if photo_reserved and source.controller.adapter.last_action != previous_action:
            source.last_maintenance_city_slot = source.controller.adapter.last_action
        if result.state == "waiting":
            return location_ready
        event = self.event
        if result.state != "done" or identifier not in (self.waiting_ids() or ()):
            # Navigation already reserved the retry deadline. Starting a new
            # cooldown after waiting for tiles would charge the wait twice.
            if result.state == "failed" and self.attempt is None:
                self.state.defer_detail_preview(identifier)
            self.close_photo(result.reason or "no_longer_eligible")
            return location_ready
        location = self.photo_location(event, result.location)
        if location is None:
            self.close_photo("location_rejected")
            return location_ready
        saved = self.state.complete_detail_preview(identifier, result.preview, location=location,
                                                   card_time=result.card_time)
        if saved:
            now = monotonic()
            LOG.info("detail_preview_stored trfev=%s selected_to_stored_s=%.2f navigation_to_stored_s=%.2f",
                     identifier, now - self.photo_selected_at, now - self.last_photo_navigation_at)
            self.source.service_photo_idle = None
            self.event = self.attempt = self.photo_selected_at = self.photo_confirmed_at = None
            self.photo_blocker = self.photo_wait_logged_at = None
        else:
            self.close_photo("storage_rejected")
        return saved or location_ready
