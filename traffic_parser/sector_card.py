"""Cooperative reading of public accident cards on the verified sector view."""

import logging
import math
import time
from contextlib import suppress
from dataclasses import asdict, dataclass

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

from experiments.traffic_canvas.probe import BALLOON, decode_image, parse_card_fields, trfev_from_url

from .browser import click_point
from .detail_preview import ANCHOR_MATCH_CSS, _remaining_ms, read_card_geometry
from .sector_watch import NO_FRAME_SECONDS
from .yandex import OVERVIEW_MARKER_RECHECK_SECONDS


LOG = logging.getLogger(__name__)


@dataclass
class _Sighting:
    fingerprint: tuple
    version: str
    first_at: str
    checked: bool = False
    attempted_at: float = -math.inf


class SectorCardReader:
    def __init__(self, source):
        self.source = source
        self.adapter = source.controller.adapter
        self.sightings = {}
        self.views = {}
        self.pending = {}
        self.outside = {}
        self.confirmed_id = None
        self.frame = self.current = self.hit = self.previous_card = self.previous_root = None
        self.nearby = ()
        self.phase = None
        self.expires = 0.0

    @property
    def busy(self):
        return self.phase is not None

    @property
    def awaiting_click(self):
        return self.phase == "click"

    @property
    def unread(self):
        return self.awaiting_click and self.sightings[(self.hit.x, self.hit.y)].attempted_at == -math.inf

    @property
    def clean_page(self):
        return self.awaiting_click and self.previous_card is None

    def _release(self):
        if self.previous_root is not None:
            with suppress(PlaywrightError):
                self.previous_root.dispose()
        self.frame = self.current = self.hit = self.previous_card = self.previous_root = None
        self.nearby = ()
        self.phase = None

    def reset(self):
        self._release()
        self.confirmed_id = None
        self.pending.clear()
        self.outside.clear()
        self.views.clear()
        self.sightings.clear()

    def release_repeat(self):
        if self.clean_page and not self.unread:
            self._release()

    def observe(self, frame):
        """Track first pixels per fixed camera even while another view is reading a card."""
        camera = frame.snapshot.camera
        name = camera["sector_name"]
        if self.clean_page and self.frame.page is frame.page:
            # The camera is still free while we wait for a click. A newer
            # frame supersedes the queued one, including when a mark is gone.
            self._release()
        layout = (frame.snapshot.view, camera["capture_box_css"], camera["device_pixel_ratio"])
        old_layout, previous = self.views.get(name, (None, {}))
        if old_layout != layout:
            previous = {}
        sightings = {}
        self.views[name] = layout, sightings
        self.pending.pop(name, None)
        if not frame.hits:
            self.outside.pop(name, None)
            return sightings
        image = decode_image(frame.snapshot.png)
        outside = set()
        for hit in frame.hits:
            position = hit.x, hit.y
            # Use the same conservative guard as the city overview. Keep
            # uncertain points for ID checks and subsequent boundary refinement.
            if self.source.overview_filter is not None and not self.source.overview_filter(
                    self.source.overview_focus_hint(frame.snapshot, hit.x, hit.y)):
                outside.add(position)
                continue
            fingerprint = self.source.overview_fingerprint(hit, frame.hits, image, allow_close=True)
            if fingerprint is None:
                continue
            saved = previous.get(position)
            same = saved is not None and self.source.overview_marker_matches(saved.fingerprint, fingerprint)
            if not same or saved.version != frame.batch[0]:
                # Closing a balloon changes pixels around the icon. Keep only the
                # click deadline at an uninterrupted, isolated pixel position.
                # On a new layer keep the cooldown only for a strict match. Never
                # transfer a card ID or first-seen time to the new observation.
                keep_deadline = (saved is not None and saved.checked
                                 and not saved.fingerprint[3] and not fingerprint[3]
                                 and saved.fingerprint[:2] == fingerprint[:2]
                                 and (saved.version == frame.batch[0] or same))
                saved = _Sighting(fingerprint, frame.batch[0], frame.snapshot.observed_at,
                                  checked=keep_deadline,
                                  attempted_at=saved.attempted_at if same or keep_deadline else -math.inf)
            sightings[position] = saved
        if outside and self.outside.get(name) != (frame.batch[0], outside):
            LOG.info("sector_%s_skip_outside_city batch=%s positions=%s", name, frame.batch[0],
                     ",".join(f"{x}:{y}" for x, y in sorted(outside)))
        self.outside[name] = frame.batch[0], outside
        # Bound the waiting list to the newest frame from each camera. Never
        # reuse a pending frame after a click or across a layer change.
        if sightings:
            self.pending[name] = frame
        return sightings

    def offer_pending(self, frame_is_current, *, first_only=False):
        if self.source.on_sector_card is None or self.source.detail_detector is None:
            return False

        def priority(name):
            sightings = self.views[name][1].values()
            return min((s.attempted_at, s.first_at) for s in sightings)

        if self.busy:
            # Only a repeat on an untouched page can be displaced by a new mark.
            if (not self.clean_page or self.unread
                    or not (first_only or any(priority(name)[0] == -math.inf for name in self.pending))):
                return False
            self._release()
        for name in sorted(self.pending, key=priority):
            frame = self.pending.pop(name)
            if (frame.snapshot.data_freshness != "confirmed"
                    or (first_only and priority(name)[0] != -math.inf)):
                continue
            self.sightings = self.views[name][1]
            self.frame, self.current = frame, frame_is_current
            if self._select() and frame_is_current(frame):
                return True
            self._release()
        return False

    def _select(self, previous=None):
        now = time.monotonic()
        interval = self.source.profile.min_interval_ms / 1000
        if previous is not None and self.adapter.independent_views:
            # Another card costs a click and a close, each paced per window.
            # Leave one further action interval for a clean sector frame.
            # Unread positions remain eligible on the next verified frame.
            captured = self.frame.snapshot.captured_monotonic
            if captured is not None and now - captured >= NO_FRAME_SECONDS - 3 * interval:
                LOG.info("sector_card_yield_for_frame view=%s age_s=%.1f",
                         self.frame.snapshot.camera["sector_name"], now - captured)
                return False
        candidates = []
        for hit in self.frame.hits:
            sighting = self.sightings.get((hit.x, hit.y))
            cooldown = OVERVIEW_MARKER_RECHECK_SECONDS if sighting and sighting.checked else interval
            if sighting is None or now - sighting.attempted_at < cooldown:
                continue
            if previous is not None:
                if sighting.attempted_at != -math.inf:
                    continue
                geo = previous
                radius = max(hit.width or 18, hit.height or 18) / 2 + 3
                left, top = geo["cardLeft"], geo["cardTop"]
                if (left - radius <= hit.x <= left + geo["cardWidth"] + radius
                        and top - radius <= hit.y <= top + geo["cardHeight"] + radius):
                    continue
            candidates.append((sighting.attempted_at, hit))
        if not candidates:
            return False
        # A balloon opens above its marker. Reading the upper neighbour first keeps the lower one clickable.
        tile_positions = self.frame.snapshot.camera.get("tile_positions", ())
        self.hit = min(candidates, key=lambda item: (
            item[0], (item[1].x, item[1].y) not in tile_positions, item[1].y, -item[1].score,
        ))[1]
        self.phase, self.previous_card = "click", previous
        # Waiting for the shared action slot does not consume the card read
        # timeout. step() checks the full batch and _click() rechecks pixels.
        self.expires = math.inf
        return True

    def step(self, *, allow_action, budget_ms=450, stop_event=None):
        if not self.busy:
            return "done"
        self.adapter.require_event_access()
        frame = self.frame
        if budget_ms <= 0:
            return "waiting"
        clean_before_click = self.awaiting_click and self.previous_card is None and not frame.page.is_closed()
        name = frame.snapshot.camera["sector_name"]
        slot = "sector" if name == "north" else name
        if ((stop_event is not None and stop_event.is_set()) or frame.page is not getattr(self.adapter, f"{slot}_page")
                or frame.page.is_closed() or time.monotonic() >= self.expires
                or (self.phase not in ("close", "closing") and not self.current(frame))):
            LOG.info("sector_%s_read_invalidated phase=%s position=%d:%d batch=%s",
                     name, self.phase, self.hit.x, self.hit.y, frame.batch[0])
            self._release()
            return "rescan" if clean_before_click else "failed"
        if self.phase == "close" and allow_action:
            # Background pages can take more than one polling step to make
            # the close button actionable. Avoid tearing down a healthy map.
            budget_ms = max(budget_ms, 1500)
        deadline = min(self.expires, time.monotonic() + budget_ms / 1000)
        try:
            if self.phase == "closing":
                result = ("waiting" if trfev_from_url(frame.page.url) or frame.page.locator(BALLOON).count()
                          else "done")
            elif self.phase == "read":
                result = self._read(deadline, stop_event)
            elif allow_action and budget_ms > 0 and self.adapter.action_ready(time.monotonic(), slot):
                result = (self._click(deadline, stop_event) if self.phase == "click"
                          else self._close_card(deadline, stop_event))
            else:
                return "waiting"
        except PlaywrightTimeout:
            self.adapter.check_halted()
            LOG.info("sector_%s_card_timeout phase=%s budget_ms=%d", name, self.phase, budget_ms)
            if self.phase == "close":
                # The click may already have taken effect. Check the URL and
                # balloon on the next pass without issuing a second click.
                self.phase = "closing"
                self.expires = time.monotonic() + self.source.card_timeout_ms / 1000
                return "waiting"
            result = "failed"
        if (result == "failed" and clean_before_click and self.phase == "click"
                and not trfev_from_url(frame.page.url) and not frame.page.locator(BALLOON).count()):
            result = "rescan"
        if result != "waiting":
            if result != "done":
                LOG.info("sector_%s_read_%s phase=%s position=%d:%d batch=%s",
                         name, result, self.phase, self.hit.x, self.hit.y, frame.batch[0])
            self._release()
        return result

    def _click(self, deadline, stop_event):
        frame, hit = self.frame, self.hit
        page = frame.page
        balloon = page.locator(BALLOON)
        if self.previous_card is None:
            if trfev_from_url(page.url) or balloon.count():
                return "failed"
        else:
            previous_id = trfev_from_url(self.previous_card["href"])
            current = read_card_geometry(self.adapter, page, frame.snapshot.view, previous_id, deadline, poll=False)
            if current != self.previous_card:
                return "failed"
            self.previous_root = balloon.element_handle(timeout=_remaining_ms(deadline))
            if self.previous_root is None:
                return "failed"
        box = frame.snapshot.camera["capture_box_css"]
        point = click_point(box, page.viewport_size, hit.x, hit.y)
        if not self.adapter.map_canvas_at(frame.region, point):
            return "failed"
        # A layer can finish rendering at the same camera while the permitted action slot is occupied.
        radius = 2 * ANCHOR_MATCH_CSS + max(hit.width or 18, hit.height or 18)
        left, top = max(0, hit.x - radius), max(0, hit.y - radius)
        clip = {"x": box["x"] + left, "y": box["y"] + top,
                "width": min(box["width"], hit.x + radius + 1) - left,
                "height": min(box["height"], hit.y + radius + 1) - top}
        png = page.screenshot(clip=clip, scale="css", timeout=_remaining_ms(deadline))
        hits = [(p.x + left, p.y + top) for p in frame.detector(decode_image(png))]
        same = [xy for xy in hits if math.hypot(xy[0] - hit.x, xy[1] - hit.y) <= 2]
        if len(same) != 1 or not self.current(frame) or not self.adapter.map_canvas_at(frame.region, point):
            return "failed"
        # Include adjacent icons just outside the sector, which are absent from frame.hits.
        self.nearby = tuple(xy for xy in hits if xy != same[0])
        if ((self.previous_card is None and (trfev_from_url(page.url) or balloon.count()))
                or (self.previous_card is not None and page.url != self.previous_card["href"])
                or time.monotonic() >= deadline or (stop_event is not None and stop_event.is_set())):
            return "failed"
        sighting = self.sightings[(hit.x, hit.y)]
        sighting.attempted_at = time.monotonic()
        sighting.checked = False
        LOG.info("sector_%s_click position=%d:%d first_candidate_at=%s batch=%s",
                 frame.snapshot.camera["sector_name"], hit.x, hit.y, sighting.first_at, frame.batch[0])
        self.phase = "read"
        self.adapter.perform_action(page, page.mouse.click, *point)
        if self.source.tile_detection is not None:
            self.source.tile_detection.views[frame.snapshot.camera["sector_name"]].mark_used((hit.x, hit.y))
        self.expires = time.monotonic() + self.source.card_timeout_ms / 1000
        return self._read(deadline, stop_event) if time.monotonic() < deadline else "waiting"

    def _read(self, deadline, stop_event):
        frame, hit = self.frame, self.hit
        page = frame.page
        identifier = trfev_from_url(page.url)
        if not identifier or (self.previous_card and identifier == trfev_from_url(self.previous_card["href"])):
            return "waiting"
        geo = read_card_geometry(self.adapter, page, frame.snapshot.view, identifier, deadline, poll=False)
        if geo is None:
            return "waiting"
        distance = math.hypot(geo["anchorX"] - hit.x, geo["anchorY"] - hit.y)
        if (distance > ANCHOR_MATCH_CSS or any(
                math.hypot(geo["anchorX"] - x, geo["anchorY"] - y) <= distance + 2 for x, y in self.nearby)):
            return "waiting"
        if self.previous_card is not None:
            card_fields = geo["card"]
            if (not any(card_fields.get(k) and card_fields[k] != self.previous_card["card"].get(k)
                        for k in ("description", "shown_time", "address"))
                    or not page.locator(BALLOON).evaluate("(el, old) => el !== old", self.previous_root,
                                                           timeout=_remaining_ms(deadline))):
                return "waiting"
        card = parse_card_fields(geo["card"])
        if (card is None or not self.current(frame)
                or read_card_geometry(self.adapter, page, frame.snapshot.view, identifier, deadline, poll=False) != geo
                or (stop_event is not None and stop_event.is_set())):
            return "waiting"
        first = self.sightings[(hit.x, hit.y)]
        reply = {"status": "ok", "trfev": identifier, "card": asdict(card), "event_url": geo["href"]}
        registered = self.source.record_sector_card(frame, hit, reply, first.first_at,
                                                    anchor=(geo["anchorX"], geo["anchorY"]))
        first.checked = registered is not None
        self.confirmed_id = identifier
        LOG.info("sector_%s_card_confirmed trfev=%s registered=%s first_candidate_at=%s batch=%s position=%d:%d",
                 frame.snapshot.camera["sector_name"], identifier, registered, first.first_at, frame.batch[0], hit.x, hit.y)
        if self.previous_root is not None:
            self.previous_root.dispose()
            self.previous_root = None
        if not self._select(previous=geo):
            self.phase = "close"
            self.expires = math.inf
        return "waiting"

    def _close_card(self, deadline, stop_event):
        page = self.frame.page
        if not trfev_from_url(page.url) and not page.locator(BALLOON).count():
            return "done"
        close = page.locator(self.source.profile.close_selector).filter(visible=True)
        if (trfev_from_url(page.url) != self.confirmed_id or close.count() != 1
                or (stop_event is not None and stop_event.is_set())):
            return "failed"
        self.adapter.perform_action(page, close.click, timeout=_remaining_ms(deadline))
        self.adapter.check_access(page)
        LOG.info("sector_%s_close trfev=%s since_click_s=%.2f", self.frame.snapshot.camera["sector_name"],
                 self.confirmed_id, time.monotonic() - self.sightings[(self.hit.x, self.hit.y)].attempted_at)
        if not trfev_from_url(page.url) and not page.locator(BALLOON).count():
            return "done"
        self.phase = "closing"
        self.expires = time.monotonic() + self.source.card_timeout_ms / 1000
        return "waiting"
