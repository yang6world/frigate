"""Collect camera-declared and observed capabilities without storing credentials."""

import threading
from collections import defaultdict

from .metadata import local_name, parse_xml, target, valid_key


def keys(rule: str, label: str) -> set[str]:
    result = {rule}
    base, _, suffix = rule.rpartition("-")
    if suffix.isdecimal() and base:
        result.add(base)
        if label:
            result.add(f"{base}:{label}")
    if rule == "sdk_people":
        # Existing bindings for the former shared rule must keep working.
        result.update(("sdk_person", "sdk_person:person"))
    if rule in ("sdk_motion", "sdk_person", "sdk_car", "sdk_animal"):
        result.add("sdk_motion_any")
    if label:
        result.add(label)
        if rule != label:
            result.add(f"{rule}:{label}")
    return {key for key in result if valid_key(key)}


class Catalog:
    """Bounded snapshots shared by the protocol threads and the admin API."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.declared: dict[str, set[str]] = defaultdict(set)
        self.observed: dict[str, set[str]] = defaultdict(set)

    def add(self, camera: str, events, *, observed: bool = False) -> None:
        with self.lock:
            bucket = (self.observed if observed else self.declared)[camera]
            for event in events:
                if len(bucket) < 256 and valid_key(event):
                    bucket.add(event)

    def read(self, camera: str) -> dict[str, list[str]]:
        with self.lock:
            return {
                "declared": sorted(self.declared[camera]),
                "observed": sorted(self.observed[camera]),
            }


def hik_capabilities(body: bytes, channel: int) -> set[str]:
    """Read explicitly advertised targets and event triggers, never infer a class from a rule."""
    root = parse_xml(body)
    found = set()
    events = {
        "vmd": "motion",
        "motiondetection": "motion",
        "humandetection": "person",
        "vehicledetection": "car",
        "linedetection": "linedetection",
        "fielddetection": "fielddetection",
        "regionentrance": "regionentrance",
        "regionexiting": "regionexiting",
        "vmdhumanvehicle": "vmdhumanvehicle",
        "intrusiondetection": "intrusiondetection",
    }
    triggers = {
        "motiondetection": "motion",
        "vmd": "motion",
        "linedetect": "linedetection",
        "fielddetect": "fielddetection",
        "regionentrance": "regionentrance",
        "regionexiting": "regionexiting",
        "vehicledetection": "car",
        "humandetection": "person",
        "humanrecognition": "person",
        "intrusiondetection": "fielddetection",
    }
    for element in root.iter():
        key = local_name(element.tag).lower()
        value = (element.text or "").strip().lower()
        if key.endswith("triggercap") and value not in ("false", "0"):
            if trigger := triggers.get(key.removesuffix("triggercap")):
                found.add(trigger)
        elif key == "eventtrigger":
            fields = {
                local_name(e.tag).lower(): (e.text or "").strip().lower()
                for e in element
            }
            if (
                fields.get("videoinputchannelid")
                or fields.get("channelid")
                or str(channel)
            ) != str(channel):
                continue
            kind = fields.get("eventtype", "").partition("-")[0]
            if valid_key(kind):
                found.add(kind)
                if kind in events:
                    found.add(events[kind])
        elif key in (
            "detectiontarget",
            "targettype",
            "recognitiontype",
            "detectiontargettype",
            "targetclass",
        ):
            for token in (element.get("opt") or value).lower().split(","):
                if label := target(token):
                    found.add(label)
        elif key.startswith("issupport") and value in ("true", "1"):
            kind = key.removeprefix("issupport")
            if kind in events:
                found.add(events[kind])
        elif (
            key in events
            and value not in ("false", "0")
            and (len(element) or value in ("true", "1"))
        ):
            found.add(events[key])
    return found
