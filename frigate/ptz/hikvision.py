"""Shared Hikvision command validation and image-space positioning."""

import re

from frigate.camera_events.metadata import local_name, parse_xml

DIRECTIONS = {
    "move_up": 21,
    "move_down": 22,
    "move_left": 23,
    "move_right": 24,
    "zoom_in": 11,
    "zoom_out": 12,
    "focus_in": 13,
    "focus_out": 14,
}


def rectangle(command: str) -> tuple[int, int, int, int] | None:
    """Convert Frigate normalized coordinates to NET_DVR_POINT_FRAME."""
    if not command.startswith("move_relative_") or len(command) > 128:
        return None
    values = command.removeprefix("move_relative_").split("_")
    if len(values) not in (2, 3):
        return None
    try:
        pan, tilt, zoom = map(float, values if len(values) == 3 else [*values, "0"])
    except ValueError:
        return None
    if not all(-1 <= v <= 1 for v in (pan, tilt, zoom)):
        return None

    def axis(center):
        width = max(3, round(abs(zoom) * 255)) if zoom else 0
        start = max(0, min(255 - width, round((255 * (center + 1) - width) / 2)))
        return (start + width, start) if zoom < 0 else (start, start + width)

    left, right = axis(pan)
    top, bottom = axis(-tilt)
    return left, top, right, bottom


READS = {"capabilities", "presets", "status", "zoom_status", "zoom_range"}


def read_path(channel: int, operation: str) -> str:
    paths = {
        "channels": "/ISAPI/PTZCtrl/channels",
        "device": "/ISAPI/System/deviceInfo",
        "streams": "/ISAPI/Streaming/channels",
    }
    if operation in paths:
        return paths[operation]
    if operation not in READS:
        raise ValueError("Unknown PTZ query")
    endpoint = {"zoom_status": "status", "zoom_range": "capabilities"}.get(
        operation, operation
    )
    return f"/ISAPI/PTZCtrl/channels/{channel}/{endpoint}"


def capabilities(
    xml: bytes, channels: bytes = b"", channel: int = 1
) -> list[str] | None:
    """None means unknown. A successful, empty PTZ channel list is definitive."""
    flags = {}
    if channels:
        catalog = parse_xml(channels)
        if local_name(catalog.tag) == "PTZChannelList":
            for item in catalog.findall("{*}PTZChannel"):
                if item.findtext("{*}id", "").strip() == str(channel):
                    flags = {
                        local_name(n.tag).lower(): (n.text or "").strip().lower()
                        for n in item
                    }
                    break
            else:
                return []
    negative = ("false", "0", "no")
    if flags.get("enabled") in negative:
        return []
    root = parse_xml(xml or b"<unknown/>")
    features = set()
    if flags or local_name(root.tag) in ("PTZChanelCap", "PTZChannelCap"):
        features.add("pt")
    for node in root.iter():
        tag = local_name(node.tag).lower()
        value = (node.text or "").strip().lower()
        if tag in (
            "issupportptz",
            "pansupport",
            "tiltsupport",
            "zoomsupport",
            "focussupport",
        ):
            flags.setdefault(tag, value)
        if value in negative:
            continue
        if tag in (
            "continuouspantiltspace",
            "issupportptz",
            "pansupport",
            "tiltsupport",
        ):
            features.add("pt")
        if tag in {
            "zoom",
            "zoomrange",
            "absolutezoom",
            "issupportzoom",
            "zoomlimit",
            "continuouszoomspace",
        }:
            features.add("zoom")
        if tag in {"focus", "focusrange", "issupportfocus", "manualfocus"}:
            features.add("focus")
        if tag in {
            "position3d",
            "issupportposition3d",
            "issupport3dposition",
            "issupport3dzoom",
            "ptzzoomin",
            "issupportptz3d",
        }:
            features.update(("pt-r", "pt-r-fov", "zoom-r"))
    if zoom_range(root):
        features.add("zoom-a")
    if flags.get("issupportptz") in negative:
        return []
    fixed = flags.get("pansupport") in negative and flags.get("tiltsupport") in negative
    if fixed:
        features.difference_update(("pt", "pt-r", "pt-r-fov", "zoom-r"))
    for lens in ("zoom", "focus"):
        value = flags.get(lens + "support")
        if value in negative:
            features.discard(lens)
            if lens == "zoom":
                features.difference_update(("zoom-r", "zoom-a"))
        elif value in ("true", "1", "yes"):
            features.add(lens)
    return sorted(features) if features or fixed else None


