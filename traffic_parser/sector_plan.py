"""Fixed secondary views of the Krasnodar map, sharing the city action budget."""

from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from experiments.traffic_canvas.coverage import Bounds, project, unproject

from .live_profile import Camera, LiveProfile, REGIONAL_MAP_HOST, is_krasnodar_traffic_page
from .yandex import GRID_EDGE_X_CSS, GRID_EDGE_Y_CSS


SIDEBAR_WIDTH_CSS = 420
LOCAL_VIEWPORT = (1280, 900)
DISTRICT_VIEWPORT = (1760, 2100)
CITY_BOUNDS = Bounds(38.76, 44.96, 39.16, 45.19)
CENTER_BOUNDS = Bounds(38.963, 45.026, 38.996, 45.0485)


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


def sector_profiles(city: LiveProfile, mode: str) -> dict[str, LiveProfile]:
    """Return one legacy north view, one central view, or center plus both city halves."""
    parts = urlsplit(city.url)
    if (parts.hostname != REGIONAL_MAP_HOST or not is_krasnodar_traffic_page(parts)
            or parts.query or parts.fragment or city.min_interval_ms <= 0):
        raise ValueError("Нужен городской профиль дорожных событий Краснодара с допустимым интервалом.")
    if mode == "north":
        north = LiveProfile.load(Path(__file__).with_name("yandex-live.krasnodar-north.toml"))
        profiles = {"north": replace(north, overview_viewport=LOCAL_VIEWPORT)}
    elif mode in ("center", "districts"):
        if city.camera.zoom != 12 or city.overview != CITY_BOUNDS:
            raise ValueError("Для участков нужен обзор Краснодара z12 со штатными границами.")
        profiles = {"center": _view(city, CENTER_BOUNDS, 15, LOCAL_VIEWPORT)}
        if mode == "districts":
            # The 0.02° overlap keeps markers near the split visible in both views.
            area = city.overview
            west = Bounds(area.west, area.south, 38.97, area.north)
            east = Bounds(38.95, area.south, area.east, area.north)
            profiles["west"] = _view(city, west, 13, DISTRICT_VIEWPORT)
            profiles["east"] = _view(city, east, 13, DISTRICT_VIEWPORT)
    else:
        raise ValueError(f"Неизвестный режим обзора участков: {mode}")
    for profile in profiles.values():
        _check(city, profile)
    return profiles
