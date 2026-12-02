import json
import tempfile
import unittest
from pathlib import Path

import cv2 as cv
import numpy as np

from .coverage import Bounds, estimate_miss_probability, point_from_pixel, project, unproject, viewports
from .probe import coordinates_from_description, record_seen_id, scaled_templates, trfev_from_url
from .replay import event_store, replay
from .stand import seeded_scenario


class CoverageTests(unittest.TestCase):
    def test_grid_fills_area_in_serpentine_order_with_overlap(self):
        x, y = project(38.97, 45.03)
        a = unproject(x, y)
        b = unproject(x + 1100, y + 530)
        bounds = Bounds(a["longitude"], b["latitude"], b["longitude"], a["latitude"])
        grid = viewports(bounds, zoom=15, overlap=0.25)
        self.assertEqual(len(grid), 4)
        for px in range(0, 1101, 25):
            for py in range(0, 531, 10):
                self.assertTrue(any(
                    -1e-6 <= x + px - view["x"] <= 640 + 1e-6
                    and -1e-6 <= y + py - view["y"] <= 360 + 1e-6 for view in grid
                ))
        self.assertGreater(grid[1]["x"], grid[0]["x"])
        self.assertGreater(grid[2]["x"], grid[3]["x"])
        self.assertAlmostEqual(point_from_pixel(grid[0], 0, 0)["longitude"], bounds.west)
        self.assertGreater(len(viewports(bounds, zoom=16, overlap=0.25)), len(grid))

    def test_invalid_bounds_and_miss_probability(self):
        with self.assertRaises(ValueError):
            Bounds(170, 45, -170, 46)
        with self.assertRaises(ValueError):
            viewports(Bounds(38, 45, 39, 46), 15, 1.0)
        self.assertEqual(estimate_miss_probability(25, 100), 0.75)
        self.assertEqual(estimate_miss_probability(150, 100), 0)


class IdentityTests(unittest.TestCase):
    def test_persistence_and_unknown_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "seen.db"
            with event_store(path) as database:
                self.assertIsNone(record_seen_id(database, None))
                self.assertTrue(record_seen_id(database, "id-a"))
            with event_store(path) as database:
                self.assertFalse(record_seen_id(database, "id-a"))
                self.assertTrue(record_seen_id(database, "id-b"))

    def test_url_field_and_missing_coordinates(self):
        self.assertEqual(trfev_from_url("https://example.test/?trfev=opaque"), "opaque")
        for query in ("", "trfev=", "trfev=a&trfev=b"):
            self.assertIsNone(trfev_from_url(f"https://example.test/?{query}"))
        self.assertIsNone(coordinates_from_description(None))
        self.assertIsNone(coordinates_from_description("Длина 1,1 км"))


class ReplayTests(unittest.TestCase):
    def test_speed_reproducibility_and_comparison(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = np.full((24, 24), 200, np.uint8)
            cv.circle(template, (12, 12), 10, 25, -1)
            cv.line(template, (7, 7), (17, 17), 255, 3)
            frame = np.full((80, 80), 200, np.uint8)
            frame[28:52, 33:57] = template
            for name, image in (("template.png", template), ("frame.png", frame)):
                (root / name).write_bytes(cv.imencode(".png", image)[1].tobytes())
            reply = {
                "x": 45, "y": 40, "status": "ok", "trfev": "test",
                "card": {"title": "ДТП", "description": None, "coordinates": None},
            }
            frames = [
                {"name": name, "frame": "frame.png", "at_ms": at_ms, "available": True,
                 "view": {"x": 0, "y": 0, "scale": 1}, "responses": [reply],
                 "expected": {"notified": notified, "duplicates": duplicate}}
                for name, at_ms, notified, duplicate in (
                    ("first", 0, ["test"], []), ("second", 100, [], ["test"]),
                )
            ]
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"templates": ["template.png"], "frames": frames}), encoding="utf-8")
            waits = []
            first = replay(manifest, root / "first.db", speed=2, sleep=waits.append)
            second = replay(manifest, root / "second.db", speed=0, sleep=waits.append)
            self.assertTrue(first["passed"])
            self.assertTrue(second["passed"])
            self.assertEqual(first["frames"], second["frames"])
            self.assertEqual(waits, [0.05])
            repeated = replay(manifest, root / "first.db", speed=0)
            self.assertFalse(repeated["passed"])
            self.assertEqual(repeated["notifications"], [])

    def test_seed_and_multiscale_variants(self):
        self.assertEqual(seeded_scenario(47), seeded_scenario(47))
        self.assertNotEqual(seeded_scenario(47), seeded_scenario(49))
        variants = scaled_templates([np.zeros((20, 20), np.uint8)], [0.75, 1, 1.25])
        self.assertEqual([image.shape for image in variants], [(15, 15), (20, 20), (25, 25)])


if __name__ == "__main__":
    unittest.main()