def zoom_range(xml) -> list[int] | None:
    """Only accept absolute lens units, never continuous motor speed limits."""
    root = parse_xml(xml) if isinstance(xml, bytes) else xml
    for node in root.iter():
        tag = local_name(node.tag).lower()
        if tag == "absolutezoom":
            lo, hi = node.get("min", ""), node.get("max", "")
        elif tag in ("absolutezoomspace", "absolutezoompositionspace"):
            lo = node.findtext("{*}ZRange/{*}Min", "")
            hi = node.findtext("{*}ZRange/{*}Max", "")
        else:
            continue
        if (
            all(re.fullmatch(r"[0-9]{1,5}", v) for v in (lo, hi))
            and 0 < int(lo) < int(hi) <= 65535
        ):
            return [int(lo), int(hi)]
    return None


def zoom_status(xml: bytes) -> list[int] | None:
    pose = parse_xml(xml).find(".//{*}AbsoluteHigh")
    if pose is None:
        return None
    values = [
        pose.findtext("{*}" + k, "") for k in ("azimuth", "elevation", "absoluteZoom")
    ]
    if not all(re.fullmatch(r"-?[0-9]{1,5}", v) for v in values):
        return None
    pan, tilt, zoom = map(int, values)
    if 0 <= pan <= 3600 and abs(tilt) <= 1800 and 0 < zoom <= 65535:
        return [pan, tilt, zoom]
    return None


def zoom_target(action: str) -> int | None:
    if re.fullmatch(r"absolute_[1-9][0-9]{0,4}", action):
        value = int(action[9:])
        if value <= 65535:
            return value
    return None


def motion_status(xml: bytes) -> bool | list[int] | None:
    """Prefer motor status, otherwise expose measured positions for comparison."""
    states = []
    root = parse_xml(xml)
    for node in root.iter():
        if local_name(node.tag).lower() in (
            "movestatus",
            "pantiltstatus",
            "ptzmovestatus",
            "pantilt",
        ):
            value = (node.text or "").strip().lower()
            if value in ("moving", "idle", "stopped"):
                states.append(value == "moving")
    if states:
        return any(states)
    pose = root.find(".//{*}AbsoluteHigh")
    if pose is not None:
        pan = pose.findtext("{*}azimuth", "")
        tilt = pose.findtext("{*}elevation", "")
        if (
            re.fullmatch(r"\d{1,5}", pan)
            and re.fullmatch(r"-?\d{1,4}", tilt)
            and (int(pan) or int(tilt))
            and int(pan) <= 3600
            and abs(int(tilt)) <= 1800
        ):
            return [int(pan), int(tilt)]
    return None


def parse_reply(operation, xml):
    return {
        "capabilities": capabilities,
        "presets": presets,
        "status": motion_status,
        "zoom_status": zoom_status,
        "zoom_range": zoom_range,
    }[operation](xml)


def presets(xml: bytes) -> dict[str, int]:
    result = {}
    budget = 48000
    for item in parse_xml(xml).iter():
        if local_name(item.tag) != "PTZPreset":
            continue
        fields = {local_name(child.tag): (child.text or "").strip() for child in item}
        number = fields.get("id", "")
        if fields.get("enabled", "true").lower() in ("false", "0") or not re.fullmatch(
            r"[1-9][0-9]{0,3}", number
        ):
            continue
        name = fields.get("presetName", "")
        if (
            not re.fullmatch(r"[\w .()-]{1,48}", name)
            or name.isdecimal()
            or name.lower() in result
        ):
            name = number
        result[name.lower()] = int(number)
        # The SDK pipe reads one ASCII-escaped JSON line at a time.
        budget -= len(name) * 12 + 16
        if budget < 0 or len(result) >= 512:
            break
    return result


def validate(command: str, features: list[str], names: dict[str, int]) -> str | None:
    """Only forward canonical ASCII commands. Never send user text to SDK stdin."""
    if command == "stop":
        return command
    if command in DIRECTIONS:
        feature = command.split("_")[0]
        if ("pt" if feature == "move" else feature) in features:
            return command
    if command.startswith("preset_") and (features or names):
        key = command[7:].lower()
        if key in names:
            return f"preset_{names[key]}"
        if re.fullmatch(r"[1-9][0-9]{0,3}", key):
            return command
    if (
        "pt-r-fov" in features
        and command.isascii()
        and not any(c.isspace() for c in command)
        and (box := rectangle(command))
        and (box[0] == box[2] or "zoom-r" in features)
    ):
        return command
    return None
