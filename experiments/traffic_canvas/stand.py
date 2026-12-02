"""Generate labelled detector inputs and record a Playwright scenario locally."""

import argparse
import json
import random
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .benchmark import benchmark
from .core import DetectorConfig, Frame, Processor
from .coverage import Bounds, estimate_miss_probability, project, projected_location, unproject, viewports
from .probe import decode_image, open_scene, read_card_at
from .replay import differences, replay
from .state import SQLiteState, event_store


FIXTURE_POINT = "(45.035470, 38.975313)"
EMPTY_EXPECTED = {"available": True, "notified": [], "duplicates": [], "unknown": 0, "read_errors": 0}


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def accident(identifier, x, y, **details):
    return {"id": identifier, "x": x, "y": y, "kind": "accident", **details}


def seeded_scenario(seed):
    rng = random.Random(seed)
    ax, ay = 140 + rng.randrange(12), 106 + rng.randrange(12)
    first = accident("A", ax, ay, description=FIXTURE_POINT, time="2 декабря, 01:12")
    second = {**first, "id": "B"}
    broken = accident("D", 413, 219, cardError=True)

    def frame(name, at_ms, patch, **expect):
        return {"name": name, "at_ms": at_ms, "patch": patch,
                "expected": {**EMPTY_EXPECTED, **expect}}

    return [
        frame("first", 0, {"replace": True, "upsert": [first]}, notified=["A"]),
        frame("repeat", 35, {}, duplicates=["A"]),
        frame("same-coordinate", 80, {"upsert": [second]}, notified=["B"], duplicates=["A"]),
        frame("moved-and-edited", 132, {"upsert": [{
            "id": "A", "x": ax + 47, "description": "Уточнение (45.036470, 38.976313).",
        }]}, duplicates=["A", "B"]),
        frame("removed", 181, {"remove": ["A"]}, duplicates=["B"]),
        frame("returned", 229, {"upsert": [first]}, duplicates=["A", "B"]),
        frame("missing-id", 270, {"replace": True, "upsert": [
            accident("C", 276, 195, missingId=True),
        ]}, unknown=1),
        frame("card-error", 318, {"replace": True, "upsert": [broken]}, read_errors=1),
        frame("recovered-and-batch", 372, {
            "loadDelayMs": 50, "cardDelayMs": 70,
            "upsert": [{"id": "D", "cardError": False}, accident("E", 186, 218)],
        }, notified=["D", "E"]),
        frame("outage", 427, {"available": False}, available=False),
        frame("pan-and-zoom", 480, {
            "view": {"x": 49, "y": 45, "scale": 1.25, "theme": "dark", "background": "blocks"},
        }, duplicates=["D", "E"]),
        frame("restart", 540, {"replace": True, "upsert": [first, second]}, duplicates=["A", "B"]),
    ]


def render(page, patch):
    page.evaluate("patch => applyFrame(patch)", patch)
    return page.locator("#map-status").inner_text() != "Карта недоступна"


def template_assets(page):
    assets = {}
    for theme in ("light", "dark"):
        render(page, {"view": {"theme": theme}})
        assets[f"template-{theme}.png"] = page.locator("#template").screenshot(scale="css")
    render(page, {"view": {"theme": "light"}})
    return assets


def capture_templates(page, directory):
    assets = template_assets(page)
    for name, pixels in assets.items():
        (directory / name).write_bytes(pixels)
    return list(assets)


@dataclass(frozen=True)
class ScenarioSnapshot:
    frame: Frame
    definition: dict
    view: dict
    png: bytes
    render_ms: float
    page: object


class SimulatorSource:
    def __init__(self, browser, seed=47, card_timeout_ms=320):
        self.browser = browser
        self.seed = seed
        self.card_timeout_ms = card_timeout_ms

    def template_assets(self):
        page, _ = open_scene(self.browser)
        try:
            return template_assets(page)
        finally:
            page.context.close()

    def templates(self):
        return [decode_image(data) for data in self.template_assets().values()]

    def snapshots(self):
        page, canvas = open_scene(self.browser)
        view = {"x": 0, "y": 0, "scale": 1}
        try:
            for definition in seeded_scenario(self.seed):
                patch = definition["patch"]
                if definition["name"] == "restart":
                    page.context.close()
                    page, canvas = open_scene(self.browser)
                    view = {"x": 0, "y": 0, "scale": 1}
                view = {**view, **patch.get("view", {})}
                started = time.perf_counter()
                available = render(page, patch)
                render_ms = (time.perf_counter() - started) * 1000
                screen = canvas.screenshot(scale="css")
                frame = Frame(
                    definition["name"], "simulator", decode_image(screen) if available else None,
                    partial(read_card_at, page, canvas, timeout_ms=self.card_timeout_ms),
                    partial(projected_location, view),
                )
                yield ScenarioSnapshot(frame, definition, view, screen, round(render_ms, 1), page)
        finally:
            page.context.close()

    def frames(self):
        for snapshot in self.snapshots():
            yield snapshot.frame


