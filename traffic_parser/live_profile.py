"""Local configuration and explicit access gate for the Yandex web pilot."""

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from experiments.traffic_canvas.core import DetectorConfig
from experiments.traffic_canvas.coverage import Bounds, MAX_LATITUDE

from .geo import Calibration


ROUTES = {"/maps/35/krasnodar/probki", "/maps/35/krasnodar/traffic"}
HOST = "yandex.ru"
PUBLIC_MAP_HOSTS = {HOST, "yandex.com"}
REGIONAL_MAP_HOST = "yandex.com.tr"
REGIONAL_TRAFFIC_ROUTE = "/maps/35/krasnodar/trafik"
# Local pacing for a one-page browser check. It is not a service limit.
VIEW_MIN_INTERVAL_MS = 15_000


def is_krasnodar_traffic_page(parts: SplitResult) -> bool:
    path = parts.path.rstrip("/")
    return parts.scheme == "https" and (
        (parts.netloc in PUBLIC_MAP_HOSTS and path in ROUTES)
        or (parts.netloc == REGIONAL_MAP_HOST and path in (REGIONAL_TRAFFIC_ROUTE, "/maps/35/krasnodar/probki"))
    )


@dataclass(frozen=True)
class Camera:
    latitude: float
    longitude: float
    zoom: float

    def __post_init__(self):
        if not (-MAX_LATITUDE <= self.latitude <= MAX_LATITUDE and -180 <= self.longitude <= 180
                and 0 <= self.zoom <= 24):
            raise ValueError("Некорректный центр или масштаб карты.")


@dataclass(frozen=True)
class LivePermit:
    url: str
    basis: str | None

    @property
    def view_only(self):
        return self.basis is None


@dataclass(frozen=True)
class VerifiedWindow:
    bounds: Bounds
    viewport: tuple
    capture_box_css: tuple
    dpr: float

    @classmethod
    def load(cls, bounds, viewport, capture_box_css, dpr):
        if (len(viewport) != 2 or len(capture_box_css) != 4
                or any(type(value) not in (int, float) or not math.isfinite(value)
                       for value in (*viewport, *capture_box_css, dpr))
                or min(*viewport, *capture_box_css[2:], dpr) <= 0):
            raise ValueError("Проверенному окну нужны размеры viewport, CSS-область и DPR.")
        return cls(Bounds(*bounds), tuple(viewport), tuple(capture_box_css), dpr)

    def matches(self, camera):
        viewport = camera.get("viewport") or {}
        box = camera.get("capture_box_css") or {}
        return (camera.get("flat") is True and camera.get("device_pixel_ratio") == self.dpr
                and (viewport.get("width"), viewport.get("height")) == self.viewport
                and tuple(box.get(key) for key in ("x", "y", "width", "height")) == self.capture_box_css)


