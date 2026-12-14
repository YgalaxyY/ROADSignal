"""Fixed secondary views of the Krasnodar map."""

from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from experiments.traffic_canvas.coverage import Bounds, project, unproject

from .city import CITY_SLUG
from .live_profile import Camera, LiveProfile, REGIONAL_MAP_HOST, is_city_traffic_page
from .yandex import GRID_EDGE_X_CSS, GRID_EDGE_Y_CSS, SECTOR_ZOOMS, YandexMapAdapter


SIDEBAR_WIDTH_CSS = 420
LOCAL_VIEWPORT = (1280, 900)
DISTRICT_VIEWPORT = (1760, 2100)
CITY_BOUNDS = Bounds(38.76, 44.96, 39.16, 45.19)
CENTER_BOUNDS = Bounds(38.963, 45.026, 38.996, 45.0485)
# Keep the southern strip and extend the same camera north along the east
# side of the centre. This corridor previously had only z12 and z13 coverage.
SOUTH_BOUNDS = Bounds(38.973, 45.009, 39.042, 45.073)
SOUTH_VIEWPORT = (1320, 1220)
SECTOR_MODES = ("center", "districts", "six")


def _view(city: LiveProfile, bounds: Bounds, zoom: int, viewport: tuple[int, int]) -> LiveProfile:
    left, top = project(bounds.west, bounds.north)
    right, bottom = project(bounds.east, bounds.south)
    center = unproject((left + right) / 2, (top + bottom) / 2)
    return replace(city, camera=Camera(**center, zoom=zoom), overview=bounds,
                   overview_viewport=viewport, overview_frame_interval_ms=4000)


def _check(city: LiveProfile, profile: LiveProfile) -> None:
    area, bounds = city.overview, profile.overview
    if (profile.url != city.url or profile.min_interval_ms != city.min_interval_ms
            or profile.map_selector != city.map_selector or area is None or bounds is None
            or not (area.west <= bounds.west < bounds.east <= area.east
                    and area.south <= bounds.south < bounds.north <= area.north)):
        raise ValueError("Участок должен находиться в границах города и использовать тот же источник и интервал.")
    width, height = profile.overview_viewport
    camera = profile.camera
    scale = 2 ** (camera.zoom - 15)
    x, y = project(camera.longitude, camera.latitude)
    left, top = project(bounds.west, bounds.north)
    right, bottom = project(bounds.east, bounds.south)
    if (max(x - left, right - x) * scale > (width - SIDEBAR_WIDTH_CSS) / 2 - GRID_EDGE_X_CSS
            or max(y - top, bottom - y) * scale > height / 2 - GRID_EDGE_Y_CSS):
        raise ValueError("Участок выходит за безопасные поля окна карты.")


def _north() -> LiveProfile:
    north = LiveProfile.load(Path(__file__).with_name("yandex-live.krasnodar-north.toml"))
    return replace(north, overview_viewport=LOCAL_VIEWPORT)


def sector_profiles(city: LiveProfile, mode: str) -> dict[str, LiveProfile]:
    """Return secondary views only. The six-view mode includes the main city camera."""
    if CITY_SLUG != "krasnodar":
        raise ValueError("Дополнительные участки настроены только для Краснодара.")
    parts = urlsplit(city.url)
    if (parts.hostname != REGIONAL_MAP_HOST or not is_city_traffic_page(parts)
            or parts.query or parts.fragment or city.min_interval_ms <= 0):
        raise ValueError("Нужен городской профиль дорожных событий Краснодара с допустимым интервалом.")
    if mode == "north":
        profiles = {"north": _north()}
    elif mode in SECTOR_MODES:
        if city.camera.zoom != 12 or city.overview != CITY_BOUNDS:
            raise ValueError("Для участков нужен обзор Краснодара z12 со штатными границами.")
        profiles = {"center": _view(city, CENTER_BOUNDS, 15, LOCAL_VIEWPORT)}
        if mode in ("districts", "six"):
            # The 0.02° overlap keeps markers near the split visible in both views.
            area = city.overview
            west = Bounds(area.west, area.south, 38.97, area.north)
            east = Bounds(38.95, area.south, area.east, area.north)
            profiles["west"] = _view(city, west, 13, DISTRICT_VIEWPORT)
            profiles["east"] = _view(city, east, 13, DISTRICT_VIEWPORT)
        if mode == "six":
            profiles["north"] = _north()
            profiles["south"] = _view(city, SOUTH_BOUNDS, 14, SOUTH_VIEWPORT)
    else:
        raise ValueError(f"Неизвестный режим обзора участков: {mode}")
    for name, profile in profiles.items():
        slot = "sector" if name == "north" else name
        if SECTOR_ZOOMS.get(name) != profile.camera.zoom or slot not in YandexMapAdapter.background_slots:
            raise ValueError(f"Масштаб или окно участка «{name}» не поддерживается адаптером карты.")
        _check(city, profile)
    return profiles