def capture_benchmark(browser, directory, seed):
    directory.mkdir(parents=True, exist_ok=True)
    page, canvas = open_scene(browser)
    try:
        templates = capture_templates(page, directory)
        samples = []
        cases = [
            ("light", "roads", 1, False, False),
            ("dark", "blocks", 1, False, False),
            ("light", "blocks", 0.75, False, False),
            ("dark", "roads", 1.25, False, False),
            ("dark", "blocks", 1.5, True, False),
            ("light", "roads", 0.875, False, True),
        ]
        for split, split_seed in (("calibration", seed), ("validation", seed + 1009)):
            rng = random.Random(split_seed)
            for index, (theme, background, scale, occluded, empty) in enumerate(cases, 1):
                x, y = 110 + rng.randrange(100), 75 + rng.randrange(65)
                events = [
                    {"id": "W", "x": 420 / scale, "y": 175 / scale, "kind": "roadworks"},
                    {"id": "X", "x": 335 / scale, "y": 234 / scale, "kind": "closure"},
                ]
                if not empty:
                    events.extend([
                        accident("A", x / scale, y / scale),
                        accident("B", (x + 60) / scale, (y + 85) / scale),
                    ])
                render(page, {
                    "replace": True, "upsert": events,
                    "view": {"theme": theme, "scale": scale, "background": background},
                    "occlusions": [[x + 4, y - 22, 24, 44]] if occluded else [],
                })
                expected = [[item["x"], item["y"]] for item in page.evaluate("groundTruth()")
                            if item["kind"] == "accident"]
                name = f"scene-{index}"
                file = f"{split}-{name}.png"
                (directory / file).write_bytes(canvas.screenshot(scale="css"))
                samples.append({
                    "name": name, "frame": file, "split": split, "seed": split_seed,
                    "theme": theme, "background": background, "scale": scale,
                    "occluded": occluded, "expected": expected,
                })
        manifest = directory / "manifest.json"
        save_json(manifest, {"origin": "synthetic_canvas", "templates": templates, "samples": samples})
        return manifest
    finally:
        page.context.close()


def run_scenario(browser, directory, seed, validation_state):
    directory.mkdir(parents=True, exist_ok=True)
    source = SimulatorSource(browser, seed)
    assets = source.template_assets()
    for name, pixels in assets.items():
        (directory / name).write_bytes(pixels)
    detector = DetectorConfig().detector([decode_image(data) for data in assets.values()])
    checks, frames, notifications = [], [], []
    for snapshot in source.snapshots():
        frame = snapshot.frame
        available = frame.image is not None
        record = {
            "name": frame.name, "at_ms": snapshot.definition["at_ms"],
            "available": available, "view": snapshot.view, "expected": snapshot.definition["expected"],
            "frame": f"{len(frames):02d}-{frame.name}.png",
        }
        with event_store(validation_state) as database:
            result = Processor(detector, SQLiteState(database), notifications.append).process(frame)
        checks.append({"name": frame.name, "result": result, "render_ms": snapshot.render_ms,
                       "differences": differences(record, result)})
        (directory / record["frame"]).write_bytes(snapshot.png)
        # Record replies even where the tested detector did not find a marker.
        markers = snapshot.page.evaluate("groundTruth()") if available else []
        record["responses"] = [
            {"x": item["x"], "y": item["y"], **frame.read_card(item["x"], item["y"])}
            for item in markers
        ]
        frames.append(record)
    manifest = directory / "manifest.json"
    save_json(manifest, {"seed": seed, "templates": list(assets), "frames": frames})
    return manifest, checks, notifications


