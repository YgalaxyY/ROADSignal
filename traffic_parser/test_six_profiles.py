"""Verify the managed six-view plan without opening Chrome or Telegram."""

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from traffic_bot import city_live

from .live_profile import LiveProfile
from .road_event_tiles import tiles_covering
from .sector_plan import sector_profiles
from .sector_watch import SectorGroup
from .tile_detection import TileDetection
from .yandex import YandexMapAdapter


class SixViewTests(unittest.TestCase):
    def setUp(self):
        self.city = LiveProfile.load(Path(__file__).with_name("yandex-live.krasnodar-z12.toml"))
        self.profiles = sector_profiles(self.city, "six")

    def test_six_is_opt_in_and_selects_z12(self):
        for extra, expected in (([], "districts"), (["--sectors", "six"], "six")):
            with self.subTest(mode=expected), patch.dict(os.environ), patch.object(
                sys, "argv", ["city_live", "--check-config", *extra]
            ), patch.object(city_live.subprocess, "call", return_value=0) as worker:
                self.assertEqual(city_live.main(), 0)
                command = worker.call_args.args[0]
                self.assertEqual(command[command.index("--sectors") + 1], expected)
                self.assertEqual(command[command.index("--live-profile") + 1], city_live.CITY_PROFILES[12])
                self.assertIn("--check-config", command)

    def test_preserves_city_coverage_and_adds_targeted_views(self):
        previous = sector_profiles(self.city, "districts")
        self.assertEqual({name: self.profiles[name] for name in previous}, previous)
        self.assertEqual(self.profiles["north"], sector_profiles(self.city, "north")["north"])
        west, east = (self.profiles[name].overview for name in ("west", "east"))
        area = self.city.overview
        self.assertEqual((west.west, east.east), (area.west, area.east))
        self.assertLess(east.west, west.east)
        for half in (west, east):
            self.assertEqual((half.south, half.north), (area.south, area.north))
        self.assertTrue(self.profiles["north"].overview.contains({"latitude": 45.14359, "longitude": 38.99947}))
        point = {"latitude": 45.02335, "longitude": 38.9878}
        self.assertFalse(previous["center"].overview.contains(point))
        self.assertTrue(self.profiles["south"].overview.contains(point))

    def test_registers_six_separate_tile_trackers_and_keeps_detail_slot(self):
        adapter = YandexMapAdapter(self.city)
        source = SimpleNamespace(controller=SimpleNamespace(adapter=adapter), profile=self.city)
        sectors = SectorGroup(source, self.profiles, reference_path=None)
        tiles = TileDetection(source, sectors.views["center"].detector, sectors)
        self.assertEqual(set(tiles.views), {"city", "center", "west", "east", "north", "south"})
        trackers = {view.tracker for view in tiles.views.values()}
        self.assertEqual(len(trackers), 6)
        self.assertNotIn(adapter.detail_road_event_tiles, trackers)
        for view in sectors.views.values():
            self.assertTrue(view.required)
            self.assertEqual(view.required, tiles.views[view.name].tracker.watch_images)

    def test_southern_view_keeps_old_strip_and_covers_east_of_center(self):
        south = self.profiles["south"]
        self.assertEqual(south.camera.zoom, 14)
        for lat, lon in ((45.009, 38.973), (45.0315, 39.038), (45.06044, 39.02488)):
            self.assertTrue(south.overview.contains({"latitude": lat, "longitude": lon}))
        self.assertEqual(len(tiles_covering(south.overview, 14)), 20)

    def test_missing_window_rejected_during_config_check(self):
        slots = tuple(slot for slot in YandexMapAdapter.background_slots if slot != "south")
        with patch.object(YandexMapAdapter, "background_slots", slots), self.assertRaisesRegex(ValueError, "south"):
            sector_profiles(self.city, "six")
