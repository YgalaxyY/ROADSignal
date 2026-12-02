"""Sweep the overview detector on labelled local map images, without a browser."""

import argparse
import json
import math
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import cv2 as cv
import numpy as np

from .probe import Detection, MULTI_SCALES, decode_image, evaluate_markers, find_markers, scaled_templates


THRESHOLDS = (.65, .68, .70, .72, .75, .78, .80, .82, .84, .85)
SMALL_RANGE = (.875, 1.0, 1.125)


@dataclass(frozen=True)
class Image:
    color: np.ndarray
    gray: np.ndarray

    def crop(self, x, y, right, bottom):
        return Image(self.color[y:bottom, x:right], self.gray[y:bottom, x:right])

    def resize(self, size):
        return Image(cv.resize(self.color, size, interpolation=cv.INTER_AREA),
                     cv.resize(self.gray, size, interpolation=cv.INTER_AREA))


def load_image(root, sample):
    data = (root / sample["frame"]).read_bytes()
    buffer = np.frombuffer(data, np.uint8)
    color = cv.imdecode(buffer, cv.IMREAD_COLOR)
    if color is None:
        raise ValueError(f"Unreadable image: {sample['frame']}")
    image = Image(color, decode_image(data))
    if "rect" in sample:
        x, y, right, bottom = sample["rect"]
        if not (0 <= x < right <= color.shape[1] and 0 <= y < bottom <= color.shape[0]):
            raise ValueError(f"Invalid image crop: {sample['frame']}")
        image = image.crop(x, y, right, bottom)
    return image


def gray(image):
    return image.gray


def red(image):
    blue, green, channel = cv.split(image.color)
    return cv.subtract(channel, cv.max(blue, green))


def normalize_contrast(image):
    pixels = gray(image).astype(np.float32)
    residual = pixels - cv.GaussianBlur(pixels, (0, 0), 1.1)
    scale = cv.sqrt(cv.GaussianBlur(residual * residual, (0, 0), 2.0))
    return residual / np.maximum(scale, 3)