def check_fields(checks):
    results = {item["name"]: item for item in checks}

    def event(frame, identifier):
        events = results[frame]["result"]["events"]
        return next((item for item in events if item["trfev"] == identifier), {})

    first = event("first", "A")
    colocated = event("same-coordinate", "B")
    moved = event("moved-and-edited", "A")
    unknown = event("missing-id", None)
    delayed = event("recovered-and-batch", "D")
    checks = {
        "read-title-and-time": (
            first.get("card", {}).get("title") == "ДТП"
            and first.get("card", {}).get("shown_time") == "2 декабря, 01:12"
        ),
        "parse-card-coordinates": first.get("location") == {
            "coordinates": {"latitude": 45.035470, "longitude": 38.975313},
            "method": "card_description", "accuracy": "unknown",
            "address": None, "accuracy_m": None,
        },
        "separate-colocated-events": (
            colocated.get("new") is True
            and colocated.get("location") == first.get("location")
        ),
        "keep-id-after-moving-and-editing": (
            moved.get("new") is False
            and moved.get("location", {}).get("coordinates") == {
                "latitude": 45.036470, "longitude": 38.976313,
            }
        ),
        "missing-fields-and-projection": (
            bool(unknown) and unknown["new"] is None
            and all(unknown["card"][field] is None for field in ("description", "shown_time", "coordinates"))
            and unknown["location"]["method"] == "simulated_projection"
        ),
        "delayed-frame-and-card": (
            results["recovered-and-batch"]["render_ms"] >= 40 and delayed.get("new") is True
        ),
    }
    return checks


def run_coverage(browser, state_path):
    x, y = project(38.98, 45.03)
    a = unproject(x, y)
    b = unproject(x + 1100, y + 530)
    bounds = Bounds(a["longitude"], b["latitude"], b["longitude"], a["latitude"])
    grid = viewports(bounds, zoom=15, overlap=0.25)
    events = [accident("boundary", x + 510, y + 143), accident("inside", x + 960, y + 453)]
    page, canvas = open_scene(browser)
    try:
        template = decode_image(page.locator("#template").screenshot(scale="css"))
        detector = DetectorConfig(scales=(1,)).detector([template])
        observations = []
        notifications = []
        source_times = []
        started = time.perf_counter()
        with event_store(state_path) as database:
            processor = Processor(detector, SQLiteState(database), notifications.append, bounds)
            for index, view in enumerate(grid, 1):
                available = render(page, {"replace": True, "upsert": events, "view": view})
                pixels = decode_image(canvas.screenshot(scale="css")) if available else None
                source_times.append(round((time.perf_counter() - started) * 1000, 1))
                frame = Frame(
                    f"coverage-{index}", "simulator", pixels, partial(read_card_at, page, canvas),
                    partial(projected_location, view),
                )
                result = processor.process(frame)
                observations.append({
                    "viewport": index, "notified": result["notified"], "duplicates": result["duplicates"],
                    "read_errors": result["read_errors"],
                })
        elapsed = (time.perf_counter() - started) * 1000
        notified_ids = sorted(event["trfev"] for event in notifications)
        duplicates = [identifier for view in observations for identifier in view["duplicates"]]
        return {
            "bounds": bounds.__dict__, "viewports": len(grid), "cycle_ms": round(elapsed, 1),
            "observations": observations, "sample_offsets_ms": source_times,
            "notifications": notified_ids,
            "passed": (notified_ids == ["boundary", "inside"] and "boundary" in duplicates
                       and all(record["read_errors"] == 0 for record in observations)),
            "miss_probability_single_visit": [
                {"lifetime_ms": lifetime, "probability": round(estimate_miss_probability(lifetime, elapsed), 3)}
                for lifetime in (100, 250, 500)
            ],
        }
    finally:
        page.context.close()


def main():
    from playwright.sync_api import sync_playwright
    import tempfile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--channel", choices=("chrome", "msedge"))
    parser.add_argument("--seed", type=int, default=47)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        states = Path(directory)
        browser = playwright.chromium.launch(channel=args.channel)
        try:
            corpus = capture_benchmark(browser, args.output / "synthetic_inputs", args.seed)
            detector = benchmark(corpus, args.output / "synthetic_detector")
            recording, checks, notifications = run_scenario(
                browser, args.output / "recording", args.seed, states / "live.db",
            )
            covered = run_coverage(browser, states / "coverage.db")
        finally:
            browser.close()
        playback = replay(recording, states / "replay.db", speed=0)
    e2e_errors = [{"frame": item["name"], **item["differences"]}
                  for item in checks if item["differences"]]
    fields = check_fields(checks)
    summary = {
        "seed": args.seed, "detector": detector["totals"], "e2e_frames": len(checks),
        "e2e_errors": e2e_errors, "field_checks": fields,
        "notifications": [event["trfev"] for event in notifications],
        "replay_passed": playback["passed"], "coverage": covered,
    }
    save_json(args.output / "stand.json", {**summary, "e2e": checks, "replay": playback})
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not e2e_errors and all(fields.values()) and playback["passed"] and covered["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
