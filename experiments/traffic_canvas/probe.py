"""Local Canvas/DOM demo and offline detection on user-provided images."""

import argparse
import json
import math
import re
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import cv2 as cv
import numpy as np

if __package__:
    from .state import record_seen_id
else:
    from state import record_seen_id


ROOT = Path(__file__).resolve().parent
BALLOON = ".traffic-road-event-balloon:visible"
FIELD = ".traffic-road-event-content-view__"
ACCIDENT_TITLES = {"дтп", "accident", "kaza", "trafik kazası"}
COORDINATE_PAIR = re.compile(r"\(\s*([+-]?\d{1,3}\.\d+)\s*,\s*([+-]?\d{1,3}\.\d+)\s*\)")
MULTI_SCALES = (0.75, 0.875, 1.0, 1.125, 1.25, 1.5)


@dataclass(frozen=True)
class Coordinates:
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Accident:
    title: str
    description: str | None
    shown_time: str | None
    source: str | None
    address: str | None
    coordinates: Coordinates | None


@dataclass(frozen=True)
class Location:
    address: str | None
    coordinates: Coordinates
    method: str
    accuracy: str
    accuracy_m: float | None = None


@dataclass(frozen=True)
class Detection:
    x: int
    y: int
    score: float
    width: int | None = None
    height: int | None = None


def coordinates_from_description(description):
    if not description:
        return None
    pairs = COORDINATE_PAIR.findall(description)
    if len(pairs) == 1:
        latitude, longitude = map(float, pairs[0])
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return Coordinates(latitude, longitude)
    return None


def parse_card_fields(fields):
    def field(name):
        value = fields.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f"Поле карточки {name} должно быть строкой или null.")
        return " ".join(value.split()) or None

    title = field("title")
    if title is None or title.casefold() not in ACCIDENT_TITLES:
        return None
    description = field("description")
    return Accident(
        title=title,
        description=description,
        shown_time=field("shown_time"),
        source=field("source"),
        address=field("address"),
        coordinates=coordinates_from_description(description),
    )


def parse_card(balloon, timeout_ms=None, *, include_source=True):
    def field(suffix):
        element = balloon.locator(FIELD + suffix)
        return element.inner_text(timeout=timeout_ms) if element.count() else None

    title = field("title")
    if title is None or not title.strip():
        raise ValueError("В открытой карточке отсутствует заголовок.")
    if " ".join(title.split()).casefold() not in ACCIDENT_TITLES:
        return None
    fields = {
        "title": title, "description": field("description"),
        "shown_time": field("time"), "address": field("address"),
    }
    if include_source:
        fields["source"] = field("source-link")
    return parse_card_fields(fields)


def trfev_from_url(url):
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("trfev", [])
    if len(values) == 1 and values[0].strip():
        return values[0]
    return None


