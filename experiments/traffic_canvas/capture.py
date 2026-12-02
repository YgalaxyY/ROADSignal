"""Validate offline annotated captures before adapting them to Replay."""

import hashlib
import math
from dataclasses import asdict, replace
from datetime import datetime

from .probe import Coordinates, Location, decode_image, parse_card_fields


FORMAT = "capture-v1"


def local_asset(root, name):
    if not isinstance(name, str) or not name:
        raise ValueError("Ожидается имя локального файла записи.")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ValueError("Файл записи находится вне каталога манифеста.")
    return path


def capture_origin(manifest):
    origin = manifest.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") not in ("real", "synthetic"):
        raise ValueError("capture-v1 требует origin.kind: real или synthetic.")
    for key in ("provider", "method"):
        if not isinstance(origin.get(key), str) or not origin[key].strip():
            raise ValueError(f"capture-v1 требует origin.{key}.")
    return origin["kind"]


def coordinates(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"latitude", "longitude"}:
        raise ValueError("Координаты должны содержать latitude и longitude.")
    lat, lon = value["latitude"], value["longitude"]
    if (type(lat) not in (int, float) or type(lon) not in (int, float)
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)):
        raise ValueError("Координаты за допустимым диапазоном.")
    return Coordinates(lat, lon)


def control_location(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Контрольная точка должна быть объектом или null.")
    point = coordinates(value.get("coordinates"))
    method = value.get("method")
    accuracy = value.get("accuracy")
    accuracy_m = value.get("accuracy_m")
    address = value.get("address")
    if point is None or method not in ("map_context_menu", "manual_control"):
        raise ValueError("Для контрольной точки нужны координаты и подтверждённый метод наблюдения.")
    if accuracy not in ("unknown", "approximate", "verified"):
        raise ValueError("Неизвестная категория точности контрольной точки.")
    if accuracy_m is not None and (type(accuracy_m) not in (float, int)
                                   or not math.isfinite(accuracy_m) or accuracy_m < 0):
        raise ValueError("Погрешность контрольной точки должна быть в метрах или null.")
    if address is not None and not isinstance(address, str):
        raise ValueError("Адрес контрольной точки должен быть строкой или null.")
    return Location(address, point, method, accuracy, accuracy_m)


def normalized_reply(row):
    status = row.get("status")
    identifier = row.get("trfev")
    if status not in ("ok", "card_error", "not_accident"):
        raise ValueError("Неизвестный статус записанной карточки.")
    if identifier is not None and not isinstance(identifier, str):
        raise ValueError("trfev должен быть строкой или null.")
    fields = row.get("card")
    if status != "ok" or fields is None:
        return {"status": "card_error" if status == "ok" else status, "trfev": None, "card": None}
    if not isinstance(fields, dict):
        raise ValueError("Записанная карточка должна быть объектом или null.")
    card = parse_card_fields(fields)
    if card is None:
        return {"status": "not_accident", "trfev": None, "card": None}
    if "coordinates" in fields:
        card = replace(card, coordinates=coordinates(fields["coordinates"]))
    return {"status": "ok", "trfev": identifier, "card": asdict(card)}


def validate_view(row, width, height):
    observed_at = row.get("observed_at")
    if observed_at is not None:
        try:
            stamp = datetime.fromisoformat(observed_at)
        except (ValueError, TypeError) as error:
            raise ValueError("observed_at должен быть временем ISO 8601 или null.") from error
        if stamp.tzinfo is None:
            raise ValueError("observed_at должен содержать часовой пояс.")
    view = row.get("view")
    if view is None:
        return
    if not isinstance(view, dict):
        raise ValueError("view должен быть объектом или null.")
    coordinates(view.get("center"))
    if view.get("theme") not in (None, "light", "dark"):
        raise ValueError("Тема должна быть light, dark или null.")
    zoom = view.get("zoom")
    if zoom is not None and (type(zoom) not in (int, float) or not math.isfinite(zoom) or zoom < 0):
        raise ValueError("Масштаб должен быть неотрицательным числом или null.")
    viewport = view.get("viewport")
    if viewport is None:
        return
    if not isinstance(viewport, dict):
        raise ValueError("viewport должен быть объектом или null.")
    full_width, full_height = viewport.get("width"), viewport.get("height")
    crop = view.get("crop")
    if crop is None:
        crop = {"x": 0, "y": 0}
    if not isinstance(crop, dict):
        raise ValueError("crop должен быть объектом или null.")
    x, y = crop.get("x"), crop.get("y")
    if (any(type(value) is not int for value in (full_width, full_height, x, y))
            or x < 0 or y < 0 or x + width > full_width or y + height > full_height):
        raise ValueError("Кроп изображения выходит за пределы записанного viewport.")
    if view.get("crop") is None and (width, height) != (full_width, full_height):
        raise ValueError("Размер непомеченного как кроп кадра не совпадает с viewport.")


def read_capture(root, row):
    raw = local_asset(root, row["frame"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != row.get("sha256"):
        raise ValueError(f"{row['name']}: изображение не совпадает с SHA-256 манифеста.")
    image = decode_image(raw)
    height, width = image.shape
    size = row.get("image_size")
    if (not isinstance(size, dict) or any(type(size.get(key)) is not int for key in ("width", "height"))
            or (width, height) != (size["width"], size["height"])):
        raise ValueError(f"{row['name']}: размер изображения не совпадает с манифестом.")
    validate_view(row, width, height)
    replies = []
    if not isinstance(row.get("responses"), list):
        raise ValueError("responses должен быть массивом.")
    for response in row["responses"]:
        if not isinstance(response, dict):
            raise ValueError("Каждая размеченная позиция должна быть объектом.")
        x, y = response["x"], response["y"]
        if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
            raise ValueError(f"{row['name']}: экранная точка вне изображения.")
        reply = normalized_reply(response)
        replies.append({
            "x": x, "y": y, **reply,
            "location": control_location(response.get("control_location")) if reply["status"] == "ok" else None,
        })
    return image, replies
