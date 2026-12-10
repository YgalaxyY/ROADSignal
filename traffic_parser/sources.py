"""Local geographic planning and an adapter for existing Replay recordings."""

from dataclasses import asdict, replace

from experiments.traffic_canvas.coverage import Bounds, coverage_plan, project
from experiments.traffic_canvas.probe import ROOT

from .browser import Measurements, ViewSnapshot


PILOT = Bounds(39.012, 45.023, 39.048, 45.041)
CITY_SCENARIO = Bounds(38.82, 44.98, 39.18, 45.17)
CANVAS_SIZE = (640, 360)
REPLAY_RECORDING_DIR = ROOT / "artifacts" / "stand" / "recording"
DEFAULT_REPLAY_MANIFEST = REPLAY_RECORDING_DIR / "manifest.json"


def plan_report(bounds, zooms, overlap, size):
    return {
        "kind": "coverage", "source": "web_mercator_model", "bounds": asdict(bounds),
        "region_px": list(size), "overlap": overlap,
        "scales": [{"zoom": zoom, "areas": len(coverage_plan(bounds, zoom, overlap, size))}
                   for zoom in zooms],
    }


def pilot_steps(bounds, zoom, overlap):
    from experiments.traffic_canvas.stand import accident

    plan = coverage_plan(bounds, zoom, overlap, CANVAS_SIZE)
    center = ((bounds.west + bounds.east) / 2, (bounds.south + bounds.north) / 2)
    marker = accident("pilot-marker", *project(*center))
    return [{
        "name": f"pilot-{index}", "area_id": area["area_id"],
        "patch": {"replace": True, "upsert": [marker], "view": area["view"]},
    } for index, area in enumerate(plan, 1)]


class RecordedSource:
    def __init__(self, replay, diagnostics=False):
        self.replay = replay
        self.name = replay.source
        self.diagnostics = diagnostics
        self.timings = Measurements()
        self.items = iter(zip(replay.manifest["frames"], replay.frames(), strict=True))

    def frames(self):
        self.timings.reset()
        self.candidates = []
        self.rejected = 0
        item, frame = self.timings.measure("recorded_read", next, self.items)
        self.area_id = item.get("area_id") or "recorded"
        available = frame.image is not None
        png = None
        if self.diagnostics and available:
            from experiments.traffic_canvas.capture import local_asset

            path = local_asset(self.replay.root, item["frame"])
            png = self.timings.measure("diagnostic_input", path.read_bytes)
        self.snapshot = ViewSnapshot(available, item.get("view"), png=png,
                                     observed_at=item.get("observed_at"),
                                     source_state="ready" if available else "unavailable")

        def read_card(x, y):
            reply = self.timings.measure("card", frame.read_card, x, y)
            if reply["status"] == "not_accident":
                self.rejected += 1
            if reply["trfev"] and self.name == "real_capture":
                evidence = self.replay.manifest["origin"].get("light_card_observation", {})
                if evidence.get("trfev") == reply["trfev"]:
                    return {**reply, "event_url": evidence.get("url")}
            return reply

        def locate(x, y):
            return self.timings.measure("location", frame.locate_pixel, x, y) if frame.locate_pixel else None

        origin = self.replay.manifest.get("origin", {}).get("kind", "synthetic")
        yield replace(frame, read_card=read_card, locate_pixel=locate, observation={
            "observed_at": self.snapshot.observed_at, "area_id": self.area_id, "origin": origin,
        })
