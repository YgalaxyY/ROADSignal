"""Russian display text for recognized labels from a traffic card."""

import re

from experiments.traffic_canvas.probe import ACCIDENT_TITLES


MONTHS_RU = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
MONTHS_EN = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
MONTHS_TR = (
    "ocak", "şubat", "mart", "nisan", "mayıs", "haziran",
    "temmuz", "ağustos", "eylül", "ekim", "kasım", "aralık",
)
MONTH_LABELS = dict(zip(MONTHS_EN, MONTHS_RU)) | dict(zip(MONTHS_TR, MONTHS_RU))
MONTH_LABELS.update(zip((month[:3] for month in MONTHS_EN), MONTHS_RU))
DAY_LABELS = {"today": "сегодня", "yesterday": "вчера", "bugün": "сегодня", "dün": "вчера"}
LANE_LABELS = {
    "left lane": "левый ряд", "middle lane": "средний ряд", "right lane": "правый ряд",
    "sol şerit": "левый ряд", "orta şerit": "средний ряд", "sağ şerit": "правый ряд",
}
RUSSIAN_LANES = frozenset(LANE_LABELS.values())
CLOCK = re.compile(r"([0-9]{1,2}):([0-5][0-9])(?:\s+([AP]M|Ö[ÖS]))?", re.IGNORECASE)


def russian_time_label(value):
    if not isinstance(value, str):
        return value
    date, separator, clock = value.strip().rpartition(", ")
    match = CLOCK.fullmatch(clock)
    if match is None:
        return value
    hours, minutes, period = match.groups()
    if period is not None:
        hour = int(hours)
        if not 1 <= hour <= 12:
            return value
        hour = hour % 12 + (12 if period.upper() in {"PM", "ÖS"} else 0)
        clock = f"{hour:02d}:{minutes}"
    if not separator:
        return clock
    if label := DAY_LABELS.get(date.casefold()):
        return f"{label}, {clock}"
    parts = date.split()
    if len(parts) == 2:
        day, month = parts if parts[0].isdecimal() else reversed(parts)
        if day.isdecimal() and (label := MONTH_LABELS.get(month.casefold().rstrip("."))):
            return f"{day} {label}, {clock}"
    return f"{date}, {clock}"


def russian_lane_label(value):
    if not isinstance(value, str):
        return value
    text = value.strip()
    labels = [LANE_LABELS.get(item.strip().casefold()) for item in text.removesuffix(".").split(",")]
    if any(label is None for label in labels):
        return value
    return ", ".join(labels).capitalize() + ("." if text.endswith(".") else "")


def card_lane_note(value):
    if not isinstance(value, str):
        return None
    labels = [item.strip().casefold() for item in value.strip().removesuffix(".").split(",")]
    if any(label not in RUSSIAN_LANES for label in labels):
        return None
    lanes = [label.removesuffix(" ряд") for label in dict.fromkeys(labels)]
    if len(lanes) == 1:
        return f"Ряд по карточке — {lanes[0]}"
    return f"Ряды по карточке — {', '.join(lanes[:-1])} и {lanes[-1]}"


def russian_card_text(card):
    title = card.get("title")
    if isinstance(title, str) and title.casefold() in ACCIDENT_TITLES:
        title = "ДТП"
    return {**card, "title": title, "description": russian_lane_label(card.get("description")),
            "shown_time": russian_time_label(card.get("shown_time"))}
