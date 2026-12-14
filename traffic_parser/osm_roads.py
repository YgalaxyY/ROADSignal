"""Find a street or a connected intersection in a local OpenStreetMap extract."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from experiments.traffic_canvas.probe import Coordinates


MOTOR_ROADS = frozenset({
    "motorway", "trunk", "primary", "secondary", "tertiary", "unclassified",
    "residential", "living_street", "service", "road",
})
WGS84_RADIUS_M = 6_378_137.0
WGS84_ECCENTRICITY_SQUARED = 6.69437999014e-3
Point = tuple[float, float]


def _point(value: object) -> Point | None:
    if not isinstance(value, dict):
        return None
    latitude, longitude = value.get("lat"), value.get("lon")
    if (type(latitude) in (int, float) and type(longitude) in (int, float)
            and -90 <= latitude <= 90 and -180 <= longitude <= 180):
        return latitude, longitude
    return None


@dataclass(frozen=True)
class _Road:
    name: str
    segments: tuple[tuple[Point, Point], ...]
    nodes: tuple[tuple[int, Point, tuple[int, ...]], ...]


def _named_road(element: object) -> _Road | None:
    if not isinstance(element, dict) or element.get("type") != "way":
        return None
    tags, geometry = element.get("tags"), element.get("geometry")
    if not isinstance(tags, dict) or not isinstance(geometry, list):
        return None
    highway, name = tags.get("highway"), tags.get("name") or tags.get("ref")
    if not isinstance(highway, str) or highway.removesuffix("_link") not in MOTOR_ROADS:
        return None
    if not isinstance(name, str) or not (name := " ".join(name.split())):
        return None

    points = [_point(vertex) for vertex in geometry]
    segments = tuple((start, end) for start, end in zip(points, points[1:])
                     if start is not None and end is not None)
    if not segments:
        return None
    nodes = element.get("nodes")
    connections = []
    if isinstance(nodes, list) and len(nodes) == len(points):
        for index, (node, point) in enumerate(zip(nodes, points)):
            if type(node) is not int or point is None:
                continue
            adjacent = nodes[max(0, index - 1):index] + nodes[index + 1:index + 2]
            connections.append((node, point, tuple(other for other in adjacent
                                                    if type(other) is int and other != node)))
    return _Road(name, segments, tuple(connections))


class OsmRoads:
    def __init__(self, roads: tuple[_Road, ...]):
        self._roads = roads
        # Index a way in every latitude band it crosses, including long through roads.
        self._bands: dict[int, list[tuple[int, float, float]]] = {}
        for index, road in enumerate(roads):
            latitudes, longitudes = zip(*(point for segment in road.segments for point in segment))
            entry = (index, min(longitudes), max(longitudes))
            for band in range(math.floor(min(latitudes) * 100), math.floor(max(latitudes) * 100) + 1):
                self._bands.setdefault(band, []).append(entry)
        self._first_band = min(self._bands, default=0)
        self._last_band = max(self._bands, default=-1)

    @classmethod
    def load(cls, path: Path) -> OsmRoads:
        path = path.resolve()
        return cls._load_extract(path, path.stat().st_mtime_ns)

    @classmethod
    @lru_cache(maxsize=2)
    def _load_extract(cls, path: Path, modified_ns: int) -> OsmRoads:
        with path.open(encoding="utf-8-sig") as source:
            document = json.load(source)
        if (not isinstance(document, dict) or not isinstance(document.get("elements"), list)
                or document.get("remark")):
            raise ValueError("Нужна полная выгрузка дорог Overpass в JSON.")
        return cls(tuple(road for element in document["elements"] if (road := _named_road(element)) is not None))

    @lru_cache(maxsize=1024)
    def place_near(self, point: Coordinates, radius_m: float, *, list_landmarks=False) -> str | None:
        if not math.isfinite(radius_m) or radius_m <= 0:
            raise ValueError("Радиус поиска улицы должен быть положительным и конечным.")
        latitude, longitude = point.latitude, point.longitude
        if not (-90 < latitude < 90 and -180 <= longitude <= 180):
            raise ValueError("Для поиска улицы нужны координаты WGS 84 вне полюсов.")

        # Convert angular offsets to a local tangent plane at the supplied point.
        phi = math.radians(latitude)
        denominator = math.sqrt(1 - WGS84_ECCENTRICITY_SQUARED * math.sin(phi) ** 2)
        scale = math.pi * WGS84_RADIUS_M / 180
        east_per_degree = scale * math.cos(phi) / denominator
        north_per_degree = scale * (1 - WGS84_ECCENTRICITY_SQUARED) / denominator ** 3
        limit_squared = radius_m ** 2

        def segment_distance_squared(segment):
            (lat_a, lon_a), (lat_b, lon_b) = segment
            x = (lon_a - longitude) * east_per_degree
            y = (lat_a - latitude) * north_per_degree
            dx = (lon_b - lon_a) * east_per_degree
            dy = (lat_b - lat_a) * north_per_degree
            length_squared = dx * dx + dy * dy
            position = max(0.0, min(1.0, -(x * dx + y * dy) / length_squared)) if length_squared else 0.0
            return (x + position * dx) ** 2 + (y + position * dy) ** 2

        lat_span, lon_span = radius_m / north_per_degree, radius_m / east_per_degree
        low_band = math.floor(max(-90.0, latitude - lat_span) * 100)
        high_band = math.floor(min(90.0, latitude + lat_span) * 100)
        candidates = set()
        for band in range(max(low_band, self._first_band), min(high_band, self._last_band) + 1):
            for index, west, east in self._bands.get(band, ()):
                if west <= longitude + lon_span and east >= longitude - lon_span:
                    candidates.add(index)

        nearby = []
        for index in sorted(candidates):
            road = self._roads[index]
            distance_squared = min(segment_distance_squared(segment) for segment in road.segments)
            if distance_squared <= limit_squared:
                nearby.append((distance_squared, road))

        nearest_by_name = {}
        for distance_squared, road in sorted(nearby, key=lambda item: item[0]):
            nearest_by_name.setdefault(road.name.casefold(), (math.sqrt(distance_squared), road.name))
        if not nearest_by_name:
            return None
        if list_landmarks:
            return ", ".join(name for _, name in list(nearest_by_name.values())[:2])
        if len(nearest_by_name) == 1:
            return next(iter(nearest_by_name.values()))[1]

        if len(nearest_by_name) == 2:
            junctions = {}
            for _, road in nearby:
                for node, vertex, adjacent in road.nodes:
                    if segment_distance_squared((vertex, vertex)) <= limit_squared:
                        connected_names, arms = junctions.setdefault(node, (set(), set()))
                        connected_names.add(road.name.casefold())
                        arms.update(adjacent)
            if any(len(names) == 2 and len(arms) >= 3 for names, arms in junctions.values()):
                first, second = sorted((name for _, name in nearest_by_name.values()), key=str.casefold)
                return f"У перекрёстка «{first}» и «{second}»"

        distances = iter(nearest_by_name.values())
        distance, name = next(distances)
        second_distance, _ = next(distances)
        # Nearby geometry can identify a landmark without assigning the collision to a roadway.
        if distance <= radius_m / 2 and second_distance - distance >= radius_m / 6:
            return f"Ориентир — {name}"
        return None
