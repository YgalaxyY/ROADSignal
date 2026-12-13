"""Boundary navigation budgets across windows and restarts, without a browser or network."""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from experiments.traffic_canvas.probe import Coordinates, Location
from experiments.traffic_canvas.state import event_store

from .detail_preview import DetailStep, _target
from .history import ParserState
from .sector_refine import SectorRefinement
from .yandex import SECTOR_ZOOMS


class BoundaryBudgetTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(event_store(":memory:"))
        self.start = datetime.now(timezone.utc) - timedelta(minutes=3)
        self.accept = Mock(return_value=False)
        self.restart()
        with self.db:
            self.db.executemany("INSERT INTO parser_events (trfev, payload) VALUES (?, '{}')",
                                [("boundary",), ("other",)])

    def restart(self):
        self.state = ParserState(self.db, None, "yandex_live")
        self.queue = SectorRefinement(Mock(), state=self.state)
        self.queue.stepper = Mock(target=None, navigated_at=None)

    def event(self, sector="west", seconds=0, *, identifier="boundary", shift=0):
        ts = (self.start + timedelta(seconds=seconds)).isoformat()
        return {
            "trfev": identifier, "source": "yandex_live", "origin": "live", "confirmed": True,
            "observation_valid": True, "data_freshness": "confirmed",
            "observed_at": ts, "road_event_generation": ts,
            "event_url": f"https://yandex.com/maps/35/krasnodar/traffic/?trfev={identifier}",
            "map_observation": {"sector": sector, "zoom": SECTOR_ZOOMS[sector]},
            "overview_point": {"latitude": 45.10 + shift, "longitude": 38.98},
        }

    def navigate(self, result=DetailStep("failed", reason="page_closed"), *, zoom=16):
        def action(event, *, begin_attempt, **kwargs):
            if not begin_attempt():
                return DetailStep("failed", reason="attempt_ineligible")
            self.queue.stepper.target = SimpleNamespace(camera=SimpleNamespace(zoom=zoom))
            return result

        self.queue.stepper.step.side_effect = action
        self.queue.stepper.target = None
        self.queue.jobs["boundary"].ready_at = 0
        return self.queue.step(allow_action=True, on_location=self.accept)

    def budget(self):
        return self.state.refinement_budget("boundary")

    def test_detail_vector_still_requires_geographic_acceptance(self):
        self.assertTrue(self.queue.offer(self.event()))
        match = Location(None, Coordinates(45.1, 38.98), "map_detail_vector", "approximate", 100)
        self.assertFalse(self.navigate(DetailStep("done", location=match)))
        self.accept.assert_called_once_with(self.event(), match)
        self.accept.return_value = True
        self.assertTrue(self.navigate(DetailStep("done", location=match), zoom=17))
        self.assertEqual(self.budget().status, "resolved")

    def test_rejected_vector_leaves_same_page_for_more_precise_center(self):
        self.assertTrue(self.queue.offer(self.event()))
        match = Location(None, Coordinates(45.1, 38.98), "map_detail_vector", "approximate", 100)
        self.assertFalse(self.navigate(DetailStep("done", location=match), zoom=17))
        self.assertEqual(self.queue.active_id, "boundary")
        self.queue.stepper.close.assert_not_called()
        center = Location(None, match.coordinates, "map_center", "approximate", 30)
        self.accept.return_value = True
        self.queue.stepper.step.side_effect = None
        self.queue.stepper.step.return_value = DetailStep("done", location=center)
        self.assertTrue(self.queue.step(allow_action=False, on_location=self.accept))
        self.assertEqual(self.budget().attempts, 1)
        self.assertEqual(self.budget().status, "resolved")

    def test_unverified_zoom_uses_remaining_slot_at_alternate_scale(self):
        self.assertTrue(self.queue.offer(self.event()))
        hint = Location(None, Coordinates(45.1, 38.98), "public_card_footprint", "approximate", 200)
        self.navigate(DetailStep("done", location=hint))
        self.navigate(DetailStep("failed", reason="selected_marker_unverified_z17"), zoom=17)
        self.navigate()
        call = self.queue.stepper.step.call_args
        self.assertTrue(call.kwargs["retry_z16"])
        target = _target(call.args[0], recenter=True, retry_z16=call.kwargs["retry_z16"])
        self.assertEqual(target.camera.zoom, 16)
        self.assertEqual(target.location, hint)
        self.assertEqual(self.budget().attempts, 3)
        self.assertEqual(self.budget().status, "exhausted")
        self.accept.assert_not_called()

    def test_global_limit_survives_crash_restart_and_alternating_views(self):
        self.assertTrue(self.queue.offer(self.event()))
        self.navigate(DetailStep("waiting", reason="navigation_commit"))
        self.restart()  # crash before the first result
        self.assertTrue(self.queue.offer(self.event(), restoring=True))
        self.assertFalse(self.queue.due)
        self.assertTrue(self.queue.offer(self.event("east", 1)))
        self.navigate(DetailStep("failed", reason="timeout:map_loading"))
        self.restart()
        self.assertTrue(self.queue.offer(self.event("west", 2)))
        self.navigate()
        self.assertEqual((self.budget().attempts, self.budget().status), (3, "exhausted"))
        self.assertFalse(self.queue.pending)
        self.queue.jobs["boundary"].expires = 0
        self.db.execute("UPDATE parser_refinement_cooldowns SET retry_at = 0")
        self.db.commit()
        self.assertFalse(self.queue.offer(self.event("east", 3, shift=.01)))
        self.restart()
        self.assertFalse(self.queue.offer(self.event("west", 4)))
        self.assertFalse(self.queue.offer(self.event("north", 1, shift=.001)))
        self.assertFalse(self.queue.offer(self.event("south", 5)))  # same camera target
        self.assertTrue(self.queue.offer(self.event("south", 5, shift=.001)))
        self.assertFalse(self.queue.offer(self.event("west", 6)))
        self.navigate()
        self.restart()
        self.assertFalse(self.queue.offer(self.event("east", 7)))
        self.assertTrue(self.queue.offer(self.event("south", 8, shift=.001)))
        self.navigate(DetailStep("failed", reason="timeout:selected_marker_unverified"))
        self.restart()
        self.assertFalse(self.queue.offer(self.event("north", 9)))
        self.assertEqual((self.budget().attempts, self.budget().status), (5, "exhausted"))
        self.accept.assert_not_called()

    def test_off_center_hint_never_publishes_and_final_rejection_is_durable(self):
        self.assertTrue(self.queue.offer(self.event()))
        point = Coordinates(45.1, 38.98)
        hint = Location(None, point, "map_detail_projection", "approximate", 50)
        self.navigate(DetailStep("done", location=hint))
        self.accept.assert_not_called()
        center = Location(None, point, "map_center", "approximate", 20)
        self.assertFalse(self.navigate(DetailStep("done", location=center), zoom=17))
        self.accept.assert_called_once_with(self.event(), center)
        self.restart()
        self.assertFalse(self.queue.offer(self.event("east", 1)))
        self.assertEqual((self.budget().attempts, self.budget().status), (2, "exhausted"))
        better = self.event("north", 2, shift=.001)
        better["location"] = {"method": "map_overview_projection", "coordinates": self.event()["overview_point"]}
        self.assertTrue(self.queue.offer(better))
        self.navigate()
        self.assertEqual(self.budget().attempt_limit, 3)
        self.assertEqual(self.budget().status, "exhausted")
        target = self.queue.stepper.step.call_args.args[0]
        self.assertEqual(target["location"]["coordinates"], better["overview_point"])

    def test_resolved_or_removed_never_navigates_again(self):
        self.accept.return_value = True
        self.assertTrue(self.queue.offer(self.event()))
        center = Location(None, Coordinates(45.1, 38.98), "map_center", "approximate", 30)
        self.assertTrue(self.navigate(DetailStep("done", location=center)))
        self.restart()
        self.assertEqual(self.budget().status, "resolved")
        self.assertFalse(self.queue.offer(self.event("north", 1)))
        removed = self.event(identifier="other")
        self.db.execute("UPDATE parser_events SET status = 'REMOVED' WHERE trfev = 'other'")
        self.assertFalse(self.state.begin_refinement_attempt(removed, 0, 3, 30))

    def test_lost_delivery_state_or_missing_viewport_releases_page(self):
        self.queue.first_delivery_pending = lambda key: None if key == "boundary" else True
        self.assertTrue(self.queue.offer(self.event()))
        self.assertTrue(self.queue.offer(self.event(identifier="other")))
        self.queue.step(allow_action=True, on_location=self.accept)
        self.assertIsNone(self.queue.active_id)
        self.queue.stepper.step.return_value = DetailStep("waiting", reason="location_window_setup")
        self.queue.step(allow_action=True, on_location=self.accept)
        self.assertEqual(self.queue.stepper.step.call_args.args[0]["trfev"], "other")
        self.assertFalse(self.queue.due)
        self.assertIsNone(self.budget())
        self.assertIsNone(self.state.refinement_budget("other"))

    def test_waiting_for_a_slot_does_not_pin_the_queue_or_charge_navigation(self):
        self.assertTrue(self.queue.offer(self.event()))
        self.queue.stepper.step.return_value = DetailStep("waiting", reason="page_slot")
        self.queue.step(allow_action=False, on_location=self.accept)
        self.queue.navigation_ready_at -= 61
        with self.assertLogs("traffic_parser.sector_refine", level="WARNING"):
            self.queue.step(allow_action=False, on_location=self.accept)
        self.assertIsNone(self.queue.active_id)
        self.assertFalse(self.queue.due)
        self.assertIsNone(self.budget())

    def test_legacy_expired_entry_and_stale_attempt_cannot_buy_a_new_batch(self):
        with self.db:
            self.db.execute("DROP TABLE parser_refinement_cooldowns")
            self.db.execute("""CREATE TABLE parser_refinement_cooldowns (
                trfev TEXT PRIMARY KEY, retry_at REAL, observed_at TEXT, generation TEXT,
                zoom REAL, latitude REAL, longitude REAL)""")
            ts = self.start.isoformat()
            self.db.execute("INSERT INTO parser_refinement_cooldowns VALUES ('boundary',0,?,?,13,45,39)", (ts, ts))
        self.restart()
        self.assertFalse(self.queue.offer(self.event("east", 1)))
        self.assertTrue(self.queue.offer(self.event("center", 2)))
        self.navigate()
        self.assertFalse(self.state.begin_refinement_attempt(self.event("north", 3), 3, 5, 30))
        self.assertEqual(self.budget().attempts, 4)