@dataclass(frozen=True)
class LiveProfile:
    url: str
    camera: Camera
    template: Path | None
    map_selector: str
    ready_selector: str
    layer_enabled_selector: str
    close_selector: str
    flat_selector: str
    blocked_selector: str | None = None
    refresh: str = "in_place"
    grid: Bounds | None = None
    overlap: float = 0.25
    detail_zoom: float | None = None
    calibrations: tuple[Calibration, ...] = ()
    min_interval_ms: int = 0
    detector_config: DetectorConfig = DetectorConfig()
    layer_disabled_selector: str | None = None
    verified_window: VerifiedWindow | None = None
    lookup_marker_location: bool = False
    attach_map_preview: bool = False
    center_marker_location: bool = False
    osm_roads: Path | None = None
    overview: Bounds | None = None
    overview_detector_threshold: float | None = None
    overview_frame_interval_ms: int | None = None
    overview_viewport: tuple[int, int] | None = None
    removal_observations: int = 3

    @property
    def overview_detector_config(self) -> DetectorConfig:
        if self.overview_detector_threshold is None:
            return self.detector_config
        return DetectorConfig(self.overview_detector_threshold, self.detector_config.scales)

    @property
    def frame_interval_ms(self) -> int:
        return self.overview_frame_interval_ms or self.min_interval_ms

    @classmethod
    def load(cls, path, *, view_interval_ms=None):
        with path.open("rb") as file:
            raw = tomllib.load(file)
        url = raw["url"]
        parts = urlsplit(url)
        if not is_krasnodar_traffic_page(parts) or parts.query or parts.fragment:
            raise ValueError("Укажите поддерживаемый базовый HTTPS URL дорожного слоя Краснодара без параметров.")
        selectors = raw["selectors"]
        if not isinstance(selectors, dict):
            raise ValueError("Селекторы должны быть таблицей TOML.")
        required = ("map", "ready", "layer_enabled", "close", "flat")
        missing = [field for field in required if not isinstance(selectors.get(field), str) or not selectors[field].strip()]
        if missing:
            raise ValueError("Нужны проверенные селекторы профиля: " + ", ".join(missing))
        for name in ("blocked", "layer_disabled"):
            if name in selectors and not isinstance(selectors[name], str):
                raise ValueError(f"Селектор {name} должен быть строкой.")
        camera = Camera(**raw["camera"])
        refresh = raw.get("refresh", "in_place")
        if refresh not in ("in_place", "reload"):
            raise ValueError("refresh должен быть in_place или reload.")
        grid = raw.get("grid")
        window = raw.get("verified_window")
        overview = raw.get("overview")
        overview_threshold = None
        overview_interval = None
        overview_viewport = None
        if overview is not None:
            if (not isinstance(overview, dict) or "bounds" not in overview
                    or overview.keys() - {"bounds", "detector_threshold", "frame_interval_ms", "viewport"}):
                raise ValueError("Таблица overview принимает bounds, detector_threshold, frame_interval_ms и viewport.")
            if grid is not None or window is not None or refresh != "in_place":
                raise ValueError("Общий обзор требует refresh = 'in_place' без сетки и verified_window.")
            overview_threshold = overview.get("detector_threshold")
            overview_interval = overview.get("frame_interval_ms")
            viewport = overview.get("viewport")
            if viewport is not None:
                if (not isinstance(viewport, list) or len(viewport) != 2
                        or any(type(size) is not int or size <= 0 for size in viewport)):
                    raise ValueError("viewport задаётся шириной и высотой в целых CSS-пикселях.")
                overview_viewport = tuple(viewport)
            if overview_interval is not None and (type(overview_interval) is not int or overview_interval <= 0):
                raise ValueError("frame_interval_ms задаётся целым положительным числом.")
            if overview_threshold is not None and (type(overview_threshold) not in (int, float)
                                                   or not 0 < overview_threshold <= 1):
                raise ValueError("Порог детектора общего обзора должен быть в диапазоне (0, 1].")
            overview = Bounds(*overview["bounds"])
        lookup_marker_location = raw.get("lookup_marker_location", False)
        if type(lookup_marker_location) is not bool:
            raise ValueError("lookup_marker_location должен быть true или false.")
        attach_map_preview = raw.get("attach_map_preview", False)
        if type(attach_map_preview) is not bool:
            raise ValueError("attach_map_preview должен быть true или false.")
        center_marker_location = raw.get("center_marker_location", False)
        if type(center_marker_location) is not bool:
            raise ValueError("center_marker_location должен быть true или false.")
        osm_roads = raw.get("osm_roads")
        if osm_roads is not None and (not isinstance(osm_roads, str) or not osm_roads.strip()):
            raise ValueError("osm_roads должен содержать путь к локальной выгрузке дорог.")
        removal_observations = raw.get("removal_observations", cls.removal_observations)
        if type(removal_observations) is not int or removal_observations < 3:
            raise ValueError("removal_observations должно быть целым числом не меньше трёх.")
        if window is not None and grid:
            raise ValueError("Проверенное окно задаётся для одного фиксированного вида.")
        overlap = grid.get("overlap", 0.25) if grid else 0.25
        if not 0 <= overlap < 1:
            raise ValueError("Перекрытие сетки должно быть от 0 до 1.")
        detail = raw.get("detail_zoom")
        if detail is not None and not (math.isfinite(detail) and camera.zoom < detail <= 24):
            raise ValueError("Детальный масштаб должен быть больше обзорного.")
        if attach_map_preview and detail is None:
            raise ValueError("Для снимка крупного плана задайте detail_zoom.")
        if overview is not None and attach_map_preview and detail < 16:
            raise ValueError("Снимок после общего обзора требует detail_zoom не ниже 16.")
        template = raw.get("template")
        if not isinstance(template, str) or not template.strip():
            if view_interval_ms is None:
                raise ValueError("Укажите реальный шаблон профиля.")
            template = None
        interval = raw.get("min_interval_ms")
        if type(interval) is not int or interval < 0 or (interval == 0 and view_interval_ms is None):
            raise ValueError("Укажите положительный min_interval_ms из условий разрешённого режима.")
        if view_interval_ms is not None:
            if type(view_interval_ms) is not int or view_interval_ms < VIEW_MIN_INTERVAL_MS:
                raise ValueError(f"Локальная пауза диагностики должна быть не менее {VIEW_MIN_INTERVAL_MS} мс.")
            interval = max(interval, view_interval_ms)
        detector = raw.get("detector", {})
        if not isinstance(detector, dict) or detector.keys() - {"threshold", "scales"}:
            raise ValueError("Таблица detector принимает поля threshold и scales.")
        threshold = detector.get("threshold", cls.detector_config.threshold)
        scales = detector.get("scales", cls.detector_config.scales)
        if (type(threshold) not in (int, float) or not isinstance(scales, (list, tuple))
                or any(type(scale) not in (int, float) for scale in scales)):
            raise ValueError("Для detector требуются числовой threshold и массив числовых scales.")
        return cls(url, camera, (path.parent / template).resolve() if template is not None else None,
                   *(selectors[key] for key in required), selectors.get("blocked") or None,
                   refresh, Bounds(*grid["bounds"]) if grid else None, overlap, detail,
                   tuple(Calibration.fit(**item) for item in raw.get("calibrations", ())), interval,
                   DetectorConfig(threshold, tuple(scales)),
                   layer_disabled_selector=selectors.get("layer_disabled") or None,
                   verified_window=VerifiedWindow.load(**window) if window is not None else None,
                   lookup_marker_location=lookup_marker_location, attach_map_preview=attach_map_preview,
                   center_marker_location=center_marker_location,
                   osm_roads=(path.parent / osm_roads).resolve() if osm_roads is not None else None,
                   overview=overview, overview_detector_threshold=overview_threshold,
                   overview_frame_interval_ms=overview_interval, overview_viewport=overview_viewport,
                   removal_observations=removal_observations)

    def authorize(self, basis):
        if not basis or not basis.strip() or self.min_interval_ms <= 0:
            raise ValueError("LIVE отключён. Для запуска нужно подтверждение допустимого режима доступа.")
        return LivePermit(self.url, basis.strip())

    def view_permit(self):
        if self.grid is not None or self.refresh != "in_place" or self.min_interval_ms < VIEW_MIN_INTERVAL_MS:
            raise ValueError("Проверка страницы требует одного вида и явно заданной локальной паузы.")
        return LivePermit(self.url, None)
