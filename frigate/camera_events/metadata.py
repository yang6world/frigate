"""Small, protocol-independent target and coordinate helpers."""

import re
import xml.etree.ElementTree as ET

Box = tuple[float, float, float, float]

TARGETS = {
    "human": "person",
    "person": "person",
    "humanbody": "person",
    "vehicle": "car",
    "car": "car",
    "motorvehicle": "car",
    "automobile": "car",
    "motorcycle": "motorcycle",
    "bicycle": "bicycle",
    "bus": "bus",
    "truck": "car",
    "animal": "animal",
}


def target(value: str) -> str:
    return TARGETS.get(value.strip().lower(), "")


def normalize(values, scale: float = 1) -> Box | None:
    """Only draw positive, finite rectangles inside the given coordinate space."""
    try:
        left, top, right, bottom = (float(v) / scale for v in values)
    except (ValueError, TypeError, OverflowError, ZeroDivisionError):
        return None
    if 0 <= left < right <= 1 and 0 <= top < bottom <= 1:
        return left, top, right, bottom
    return None


def rectangle(fields: dict[str, str]) -> Box | None:
    """Parse explicit target rectangles. Never treat a detection region as a box."""
    try:
        if "left" in fields:
            values = [float(fields[k]) for k in ("left", "top", "right", "bottom")]
        else:
            x, y, w, h = [float(fields[k]) for k in ("x", "y", "width", "height")]
            values = [x, y, x + w, y + h]
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return normalize(values)


def local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1].split(":")[-1]


def parse_xml(body: bytes) -> ET.Element:
    if len(body) > 1024 * 1024 or b"<!DOCTYPE" in body.upper() or b"\0" in body:
        raise ValueError("Invalid camera XML")
    try:
        return ET.fromstring(body)
    except (ET.ParseError, LookupError) as error:
        raise ValueError("Invalid camera XML") from error


def valid_key(key: str) -> bool:
    return bool(re.fullmatch(r"[\w./:#@ -]{1,240}", key)) and not key.startswith("__")