def masked_markers(image, templates, threshold):
    candidates = []
    for template, mask in templates:
        h, w = template.shape
        if h > image.shape[0] or w > image.shape[1]:
            continue
        scores = cv.matchTemplate(image, template, cv.TM_CCOEFF_NORMED, mask=mask)
        scores = np.where(np.isfinite(scores) & (np.abs(scores) <= 1.0001), scores, -1.0)
        peaks = (scores >= threshold) & (scores == cv.dilate(scores, np.ones((3, 3), np.uint8)))
        for y, x in zip(*np.nonzero(peaks), strict=True):
            candidates.append(Detection(int(x) + w // 2, int(y) + h // 2, float(scores[y, x]), w, h))
    chosen = []
    for hit in sorted(candidates, key=lambda candidate: candidate.score, reverse=True):
        if all(math.hypot(hit.x - other.x, hit.y - other.y) > min(
            hit.width, hit.height, other.width, other.height
        ) / 2 for other in chosen):
            chosen.append(hit)
    return chosen


def border_support(red_image, hit):
    radius = max(3, round(min(hit.width, hit.height) * .43))
    x, y = hit.x, hit.y
    height, width = red_image.shape
    if not (radius + 1 <= x < width - radius - 1 and radius + 1 <= y < height - radius - 1):
        return False
    half = radius // 2
    sides = (red_image[y-half:y+half+1, x-radius-1:x-radius+2],
             red_image[y-half:y+half+1, x+radius-1:x+radius+2],
             red_image[y-radius-1:y-radius+2, x-half:x+half+1],
             red_image[y+radius-1:y+radius+2, x-half:x+half+1])
    return sum(np.count_nonzero(side >= 70) >= 3 for side in sides) >= 3


def methods(reference, calibration, points):
    tight = reference.crop(2, 2, 19, 20)
    icon = reference.crop(5, 6, 17, 17)
    crops = [calibration.crop(x - 9, y - 9, x + 10, y + 10) for x, y in (points[0], points[2])]
    multisize = [tight, crops[0], crops[1].resize((16, 16))]
    mask = np.ones(tight.gray.shape, np.uint8)
    mask[:3, :3] = mask[:3, -3:] = mask[-3:, :3] = mask[-3:, -3:] = 0

    detectors = {}
    cli = {}
    for name, sources, scales, transform in (
        ("baseline", [reference], MULTI_SCALES, gray),
        ("crop", [tight], MULTI_SCALES, gray),
        ("pictogram", [icon], MULTI_SCALES, gray),
        ("single_scale", [reference], (1.0,), gray),
        ("size_range", [reference], SMALL_RANGE, gray),
        ("multisize", multisize, SMALL_RANGE, gray),
        ("contrast", [tight], MULTI_SCALES, normalize_contrast),
        ("red_border", [tight], MULTI_SCALES, red),
    ):
        templates = scaled_templates([transform(source) for source in sources], scales)
        detectors[name] = lambda image, threshold, transform=transform, templates=templates: find_markers(
            transform(image), templates, threshold
        )
        if transform is gray:
            cli[name] = (sources, scales)

    tight_variants = scaled_templates([gray(tight)], MULTI_SCALES)
    masks = [(variant, cv.resize(mask, variant.shape[::-1], interpolation=cv.INTER_NEAREST))
             for variant in tight_variants]
    detectors["mask"] = lambda image, threshold: masked_markers(gray(image), masks, threshold)

    def color_and_gray(image, threshold):
        color = red(image)
        return [hit for hit in detectors["crop"](image, threshold) if border_support(color, hit)]

    def css_resampled(image, threshold):
        height, width = image.gray.shape
        target = round(width / 1.153846), round(height / 1.153846)
        reduced = image.resize(target)
        sx, sy = width / target[0], height / target[1]
        return [Detection(round(h.x*sx), round(h.y*sy), h.score, round(h.width*sx), round(h.height*sy))
                for h in detectors["baseline"](reduced, threshold)]

    detectors["color_and_gray"] = color_and_gray
    detectors["css_resampled"] = css_resampled
    return detectors, cli


def measure(detect, image, threshold, sample, repetitions):
    duration = []
    for _ in range(repetitions):
        start = time.perf_counter()
        hits = detect(image, threshold)
        duration.append((time.perf_counter() - start) * 1000)
    counts = evaluate_markers(hits, sample["expected"], sample.get("tolerance", 8))
    tp, fp, fn = (counts[key] for key in ("tp", "fp", "fn"))
    return {"sample": sample["name"], "split": sample["split"], "threshold": threshold, **counts,
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None,
            "candidates": len(hits), "median_ms": round(statistics.median(duration), 2),
            "hits": [dict(x=h.x, y=h.y, w=h.width, h=h.height, score=round(h.score, 5)) for h in hits]}


def draw(path, image, sample, row):
    panel = image.color.copy()
    for left, top, right, bottom in sample.get("redact", ()):
        panel[top:bottom, left:right] = (215, 215, 215)
    for x, y in sample["expected"]:
        cv.drawMarker(panel, (x, y), (25, 190, 0), cv.MARKER_CROSS, 23, 1)
    for hit in row["hits"]:
        x, y, w, h = (hit[key] for key in ("x", "y", "w", "h"))
        corner = x - w // 2, y - h // 2
        cv.rectangle(panel, corner, (corner[0] + w - 1, corner[1] + h - 1), (255, 40, 160), 1)
        cv.putText(panel, f"{hit['score']:.2f}", (x + 8, max(9, y - 9)),
                   cv.FONT_HERSHEY_SIMPLEX, .34, (175, 0, 100), 1, cv.LINE_AA)
    path.write_bytes(cv.imencode(".png", panel)[1].tobytes())


def totals(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["split"], row["method"], row["threshold"]].append(row)
    results = []
    for (split, method, threshold), batch in grouped.items():
        counts = {key: sum(row[key] for row in batch) for key in ("tp", "fp", "fn")}
        tp, fp, fn = counts.values()
        results.append({"split": split, "method": method, "threshold": threshold, **counts,
                        "precision": tp / (tp + fp) if tp + fp else None,
                        "recall": tp / (tp + fn) if tp + fn else None,
                        "frames": len(batch), "max_candidates": max(row["candidates"] for row in batch),
                        "median_frame_ms": round(statistics.median(row["median_ms"] for row in batch), 2)})
    return results


def benchmark(manifest, output, repetitions):
    corpus = json.loads(manifest.read_text(encoding="utf-8"))
    root = manifest.parent
    samples = corpus["samples"]
    groups = defaultdict(set)
    for sample in samples:
        groups[sample["group"]].add(sample["split"])
    if any(len(splits) > 1 for splits in groups.values()):
        raise ValueError("Related frames must stay in one split.")
    calibration = [sample for sample in samples if sample["split"] == "calibration"]
    positive = next((sample for sample in calibration if len(sample["expected"]) >= 3), None)
    if positive is None:
        raise ValueError("A calibration frame needs at least three marked accidents.")
    frames = {sample["name"]: load_image(root, sample) for sample in calibration}
    image = frames[positive["name"]]
    reference = load_image(root, {"frame": corpus["template"]})
    variants, deployable = methods(reference, image, positive["expected"])
    # Select on the calibration scene before measuring any holdout.
    grid = {}
    for name, detect in variants.items():
        for t in THRESHOLDS:
            grid[name, t] = [measure(detect, frames[sample["name"]], t, sample, repetitions) | {"method": name}
                             for sample in calibration]
    rows = [row for batch in grid.values() for row in batch]
    eligible = {}
    for name in deployable:
        acceptable = [(t, sum(r["fp"] for r in batch)) for (method, t), batch in grid.items()
                      if method == name and all(not r["fn"] and r["fp"] <= 2 for r in batch)]
        if acceptable:
            fewest_false = min(fp for _, fp in acceptable)
            plateau = [t for t, fp in acceptable if fp == fewest_false]
            eligible[name] = plateau[len(plateau) // 2], fewest_false, len(plateau)
    if not eligible:
        raise ValueError("No single-stage CLI candidate satisfies the calibration budget.")
    # Prefer one template and a broad range of successful thresholds.
    method = min(eligible, key=lambda name: (
        eligible[name][1], len(deployable[name][0]), -eligible[name][2], len(deployable[name][1]),
        statistics.median(row["median_ms"] for row in grid[name, eligible[name][0]]),
    ))
    threshold = eligible[method][0]
    output.mkdir(parents=True, exist_ok=True)
    sources, scales = deployable[method]
    templates = []
    for i, source in enumerate(sources, start=1):
        path = output / f"overview-template-{i}.png"
        path.write_bytes(cv.imencode(".png", gray(source))[1].tobytes())
        templates.append(path.name)
    comparisons = {("baseline", .85), (method, threshold)}
    for (name, t), batch in grid.items():
        if (name, t) in comparisons:
            for sample, row in zip(calibration, batch, strict=True):
                draw(output / f"{sample['name']}-{name}-{t:.2f}.png", frames[sample["name"]], sample, row)
    for name in variants:
        t = min(THRESHOLDS, key=lambda t: (sum(r["fn"] for r in grid[name, t]),
                                           sum(r["fp"] for r in grid[name, t]), -t))
        row = next(row for row in grid[name, t] if row["sample"] == positive["name"])
        draw(output / f"method-{name}-{t:.2f}.png", image, positive, row)
    for sample in (item for item in samples if item["split"] != "calibration"):
        frame = load_image(root, sample)
        checks = set(comparisons)
        if sample["split"] == "validation":
            checks.update(("baseline", t) for t in THRESHOLDS)
        if sample["split"] == "stress":
            checks.add(("dark_reference", .85))
            if "dark_reference" not in variants:
                dark = gray(load_image(root, {"frame": corpus["dark_template"]}))
                dark_bank = scaled_templates([dark], MULTI_SCALES)
                variants["dark_reference"] = lambda im, t: find_markers(gray(im), dark_bank, t)
        for name, t in sorted(checks):
            row = measure(variants[name], frame, t, sample, repetitions) | {"method": name}
            rows.append(row)
            if (name, t) in comparisons:
                draw(output / f"{sample['name']}-{name}-{t:.2f}.png", frame, sample, row)
    report = {"opencv": cv.__version__, "repetitions": repetitions, "samples": samples,
              "baseline": {"threshold": .85, "scales": MULTI_SCALES, "template": corpus["template"]},
              "overview": {"method": method, "threshold": threshold, "scales": scales, "templates": templates},
              "totals": totals(rows), "measurements": rows}
    (output / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report["overview"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repetitions", type=int, default=3)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    print(json.dumps(benchmark(args.manifest, args.output, args.repetitions), indent=2))


if __name__ == "__main__":
    main()
