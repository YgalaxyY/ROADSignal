"""Offline contract of the first Telegram text and edits of the same LIVE alert."""

import unittest
from unittest.mock import Mock

from traffic_parser.city import CITY_CENTER, CITY_NAME, CITY_SLUG
from traffic_parser.live_profile import CITY_MAP_PATH

from .delivery import live_event_url, notification, photo_caption
from .map_pause import recovery_prompt
from .ui import local_place_hint, recipient_view


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.event = {
            "source": "yandex_live", "trfev": "test-alert",
            "event_url": f"https://yandex.ru{CITY_MAP_PATH}/traffic/?trfev=test-alert",
            "location": {
                "coordinates": {"latitude": CITY_CENTER[0], "longitude": CITY_CENTER[1]},
                "accuracy": "approximate", "accuracy_m": 264,
            },
            "card": {"shown_time": "12 декабря, 16:10", "description": "Left lane, middle lane."},
        }

    def test_current_city_in_alerts_links_subscription_and_pause(self):
        other = "35/krasnodar" if CITY_SLUG == "novorossiysk" else "970/novorossiysk"
        text, links = notification(self.event)
        self.assertIn(f"🚨 ДТП · {CITY_NAME}", text)
        self.assertIn(CITY_MAP_PATH, links.inline_keyboard[0][0].url)
        self.assertIn(CITY_NAME, recipient_view("active", True, True)[0])
        self.assertIn(CITY_NAME, recovery_prompt({"reason": "CAPTCHA"}, "test")[0])
        self.event["event_url"] = f"https://yandex.ru/maps/{other}/traffic/?trfev=test-alert"
        self.assertIsNone(live_event_url(self.event))
        self.assertNotIn(other, notification(self.event)[1].inline_keyboard[0][0].url)

    def test_initial_landmark_is_approximate_and_same_for_current_delivery(self):
        roads = Mock()
        roads.place_near.return_value = "Ростовское шоссе"
        self.event["place_hint"] = local_place_hint(self.event, roads)
        text, keyboard = notification(self.event)
        self.assertIn("📍 Ориентир · <b>Ростовское шоссе</b>", text)
        self.assertIn("🚗 Левый и средний ряды", text)
        self.assertIn("🔴 Отметка активна", text)
        for value in ("16:10", "радиус", "264", "45.03", "39.03"):
            self.assertNotIn(value, text)
        self.assertEqual(len(keyboard.inline_keyboard), 1)
        self.assertIn("trfev=test-alert", keyboard.inline_keyboard[0][0].url)
        self.assertEqual(notification(dict(self.event, current_delivery=True)), (text, keyboard))

    def test_photo_after_refinement_and_removal_preserves_observed_period(self):
        self.event["location"]["address"] = "У перекрёстка «А» и «Б» (© OpenStreetMap contributors)"
        text, keyboard = notification(self.event)
        self.assertEqual(photo_caption(self.event), (text, keyboard))
        self.assertIn("Ориентир · <b>«А» и «Б»</b>", text)
        self.assertNotIn("перекрёст", text)
        self.event.update(
            event_status="REMOVED", status="ACTIVE", first_seen_at="2026-12-12T13:12:00Z",
            last_seen_at="2026-12-12T13:36:44Z", removed_at="2026-12-12T13:42:00Z",
        )
        removed, map_button = photo_caption(self.event)
        self.assertEqual(notification(self.event), (removed, map_button))
        self.assertIn("✅ ДТП снято с карты", removed)
        self.assertIn("Снятие замечено · 12.12.2026, 16:42 МСК", removed)
        self.assertIn("Наблюдали 24 мин", removed)
        self.assertNotIn("активна", removed)
        self.assertNotIn("16:10", removed)
        self.assertNotIn("trfev", map_button.inline_keyboard[0][0].url)

    def test_explicit_address_and_unstructured_description_are_escaped(self):
        self.event["card"] = {"address": "ул. <А> & Б", "description": "<b>Дым</b>\n\n & лёд"}
        text, _ = notification(self.event)
        self.assertIn("📍 <b>ул. &lt;А&gt; &amp; Б</b>", text)
        self.assertIn("📝 &lt;b&gt;Дым&lt;/b&gt; &amp; лёд", text)
        self.assertNotIn("Ориентир", text)

    def test_missing_address_uses_only_available_button_and_boundary_warning(self):
        self.event.update(card={"address": "45.030000, 39.030000"}, estimated_near_boundary=True)
        text, _ = notification(self.event)
        self.assertIn("📍 Место указано на карте", text)
        self.assertIn(f"у границы {CITY_NAME}а указано приблизительно", text)
        self.assertNotIn("45.03", text)
        self.assertNotIn("🚗", text)
        text, keyboard = notification({"source": "yandex_live", "status": "REMOVED"})
        self.assertIsNone(keyboard)
        self.assertNotIn("📍", text)
        self.assertNotIn("Наблюдали", text)

    def test_even_long_unicode_text_fits_photo_caption(self):
        self.event.update(
            status="REMOVED", first_seen_at="2026-12-12T13:12:00Z",
            last_seen_at="2026-12-12T13:12:30Z", removed_at="2026-12-12T13:42:00Z",
            estimated_near_boundary=True, card={"address": "🚗" * 800, "description": "🚗" * 2000},
        )
        caption, keyboard = photo_caption(self.event)
        self.assertEqual(notification(self.event), (caption, keyboard))
        self.assertIn("Наблюдали менее минуты", caption)
