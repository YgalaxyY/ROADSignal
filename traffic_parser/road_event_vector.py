"""Decode point features in a trfe protobuf tile already loaded by the map."""

import re
from dataclasses import dataclass


_EVENT_ID = re.compile(rb"u[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class VectorAccident:
    identifier: str
    x: int
    y: int
    description: str | None
    feature_index: int = 0


def _varint(data, pos):
    value = 0
    for shift in range(0, 64, 7):
        if pos >= len(data) or (shift == 63 and data[pos] > 1):
            raise ValueError("Invalid trfe varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError("Oversized trfe varint")


def _packed(data):
    pos = 0
    while pos < len(data):
        value, pos = _varint(data, pos)
        yield value


def _message(data):
    if not isinstance(data, bytes):
        raise ValueError("Expected trfe message")
    fields = {}
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        number, wire = divmod(key, 8)
        if not 0 < number < 2**29 or wire not in (0, 2):
            raise ValueError("Unsupported trfe field")
        value, pos = _varint(data, pos)
        if wire == 2:
            end = pos + value
            if end > len(data):
                raise ValueError("Truncated trfe field")
            value, pos = data[pos:end], end
        fields.setdefault(number, []).append(value)
    return fields


def _one(message, number):
    values = message.get(number, ())
    if len(values) != 1 or not isinstance(values[0], bytes):
        raise ValueError("Missing or repeated trfe field")
    return values[0]


def _accident(feature, keys, values):
    properties = _message(_one(feature, 6))
    indices = list(_packed(_one(properties, 2)))
    if (properties.get(1) != [0] or len(indices) != len(keys)
            or any(index >= len(values) for index in indices)):
        raise ValueError("Unknown trfe attribute layout")
    attrs = {key: values[index] for key, index in zip(keys, indices)}
    if _one(attrs[b"eventType"], 1) != b"ACCIDENT":
        return None
    tags = _message(_one(attrs[b"eventTags"], 8))
    if b"accident" not in tags.get(1, ()):
        raise ValueError("Conflicting trfe accident type")
    if _one(attrs[b"future"], 1) != b"0":
        return None
    identifier = _one(attrs[b"road_events_id"], 1)
    metadata = _message(_one(feature, 7))
    second_id = _one(_message(_one(metadata, 36)), 1)
    if not _EVENT_ID.fullmatch(identifier) or identifier != second_id:
        raise ValueError("Invalid or conflicting trfe ID")
    description = _one(attrs[b"description"], 1).decode("utf-8").strip() if b"description" in attrs else None
    return identifier.decode("ascii"), description or None


def decode_events(data: bytes) -> tuple[VectorAccident, ...]:
    """Return local tile points. An unknown layout is never evidence of absence."""
    if not isinstance(data, bytes) or not 0 < len(data) <= 256 * 1024:
        raise ValueError("Invalid trfe payload size")
    tile = _message(data)
    if tile.get(1) != [8]:
        raise ValueError("Unsupported trfe extent")
    if len(tile) == 1:
        return ()
    layer = _message(_one(tile, 6))
    if _one(layer, 1) != b"trfe":
        raise ValueError("Unexpected vector layer")
    features = layer.get(2, ())
    counts = _one(tile, 3)
    if not features or counts != b"\x01" * len(features):
        raise ValueError("Expected one point per trfe feature")
    keys = _message(_one(tile, 4)).get(1, ())
    if (not all(isinstance(key, bytes) for key in keys) or len(set(keys)) != len(keys)
            or not {b"eventType", b"eventTags", b"future", b"road_events_id"}.issubset(keys)):
        raise ValueError("Unknown trfe keys")
    values = [_message(item) for item in tile.get(5, ())]
    # Signed ZigZag offsets relative to the 256-pixel tile centre. Callers
    # verify the position against the same generation's visible markers.
    points = [128 + ((v >> 1) ^ -(v & 1)) for v in _packed(_one(tile, 2))]
    if len(points) != 2 * len(features) or any(not 0 <= v < 256 for v in points):
        raise ValueError("Invalid trfe point coordinates")
    events = []
    for index, feature in enumerate(features):
        accident = _accident(_message(feature), keys, values)
        if accident is not None:
            identifier, description = accident
            events.append(VectorAccident(identifier, points[2 * index], points[2 * index + 1], description, index))
    return tuple(events)
