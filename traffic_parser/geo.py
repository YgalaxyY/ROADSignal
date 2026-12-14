"""Camera-scoped affine georeferencing validated against held-out controls."""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

import cv2 as cv
import numpy as np

from experiments.traffic_canvas.probe import Coordinates, Location

from .road_event_tiles import fractional_row


OVERVIEW_CITY_MARGIN_M = 800
PAIRED_DETAIL_MARGIN_M = 10


@dataclass(frozen=True, kw_only=True)
class PairedLocation(Location):
    """Keep both selected-card observations through persistence and photo enrichment."""
    detail_pair: dict


def restore_location(stored):
    cls = PairedLocation if "detail_pair" in stored else Location
    return cls(**{**stored, "coordinates": Coordinates(**stored["coordinates"])})


def detail_pair_points(identifier, pair):
    """Revalidate two distinct, same-ID close-up layers before narrowing the city check."""
    if not identifier or not isinstance(pair, dict):
        return None
    points, versions = [], []
    try:
        for zoom in (16, 17):
            proof = pair[f"z{zoom}"]
            point = proof["point"]
            latitude, longitude = point["latitude"], point["longitude"]
            offset = proof["anchor_offset_m"]
            if (proof["trfev"] != identifier or proof["zoom"] != zoom
                    or type(offset) not in (int, float) or not 0 <= offset <= 5
                    or type(latitude) not in (int, float) or not -86 <= latitude <= 86
                    or type(longitude) not in (int, float) or not -180 <= longitude <= 180):
                return None
            # Each typed point belongs to the integer grid of its own tile.
            side = 1 << zoom
            x = (longitude + 180) * side / 360 * 256
            y = fractional_row(latitude, side) * 256
            if abs(x - round(x)) > .01 or abs(y - round(y)) > .01:
                return None
            versions.append(datetime.strptime(proof["version"], "%Y.%m.%d.%H.%M.%S"))
            points.append(point)
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    if (timedelta() <= versions[1] - versions[0] <= timedelta(minutes=2)
            and distance_m(*[(p["latitude"], p["longitude"]) for p in points]) <= 5):
        return tuple(points)
    return None


def vector_margin_m(zoom, latitude):
    """Error allowance for a typed 256-unit tile point in the Krasnodar views."""
    if type(zoom) is not int or not 11 <= zoom <= 15:
        return OVERVIEW_CITY_MARGIN_M
    # 57 local ID pairs against the selected close-up card anchor differed
    # by <1.7 source pixels. Use 2.5 pixels and keep the city's 30 m floor.
    # This is a conservative estimate, not the physical accuracy of a crash report.
    meters_per_pixel = math.tau * 6_378_137 * math.cos(math.radians(latitude)) / (256 * (1 << zoom))
    return max(30, math.ceil(2.5 * meters_per_pixel))


def _verified_vector_margin(event, latitude, longitude):
    view = event.get("map_observation") or {}
    if not isinstance(view, dict) or view.get("vector") is not True:
        return OVERVIEW_CITY_MARGIN_M
    proof = view.get("vector_point")
    zoom = view.get("zoom")
    if (not isinstance(proof, dict) or not event.get("trfev") or proof.get("trfev") != event["trfev"]
            or event.get("origin") != "live" or event.get("confirmed") is not True
            or event.get("data_freshness") != "confirmed" or type(zoom) is not int or not 11 <= zoom <= 15):
        return OVERVIEW_CITY_MARGIN_M
    side = 1 << zoom
    for field, limit in (("x", 256), ("y", 256), ("tile_x", side), ("tile_y", side)):
        if type(proof.get(field)) is not int or not 0 <= proof[field] < limit:
            return OVERVIEW_CITY_MARGIN_M
    # history may keep an earlier vector timestamp after another window
    # replaces overview_point. Bind the allowance to this actual point.
    x = ((longitude + 180) * side / 360 - proof["tile_x"]) * 256
    y = (fractional_row(latitude, side) - proof["tile_y"]) * 256
    if abs(x - proof["x"]) > .001 or abs(y - proof["y"]) > .001:
        return OVERVIEW_CITY_MARGIN_M
    return vector_margin_m(zoom, latitude)


