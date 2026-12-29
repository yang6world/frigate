"""Bounded, opt-in event diagnostics. Never retain images or unparsed bytes."""

import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, field

from .metadata import local_name, parse_xml

SAFE = {
    "eventtype",
    "eventstate",
    "channelid",
    "dynchannelid",
    "detectiontarget",
    "recognitiontype",
    "targettype",
    "objecttype",
    "class",
    "type",
    "topic",
    "active",
    "state",
    "logicalstate",
    "ismotion",
    "isactive",
    "protocol",
    "motion_events_write",
    "target",
    "alarm",
    "command",
    "length",
    "ruleid",
    "regionid",
    "x",
    "y",
    "left",
    "top",
    "right",
    "bottom",
    "height",
    "width",
    "probability",
    "confidence",
    "number",
    "timestamp",
    "utctime",
    "datetime",
}
MASK = "[redacted]"


def clean(key, value):
    if key.lower() not in SAFE:
        return MASK
    if isinstance(value, str) and (
        len(value) > 200
        or re.search(
            r"@|://|(?:\d+\.){3}\d+|(?:[\da-fA-F]{2}[:-]){5}|password|bearer|token|secret",
            value,
            re.IGNORECASE,
        )
    ):
        return MASK
    return value


def sanitize(body: bytes) -> str:
    if len(body) > 65536:
        return "[oversized payload]"
    try:
        if body.lstrip().startswith(b"<"):
            root = parse_xml(body)
            for node in root.iter():
                node.tag = local_name(node.tag)
                node.tail = None
                if node.text and node.text.strip():
                    node.text = clean(node.tag, node.text.strip())
                attrs = dict(node.attrib)
                node.attrib.clear()
                for key, value in attrs.items():
                    key = local_name(key)
                    if key == "Name" and node.tag == "SimpleItem":
                        node.set(
                            key, value if re.fullmatch(r"[\w.-]{1,64}", value) else MASK
                        )
                    else:
                        node.set(
                            key,
                            str(
                                clean(
                                    attrs.get("Name", key) if key == "Value" else key,
                                    value,
                                )
                            ),
                        )
            ET.indent(root)
            return ET.tostring(root, encoding="unicode")[:8192]
        if body in (b"online", b"offline", b"ON", b"OFF"):
            return body.decode()

        def scrub(key, value):
            if isinstance(value, dict):
                return {k: scrub(k, v) for k, v in value.items()}
            if isinstance(value, list):
                return [scrub(key, v) for v in value]
            return clean(key, value)

        return json.dumps(scrub("", json.loads(body)), ensure_ascii=True, indent=2)[
            :8192
        ]
    except (ValueError, RecursionError, UnicodeError):
        return "[invalid payload]"


@dataclass
class Capture:
    expires: float
    records: deque = field(default_factory=lambda: deque(maxlen=50))


class Diagnostics:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions: dict[str, Capture] = {}
        self.status: dict[str, str] = {}

    def connection(self, name: str, status: str) -> None:
        with self.lock:
            self.status[name] = status

    def remaining(self, name: str) -> int:
        with self.lock:
            session = self.sessions.get(name)
            return (
                max(0, int(session.expires - time.monotonic() + 0.999))
                if session
                else 0
            )

    def expire(self):
        now = time.monotonic()
        with self.lock:
            for name in list(self.sessions):
                if self.sessions[name].expires <= now:
                    del self.sessions[name]

    def record(self, name, kind, body):
        with self.lock:
            capture = self.sessions.get(name)
            if not capture or capture.expires <= time.monotonic():
                return
        payload = sanitize(body)
        with self.lock:
            if self.sessions.get(name) is capture:
                capture.records.appendleft(
                    {"time": time.time(), "type": kind, "payload": payload}
                )

    def snapshot(self, name, action="read"):
        self.expire()
        with self.lock:
            if action == "start":
                self.sessions[name] = Capture(time.monotonic() + 600)
            elif action == "stop":
                self.sessions.pop(name, None)
            capture = self.sessions.get(name)
            if action == "clear" and capture:
                capture.records.clear()
            return {
                "status": self.status.get(name, "connecting"),
                "remaining": max(0, int(capture.expires - time.monotonic() + 0.999))
                if capture
                else 0,
                "records": list(capture.records) if capture else [],
            }
