"""Check map URLs, photo targets and location lookups in isolated city workers."""

import os
import subprocess
import sys
import unittest
from pathlib import Path


class CityProfileTests(unittest.TestCase):
    def test_only_selected_city_is_allowed(self):
        for city, route, other in (
            ("krasnodar", "35/krasnodar", "970/novorossiysk"),
            ("novorossiysk", "970/novorossiysk", "35/krasnodar"),
        ):
            with self.subTest(city=city):
                subprocess.run(
                    [sys.executable, "-m", "traffic_parser.test_city_profile", route, other],
                    cwd=Path(__file__).resolve().parents[1], env={**os.environ, "ROADSIGNAL_CITY": city},
                    check=True, timeout=30,
                )


if __name__ == "__main__":
    from .city import CITY_CENTER
    from .detail_preview import _target
    from .live_profile import LiveProfile
    from .yandex import YandexMapAdapter

    route, other = sys.argv[1:]
    checks = unittest.TestCase()
    profiles = {
        "35/krasnodar": Path(__file__).with_name("yandex-live.krasnodar-z12.toml"),
        "970/novorossiysk": Path(__file__).with_name("yandex-live.novorossiysk.toml"),
    }
    profile = LiveProfile.load(profiles[route])
    with checks.assertRaises(ValueError):
        LiveProfile.load(profiles[other])
    adapter = YandexMapAdapter(profile)
    adapter.validate_permit(profile.authorize())
    adapter.marker_lookup_host = "yandex.ru"
    lat, lon = CITY_CENTER
    point = {"latitude": lat, "longitude": lon}
    checks.assertTrue(profile.overview.contains(point))
    for path, accepted in ((route, True), (other, False)):
        url = f"https://yandex.com.tr/maps/{path}/trafik/?trfev=matched"
        checks.assertEqual(adapter.allowed_page(url), accepted)
        checks.assertEqual(adapter.allowed_page(f"https://yandex.com/maps/{path}/traffic/"), accepted)
        checks.assertEqual(adapter.allowed_page(f"https://yandex.ru/maps/{path}/probki/"), accepted)
        lookup = f"https://yandex.ru/maps/{path}/?mode=whatshere&whatshere[point]={lon},{lat}"
        checks.assertEqual(adapter.marker_place_point(lookup) is not None, accepted)
        event = {"trfev": "matched", "event_url": url, "card": {"coordinates": point}}
        checks.assertEqual(_target(event) is not None, accepted)