def verified_overview_location(event):
    point = event.get("overview_point")
    if (event.get("source") != "yandex_live" or event.get("observation_valid") is not True
            or not isinstance(point, dict)):
        return None
    latitude, longitude = point.get("latitude"), point.get("longitude")
    if (type(latitude) not in (int, float) or type(longitude) not in (int, float)
            or not (-90 <= latitude <= 90 and -180 <= longitude <= 180)):
        return None
    return {"coordinates": point, "accuracy_m": _verified_vector_margin(event, latitude, longitude)}


def distance_m(first, second):
    lat_1, lon_1, lat_2, lon_2 = map(math.radians, (*first, *second))
    a = math.sin((lat_2 - lat_1) / 2)**2 + math.cos(lat_1) * math.cos(lat_2) * math.sin((lon_2 - lon_1) / 2)**2
    return 12_742_000 * math.asin(math.sqrt(min(1, a)))


@dataclass(frozen=True)
class Calibration:
    center: tuple
    zoom: float
    size: tuple
    viewport: tuple
    dpr: float
    box_origin: tuple
    coefficients: np.ndarray
    hull: np.ndarray
    held_out_error_m: float

    @classmethod
    def fit(cls, center, zoom, size, viewport, dpr, box_origin, controls, checks, max_error_m):
        if len(center) != 2 or len(size) != 2 or len(viewport) != 2 or len(box_origin) != 2:
            raise ValueError("Калибровке нужны центр, размеры области и viewport, смещение области.")
        if (not all(map(math.isfinite, (*center, *size, *viewport, zoom, dpr, *box_origin, max_error_m)))
                or min(*size, *viewport, dpr, max_error_m) <= 0 or not 0 <= zoom <= 24
                or not -85.051128 <= center[0] <= 85.051128 or not -180 <= center[1] <= 180):
            raise ValueError("Некорректные параметры калибровки.")

        def points(rows):
            for row in rows:
                x, y, lat, lon = row
                if not (0 <= x < size[0] and 0 <= y < size[1] and -90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError("Контрольная точка вне области калибровки.")
            return np.asarray(rows, dtype=float)

        if len(controls) < 3 or not checks:
            raise ValueError("Нужны три опорные точки и хотя бы одна отдельная контрольная точка.")
        fitted, validation = points(controls), points(checks)
        if any(np.any(np.linalg.norm(fitted[:, :2] - row[:2], axis=1) < 1) for row in validation):
            raise ValueError("Контрольная точка совпадает с опорной.")
        inputs = np.column_stack((fitted[:, :2] / size, np.ones(len(fitted))))
        coefficients, _, rank, singular = np.linalg.lstsq(inputs, fitted[:, 2:], rcond=None)
        if rank < 3 or singular[0] / singular[-1] > 100:
            raise ValueError("Опорные точки должны покрывать область и не лежать на одной прямой.")
        hull = cv.convexHull(fitted[:, :2].astype(np.float32))
        if any(cv.pointPolygonTest(hull, tuple(map(float, row[:2])), False) < 0 for row in validation):
            raise ValueError("Контрольная точка должна лежать внутри опорной области.")
        error = max(distance_m((np.r_[row[:2] / size, 1] @ coefficients), row[2:]) for row in validation)
        if error > max_error_m:
            raise ValueError(f"Ошибка на контрольных точках {error:.2f} м выше заданной.")
        return cls(tuple(center), zoom, tuple(size), tuple(viewport), dpr, tuple(box_origin), coefficients, hull, error)

    def locate(self, camera, x, y):
        if not camera or not camera.get("flat") or camera.get("rotation") != 0:
            return None
        center, region, viewport, box = (camera.get(key) for key in ("center", "region", "viewport", "capture_box_css"))
        if (not all((center, region, viewport, box)) or (center["latitude"], center["longitude"]) != self.center
                or camera["zoom"] != self.zoom or (region["width"], region["height"]) != self.size
                or (viewport["width"], viewport["height"]) != self.viewport
                or camera["device_pixel_ratio"] != self.dpr
                or not all(abs(actual - expected) <= 0.5 for actual, expected in zip((box["x"], box["y"]), self.box_origin))
                or cv.pointPolygonTest(self.hull, (float(x), float(y)), False) < 0):
            return None
        lat, lon = np.r_[np.asarray((x, y)) / self.size, 1] @ self.coefficients
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        return Location(None, Coordinates(float(lat), float(lon)), "calibrated_affine", "approximate", None)
