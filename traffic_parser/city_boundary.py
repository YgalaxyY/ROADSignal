"""Load the city settlement contour used to filter Krasnodar LIVE events."""

import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

from experiments.traffic_canvas.coverage import Bounds


CITY_RELATION = 7373058
CITY_OSM_SOURCE = f"https://api.openstreetmap.org/api/0.6/relation/{CITY_RELATION}/full.json"
Point = tuple[float, float]
Ring = tuple[Point, ...]


def point_in_ring(point: Point, ring: Ring) -> bool:
    x, y = point
    inside = False
    for (ax, ay), (bx, by) in zip(ring, ring[1:]):
        if (ay > y) != (by > y) and x < ax + (bx - ax) * (y - ay) / (by - ay):
            inside = not inside
    return inside


def near_ring(point: Point, ring: Ring, squared_margin: float, longitude_scale: float) -> bool:
    x, y = point
    # Use deliberately low local scales so close calls stay uncertain.
    latitude_scale = 110_500
    for (ax, ay), (bx, by) in zip(ring, ring[1:]):
        start_x, start_y = (ax - x) * longitude_scale, (ay - y) * latitude_scale
        edge_x, edge_y = (bx - ax) * longitude_scale, (by - ay) * latitude_scale
        squared_length = edge_x * edge_x + edge_y * edge_y
        position = 0.0
        if squared_length:
            position = -(start_x * edge_x + start_y * edge_y) / squared_length
            position = min(1.0, max(0.0, position))
        dx, dy = start_x + position * edge_x, start_y + position * edge_y
        if dx * dx + dy * dy <= squared_margin:
            return True
    return False


def parse_ring(coordinates) -> Ring:
    if not isinstance(coordinates, list) or len(coordinates) < 4:
        raise ValueError("Для контура нужны замкнутые кольца GeoJSON.")
    points = []
    for coordinate in coordinates:
        if (not isinstance(coordinate, list) or len(coordinate) != 2
                or any(type(axis) not in (int, float) for axis in coordinate)):
            raise ValueError("Граница требует пары долгота, широта в WGS 84.")
        longitude, latitude = coordinate
        if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
            raise ValueError("Координата границы вне диапазона WGS 84.")
        points.append((longitude, latitude))
    origin_x, origin_y = points[0]
    area = sum((ax - origin_x) * (by - origin_y) - (bx - origin_x) * (ay - origin_y)
               for (ax, ay), (bx, by) in zip(points, points[1:]))
    if points[0] != points[-1] or area == 0:
        raise ValueError("Кольцо границы не замкнуто или вырождено.")
    return tuple(points)


@dataclass(frozen=True)
class CityBoundary:
    polygons: tuple[tuple[Ring, ...], ...]
    bounds: Bounds

    @classmethod
    def load(cls, path: Path) -> "CityBoundary":
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(document, dict) and document.get("type") == "Feature":
            document = document.get("geometry")
        if not isinstance(document, dict):
            raise ValueError("Файл границы должен содержать полигон GeoJSON.")
        coordinates = document.get("coordinates")
        if document.get("type") == "Polygon":
            coordinates = [coordinates]
        elif document.get("type") != "MultiPolygon":
            raise ValueError("Граница принимает Polygon или MultiPolygon.")
        if not isinstance(coordinates, list) or not coordinates:
            raise ValueError("Контур города пуст.")
        polygons = []
        for polygon in coordinates:
            if not isinstance(polygon, list) or not polygon:
                raise ValueError("У полигона должен быть внешний контур.")
            exterior, *holes = (parse_ring(ring) for ring in polygon)
            if any(not point_in_ring(hole[0], exterior) for hole in holes):
                raise ValueError("Внутреннее кольцо вне внешнего контура.")
            polygons.append((exterior, *holes))
        longitudes, latitudes = zip(*(point for exterior, *_ in polygons for point in exterior))
        bounds = Bounds(min(longitudes), min(latitudes), max(longitudes), max(latitudes))
        return cls(tuple(polygons), bounds)

    def classify(self, point, *, margin_m: float = 0.0) -> str:
        """Return inside, outside or uncertain for a WGS 84 point and its margin."""
        if not isinstance(point, dict):
            return "uncertain"
        longitude, latitude = point.get("longitude"), point.get("latitude")
        if (type(longitude) not in (int, float) or type(latitude) not in (int, float)
                or not (-180 <= longitude <= 180 and -90 <= latitude <= 90)
                or type(margin_m) not in (int, float) or not 0 <= margin_m < math.inf):
            return "uncertain"
        coordinates = longitude, latitude
        polar_limit = max(abs(latitude), abs(self.bounds.south), abs(self.bounds.north)) + 1
        longitude_scale = 110_500 * math.cos(math.radians(min(90, polar_limit)))
        margin = max(0.001, margin_m)
        squared_margin = margin * margin
        for polygon in self.polygons:
            if any(near_ring(coordinates, ring, squared_margin, longitude_scale) for ring in polygon):
                return "uncertain"
        for exterior, *holes in self.polygons:
            if point_in_ring(coordinates, exterior) and not any(point_in_ring(coordinates, hole) for hole in holes):
                return "inside"
        return "outside"


