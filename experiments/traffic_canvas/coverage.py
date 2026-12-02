"""Repeatable viewport traversal in the simulator's flat Web Mercator projection."""

import argparse
import json
import math
from dataclasses import dataclass

from .probe import Coordinates, Location


WORLD_SIZE = 256 * 2**15
MAX_LATITUDE = 85.051128


@dataclass(frozen=True)
class Bounds:
    west: float
    south: float
    east: float
    north: float

    def __post_init__(self):
        if not (-180 <= self.west < self.east <= 180
                and -MAX_LATITUDE <= self.south < self.north <= MAX_LATITUDE):
            raise ValueError("Нужны границы west,south,east,north без пересечения антимеридиана.")

    def contains(self, point):
        return (self.west <= point["longitude"] <= self.east
                and self.south <= point["latitude"] <= self.north)


def project(longitude, latitude):
    return (
        WORLD_SIZE * (longitude + 180) / 360,
        WORLD_SIZE * (1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2,
    )


def unproject(x, y):
    return {
        "longitude": x * 360 / WORLD_SIZE - 180,
        "latitude": math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / WORLD_SIZE)))),
    }


def axis_origins(start, end, size, overlap):
    last = max(start, end - size)
    if last == start:
        return [(start + end - size) / 2]
    stride = size * (1 - overlap)
    count = math.ceil((last - start) / stride)
    return [start + (last - start) * index / count for index in range(count + 1)]


def viewports(bounds, zoom, overlap, width=640, height=360):
    if not (0 <= zoom <= 24 and 0 <= overlap < 1 and width > 0 and height > 0):
        raise ValueError("Нужны масштаб 0–24, перекрытие от 0 до 1 и положительные размеры.")
    scale = 2 ** (zoom - 15)
    left, top = project(bounds.west, bounds.north)
    right, bottom = project(bounds.east, bounds.south)
    span_x, span_y = width / scale, height / scale
    nx = max(1, math.ceil(max(0, right - left - span_x) / (span_x * (1 - overlap))) + 1)
    ny = max(1, math.ceil(max(0, bottom - top - span_y) / (span_y * (1 - overlap))) + 1)
    if nx * ny > 10000:
        raise ValueError("Сетка больше 10 000 областей. Уменьшите территорию или масштаб.")
    xs = axis_origins(left, right, span_x, overlap)
    ys = axis_origins(top, bottom, span_y, overlap)
    return [
        {"x": x, "y": y, "scale": scale}
        for row, y in enumerate(ys)
        for x in (xs if row % 2 == 0 else reversed(xs))
    ]


def point_from_pixel(view, x, y):
    return unproject(view["x"] + x / view["scale"], view["y"] + y / view["scale"])


def coverage_plan(bounds, zoom, overlap, size):
    return [{
        "area_id": f"z{zoom:g}:{view['x']:.6f}:{view['y']:.6f}:{size[0]}x{size[1]}",
        "view": view, "center": point_from_pixel(view, size[0] / 2, size[1] / 2),
    } for view in viewports(bounds, zoom, overlap, *size)]


def pixel_from_point(view, point):
    x, y = project(point["longitude"], point["latitude"])
    return (x - view["x"]) * view["scale"], (y - view["y"]) * view["scale"]


def projected_location(view, x, y):
    return Location(None, Coordinates(**point_from_pixel(view, x, y)), "simulated_projection", "approximate")


def estimate_miss_probability(lifetime_ms, sample_interval_ms):
    """Uniform start phase, one valid instantaneous sample per interval."""
    if lifetime_ms < 0 or sample_interval_ms <= 0:
        raise ValueError("Интервал должен быть положительным, время жизни неотрицательным.")
    return max(0.0, 1 - lifetime_ms / sample_interval_ms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bounds", type=float, nargs=4, required=True,
                        metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--zoom", type=float, required=True)
    parser.add_argument("--overlap", type=float, required=True)
    parser.add_argument("--size", type=int, nargs=2, default=(640, 360))
    args = parser.parse_args()
    try:
        grid = viewports(Bounds(*args.bounds), args.zoom, args.overlap, *args.size)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps({"zoom": args.zoom, "overlap": args.overlap, "size": args.size,
                      "viewports": grid}, indent=2))


if __name__ == "__main__":
    main()
