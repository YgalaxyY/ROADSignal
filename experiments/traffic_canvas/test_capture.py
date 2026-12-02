import json
import shutil
import tempfile
import unittest
from pathlib import Path

from .probe import ROOT
from .replay import ReplaySource, replay


class CaptureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "capture.json"
        self.state = self.root / "state.db"
        self.manifest = json.loads((ROOT / "capture.example.json").read_text(encoding="utf-8"))
        self.frame = self.manifest["frames"][0]
        self.marker = self.frame["responses"][0]
        for file in (self.frame["frame"], *self.manifest["templates"]):
            target = self.root / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / file, target)

    def write(self):
        self.path.write_text(json.dumps(self.manifest, ensure_ascii=False), encoding="utf-8")

    def run_capture(self):
        self.write()
        return replay(self.path, self.state, speed=0)

    def event(self):
        report = self.run_capture()
        self.assertTrue(report["passed"], report)
        return report["frames"][0]["result"]["events"][0]

    def test_correct_capture_and_coordinates_from_the_card(self):
        self.frame["observed_at"] = "2026-12-02T03:04:05+03:00"
        self.marker["control_location"] = {
            "coordinates": {"latitude": 45, "longitude": 38},
            "method": "map_context_menu", "accuracy": "approximate",
        }
        report = self.run_capture()
        self.assertTrue(report["passed"])
        self.assertEqual(report["frames"][0]["observed_at"], self.frame["observed_at"])
        event = report["frames"][0]["result"]["events"][0]
        self.assertEqual(event["trfev"], "A")
        self.assertEqual(event["location"]["method"], "card_description")
        self.assertEqual(event["location"]["coordinates"], {"latitude": 45.03547, "longitude": 38.975313})

    def test_missing_coordinates_stay_unknown_with_known_camera(self):
        self.marker["card"]["description"] = "Нет чисел"
        self.frame["view"]["center"] = {"latitude": 45.035, "longitude": 38.975}
        self.frame["view"]["zoom"] = 16
        event = self.event()
        self.assertIsNone(event["card"]["coordinates"])
        self.assertIsNone(event["location"])

    def test_missing_description_and_approximate_control_point(self):
        self.marker["card"].pop("description")
        point = {"latitude": 45, "longitude": 38}
        self.marker["control_location"] = {
            "coordinates": point, "method": "map_context_menu", "accuracy": "approximate",
            "accuracy_m": None,
        }
        event = self.event()
        self.assertIsNone(event["card"]["description"])
        self.assertIsNone(event["card"]["coordinates"])
        self.assertEqual(event["location"]["coordinates"], point)
        self.assertEqual(event["location"]["accuracy"], "approximate")
        self.assertIsNone(event["location"]["accuracy_m"])

    def test_missing_id_does_not_notify(self):
        self.marker["trfev"] = None
        self.frame["expected"].update(notified=[], unknown=1)
        event = self.event()
        self.assertIsNone(event["trfev"])
        self.assertIsNone(event["new"])

    def test_mismatch_in_image_metadata_is_rejected(self):
        cases = {
            "sha256": ("0" * 64, "SHA-256"),
            "image_size": ({"width": 640, "height": 999}, "размер изображения"),
            "view": ({"viewport": {"width": 640, "height": 360}, "crop": {"x": 1, "y": 0}}, "viewport"),
        }
        for key, (invalid, message) in cases.items():
            with self.subTest(key=key):
                original = self.frame[key]
                self.frame[key] = invalid
                self.write()
                with self.assertRaisesRegex(ValueError, message):
                    list(ReplaySource(self.path).frames())
                self.frame[key] = original

    def test_repeated_capture_uses_same_sqlite_state(self):
        first = self.run_capture()
        self.assertTrue(first["passed"])
        self.assertEqual(first["notifications"], ["A"])
        self.frame["expected"].update(notified=[], duplicates=["A"])
        second = self.run_capture()
        self.assertTrue(second["passed"])
        self.assertEqual(second["notifications"], [])
        self.assertFalse(second["frames"][0]["result"]["events"][0]["new"])

    def test_card_error_and_absent_card_are_read_errors(self):
        for status in ("card_error", "ok"):
            with self.subTest(status=status):
                self.marker.update(status=status, card=None)
                self.frame["expected"].update(notified=[], read_errors=1)
                report = self.run_capture()
                self.assertTrue(report["passed"], report)
                self.assertEqual(report["frames"][0]["result"]["events"], [])

    def test_origin_classifies_frames_and_never_uses_synthetic_projection_for_capture(self):
        self.marker["card"]["description"] = None
        self.frame["view"] = {"center": {"latitude": 45, "longitude": 38}, "zoom": 16}
        for kind, source_name in (("synthetic", "capture_fixture"), ("real", "real_capture")):
            with self.subTest(kind=kind):
                self.manifest["origin"]["kind"] = kind
                self.write()
                frame, = ReplaySource(self.path).frames()
                self.assertEqual(frame.source, source_name)
                self.assertIsNone(frame.locate_pixel(self.marker["x"], self.marker["y"]))
        self.manifest.pop("format")
        self.write()
        with self.assertRaisesRegex(ValueError, "capture-v1"):
            ReplaySource(self.path)

    def test_two_nearby_annotations_are_not_matched_to_one_hit(self):
        self.frame["responses"].append({**self.marker, "x": self.marker["x"] + 1, "trfev": "B"})
        self.frame["expected"].update(notified=[], read_errors=1)
        report = self.run_capture()
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["notifications"], [])


if __name__ == "__main__":
    unittest.main()