def decode_image(data):
    image = cv.imdecode(np.frombuffer(data, dtype=np.uint8), cv.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError("Не удалось декодировать изображение.")
    return image


def scaled_templates(templates, scales):
    variants = []
    for template in templates:
        if template.ndim != 2 or not template.size:
            raise ValueError("Шаблон должен быть непустым полутоновым изображением.")
        height, width = template.shape
        sizes = {(round(width * scale), round(height * scale)) for scale in scales}
        for size in sorted(sizes):
            if min(size) < 3:
                raise ValueError("Шаблон после изменения масштаба должен быть не меньше 3 × 3.")
            if size == (width, height):
                variants.append(template)
            else:
                method = cv.INTER_AREA if size[0] < width else cv.INTER_LINEAR
                variants.append(cv.resize(template, size, interpolation=method))
    return variants


def find_markers(image, templates, threshold):
    candidates = []
    for template in templates:
        height, width = template.shape
        if height > image.shape[0] or width > image.shape[1]:
            continue
        if np.ptp(template) == 0:
            raise ValueError("Шаблон должен содержать значок с ненулевым контрастом.")
        scores = cv.matchTemplate(image, template, cv.TM_CCOEFF_NORMED)
        above_threshold = scores >= threshold
        if not above_threshold.any():
            continue
        peaks = above_threshold & (scores == cv.dilate(scores, np.ones((3, 3), np.uint8)))
        rows, columns = np.nonzero(peaks)
        for y, x in zip(rows, columns):
            point = Detection(int(x) + width // 2, int(y) + height // 2, float(scores[y, x]), width, height)
            candidates.append((point, min(width, height) / 2))
    selected = []
    for point, radius in sorted(candidates, key=lambda item: item[0].score, reverse=True):
        if all(math.hypot(point.x - other.x, point.y - other.y) > min(radius, other_radius)
               for other, other_radius in selected):
            selected.append((point, radius))
    return [point for point, _ in selected]


def evaluate_markers(detections, expected, tolerance):
    unmatched = list(expected)
    hits = 0
    for point in sorted(detections, key=lambda item: item.score, reverse=True):
        distances = [math.hypot(point.x - x, point.y - y) for x, y in unmatched]
        if distances and min(distances) <= tolerance:
            unmatched.pop(distances.index(min(distances)))
            hits += 1
    return {"tp": hits, "fp": len(detections) - hits, "fn": len(unmatched)}


def estimate_local_coordinates(point, width, height):
    # This fixture uses a flat north-up Web Mercator camera at (0, 0), zoom 15.
    world_size = 256 * 2**15
    x = (point.x - width / 2) / world_size
    y = (point.y - height / 2) / world_size
    return Coordinates(
        round(math.degrees(math.atan(math.sinh(-2 * math.pi * y))), 6),
        round(360 * x, 6),
    )


def read_card_at(page, canvas, x, y, timeout_ms=900):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    balloon = page.locator(BALLOON)
    try:
        page.evaluate("closeCard()")
        canvas.click(position={"x": x, "y": y}, timeout=timeout_ms)
        balloon.wait_for(timeout=timeout_ms)
        accident = parse_card(balloon, timeout_ms)
        trfev = trfev_from_url(page.url)
    except (PlaywrightTimeout, ValueError):
        return {"status": "card_error", "trfev": None, "card": None}
    finally:
        if not page.is_closed():
            # Invalidate delayed replies as well as closing any visible fixture card.
            page.evaluate("closeCard()")
    return {
        "status": "ok" if accident is not None else "not_accident",
        "trfev": trfev,
        "card": asdict(accident) if accident is not None else None,
    }


def scan_scene(page, canvas, template, database):
    image = decode_image(canvas.screenshot(scale="css"))
    points = find_markers(image, [template], threshold=0.88)
    events = []
    unconfirmed = []
    for point in points:
        observed = read_card_at(page, canvas, point.x, point.y)
        if observed["status"] != "ok":
            unconfirmed.append(asdict(point))
            continue
        card = observed["card"]
        trfev = observed["trfev"]

        location = None
        if card["coordinates"] is not None:
            location = Location(card["address"], Coordinates(**card["coordinates"]),
                                "card_description", "unknown")
        elif trfev == "local-user-1":
            # The separately observed point supplied by the user for this fixture.
            location = Location(
                "улица Серафимовича", Coordinates(55.745219, 37.613476),
                "map_context_menu", "approximate",
            )
        test_estimate = None
        if location is None:
            test_estimate = estimate_local_coordinates(point, image.shape[1], image.shape[0])
        events.append({
            "marker": asdict(point),
            "trfev": trfev,
            "card": card,
            "location": asdict(location) if location is not None else None,
            "test_map_estimate": asdict(test_estimate) if test_estimate is not None else None,
            "new": record_seen_id(database, trfev),
        })
    return {"detected": len(points), "unconfirmed": unconfirmed, "events": events}


def load_scene(page, timeout_ms=None):
    fixtures = [
        (ROOT / "fixtures" / name).read_text(encoding="utf-8")
        for name in (
            "accident_with_coordinates.html", "accident_without_coordinates.html",
            "accident_user_without_details.html",
        )
    ]
    page.goto((ROOT / "scene.html").as_uri(), timeout=timeout_ms)
    page.evaluate("html => loadFixtures(html)", fixtures)
    return page.locator("#map")


def open_scene(browser):
    page = browser.new_page(viewport={"width": 900, "height": 720})
    page.route(re.compile(r"^https?://"), lambda route: route.abort())
    return page, load_scene(page)


def run_demo(executable=None, channel=None):
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, channel=channel)
        state_path = Path(directory) / "seen.db"
        try:
            with closing(sqlite3.connect(state_path)) as database:
                database.execute("CREATE TABLE seen_events (trfev TEXT PRIMARY KEY NOT NULL)")
                page, canvas = open_scene(browser)
                template = decode_image(page.locator("#template").screenshot(scale="css"))
                first = scan_scene(page, canvas, template, database)
                repeat = scan_scene(page, canvas, template, database)
                page.locator("#add-marker").click()
                next_frame = scan_scene(page, canvas, template, database)
                page.context.close()
            with closing(sqlite3.connect(state_path)) as database:
                page, canvas = open_scene(browser)
                page.locator("#add-marker").click()
                new_browser_context = scan_scene(page, canvas, template, database)
                page.context.close()
            return {
                "first": first,
                "repeat": repeat,
                "next_frame": next_frame,
                "new_browser_context": new_browser_context,
            }
        finally:
            browser.close()


def pixel(value):
    try:
        x, y = map(int, value.split(","))
    except ValueError as error:
        raise argparse.ArgumentTypeError("Укажи X,Y целыми числами.") from error
    if x < 0 or y < 0:
        raise argparse.ArgumentTypeError("Пиксельные координаты должны быть неотрицательными.")
    return x, y


def run_image(args):
    templates = [decode_image(path.read_bytes()) for path in args.template]
    for path, rectangle in args.template_crop:
        reference = decode_image(Path(path).read_bytes())
        try:
            x, y, width, height = map(int, rectangle.split(","))
        except ValueError as error:
            raise ValueError("Размеры обрезки задаются целыми числами X,Y,W,H.") from error
        if (min(x, y) < 0 or min(width, height) <= 0
                or x + width > reference.shape[1] or y + height > reference.shape[0]):
            raise ValueError("Прямоугольник шаблона должен находиться целиком в опорном кадре.")
        templates.append(reference[y:y + height, x:x + width])
    image = decode_image(args.image.read_bytes())
    templates = scaled_templates(templates, args.scale or [1.0])
    elapsed = []
    for _ in range(5):
        started = time.perf_counter()
        positions = find_markers(image, templates, args.threshold)
        elapsed.append((time.perf_counter() - started) * 1000)
    result = {
        "width": image.shape[1], "height": image.shape[0],
        "templates": len(templates), "threshold": args.threshold,
        "median_ms": round(statistics.median(elapsed), 1),
        "detections": [asdict(point) for point in positions],
    }
    if args.expected is not None or args.expect_empty:
        result["evaluation"] = evaluate_markers(positions, args.expected or [], args.tolerance)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Прогон на локальной странице.")
    browser = demo.add_mutually_exclusive_group()
    browser.add_argument("--browser-executable")
    browser.add_argument("--channel", choices=("chrome", "msedge"))
    image = commands.add_parser("image", help="Поиск по локальному кадру без запуска браузера.")
    image.add_argument("--image", type=Path, required=True)
    image.add_argument("--template", type=Path, action="append", default=[])
    image.add_argument("--template-crop", nargs=2, metavar=("IMAGE", "X,Y,W,H"),
                       action="append", default=[])
    ground_truth = image.add_mutually_exclusive_group()
    ground_truth.add_argument("--expected", type=pixel, action="append")
    ground_truth.add_argument("--expect-empty", action="store_true")
    image.add_argument("--threshold", type=float, default=0.88)
    image.add_argument("--scale", type=float, action="append", help="Множитель размера шаблона.")
    image.add_argument("--tolerance", type=float, default=8)
    args = parser.parse_args()
    if args.command == "demo":
        result = run_demo(args.browser_executable, args.channel)
    else:
        if not (args.template or args.template_crop):
            parser.error("Нужен шаблон --template или обрезка --template-crop.")
        if not (0 < args.threshold <= 1 and math.isfinite(args.tolerance) and args.tolerance >= 0):
            parser.error("Порог должен быть в диапазоне (0, 1], допуск — конечным и неотрицательным.")
        if any(not math.isfinite(scale) or scale <= 0 for scale in args.scale or []):
            parser.error("Масштаб шаблона должен быть конечным и положительным.")
        result = run_image(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