def stitch_rings(segments: list[list[int]]) -> list[list[int]]:
    remaining = dict(enumerate(segments))
    ends = {}
    for segment_id, nodes in remaining.items():
        if nodes[0] != nodes[-1]:
            for endpoint in (nodes[0], nodes[-1]):
                ends.setdefault(endpoint, []).append(segment_id)
    if any(len(ways) != 2 for ways in ends.values()):
        raise ValueError("Сегменты OpenStreetMap не образуют однозначные кольца.")
    rings = []
    while remaining:
        _, segment = remaining.popitem()
        ring = list(segment)
        while ring[-1] != ring[0]:
            next_id = next(way for way in ends[ring[-1]] if way in remaining)
            segment = remaining.pop(next_id)
            if ring[-1] == segment[-1]:
                segment = segment[::-1]
            ring.extend(segment[1:])
        rings.append(ring)
    return rings


def osm_geojson(raw: bytes) -> dict:
    elements = json.loads(raw)["elements"]
    relation, = (item for item in elements if item["type"] == "relation" and item["id"] == CITY_RELATION)
    tags = relation["tags"]
    if any(tags.get(key) != value for key, value in {"name": "Краснодар", "place": "city",
                                                    "type": "multipolygon"}.items()):
        raise ValueError("Выгрузка OpenStreetMap должна содержать контур самого города Краснодара.")
    ways = {item["id"]: item["nodes"] for item in elements if item["type"] == "way"}
    nodes = {item["id"]: [item["lon"], item["lat"]] for item in elements if item["type"] == "node"}
    members = relation["members"]
    if any(member["type"] != "way" or member["role"] not in ("outer", "inner") for member in members):
        raise ValueError("Неподдерживаемые участники отношения границы.")

    def rings(role):
        segments = [ways[member["ref"]] for member in members if member["role"] == role]
        return [[nodes[node] for node in ring] for ring in stitch_rings(segments)]

    polygons = [[ring] for ring in rings("outer")]
    exteriors = [parse_ring(polygon[0]) for polygon in polygons]
    for hole in rings("inner"):
        point = parse_ring(hole)[0]
        matches = [index for index, exterior in enumerate(exteriors) if point_in_ring(point, exterior)]
        if len(matches) != 1:
            raise ValueError("Внутреннее кольцо не относится к ровно одному внешнему контуру.")
        polygons[matches[0]].append(hole)
    return {
        "type": "Feature",
        "properties": {
            "name": "Краснодар", "place": "city", "source": CITY_OSM_SOURCE,
            "osm_relation": CITY_RELATION, "version": relation["version"], "timestamp": relation["timestamp"],
            "source_sha256": hashlib.sha256(raw).hexdigest(),
            "attribution": "© OpenStreetMap contributors", "license": "https://www.openstreetmap.org/copyright",
        },
        "geometry": {"type": "MultiPolygon", "coordinates": polygons},
    }


def main():
    parser = argparse.ArgumentParser(description="Собрать полигон Краснодара из полной выгрузки OpenStreetMap 7373058.")
    parser.add_argument("osm", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    boundary = osm_geojson(args.osm.read_bytes())
    args.output.write_text(json.dumps(boundary, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
