"""Hikvision ISAPI alertStream transport and explicit target classification."""

import asyncio
import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from email.message import Message
from typing import TYPE_CHECKING

import aiohttp
from yarl import URL

from .discovery import hik_capabilities
from .metadata import local_name, rectangle, target, valid_key

if TYPE_CHECKING:
    from frigate.config.camera.camera_events import CameraEventsConfig

MOTION = {"vmd", "motiondetection", "vmdhumanvehicle"}
HUMAN = {"humandetection", "humanbodydetection", "peopledetection", "persondetection"}
SMART = {
    "linedetection",
    "fielddetection",
    "regionentrance",
    "regionexiting",
    "intrusiondetection",
    "linecrossing",
    "regionentrancedetection",
    "regionexitingdetection",
    "smartmotion",
}
MAX_MESSAGE = 1024 * 1024


def _fields(body: bytes) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}

    def add(key: str, value: object) -> None:
        if isinstance(value, dict):
            for name, item in value.items():
                add(name, item)
        elif isinstance(value, list):
            for item in value:
                add(key, item)
        elif isinstance(value, str | int | float):
            fields.setdefault(key.lower(), []).append(str(value).strip().lower())

    if body.lstrip().startswith(b"{"):
        add("", json.loads(body))
    elif b"<!DOCTYPE" not in body.upper() and b"\0" not in body:
        root = ET.fromstring(body)
        for node in root.iter():
            if node.text:
                add(node.tag.rsplit("}", 1)[-1], node.text)
    return fields


def alerts(body: bytes, channel: int, *, sdk: bool = False) -> list[tuple]:
    """Keep each classified target, with a box only when it belongs to that target."""
    if not body or len(body) > MAX_MESSAGE:
        return []
    try:
        fields = _fields(body)
    except (ET.ParseError, ValueError, LookupError, RecursionError):
        return []

    def first(key):
        return fields.get(key, [""])[0]

    actual = first("dynchannelid") or first("channelid")
    rule = first("eventtype")
    kind = rule.partition("-")[0]
    state = first("eventstate")
    if sdk:
        # Only accept explicit states. A missing state is not a recovery.
        if state in ("start", "on"):
            state = "active"
        elif state in ("end", "stop", "off", "cleared"):
            state = "inactive"
        ids = set(fields.get("ruleid") or fields.get("regionid") or [])
        if len(ids) == 1 and rule == kind and kind in SMART:
            number = ids.pop()
            if number.isdecimal() and len(number) <= 5:
                rule = f"{kind}-{number}"
    if (
        (actual and actual != str(channel))
        or not valid_key(rule)
        or kind == "heartbeat"
        or (kind == "videoloss" and not sdk)
        or state not in ("active", "inactive")
    ):
        return []
    target_keys = ("detectiontarget", "targettype", "recognitiontype")
    labels = {target(value) for key in target_keys for value in fields.get(key, [])} - {
        ""
    }
    if kind in HUMAN or (sdk and kind == "humanrecognition"):
        labels.add("person")
    if kind in ("vehicledetection", "vehicle"):
        labels.add("car")
    if state == "inactive":
        # An unrecognized class must not become an all-target clear.
        if (
            sdk
            and not labels
            and any(v for key in target_keys for v in fields.get(key, []))
        ):
            return []
        return [(rule, label, False) for label in sorted(labels or {""})]
    if not labels:
        labels.add("motion" if kind in MOTION else "")
    boxes = {}
    # Only use explicit object rectangles. A rule polygon is not a target.
    if any(key in fields for key in ("width", "left")):

        def inspect(node):
            if isinstance(node, list):
                for item in node:
                    inspect(item)
            if not isinstance(node, dict):
                return
            attrs = {k.lower(): v for k, v in node.items()}
            label = next((target(str(attrs[k])) for k in target_keys if k in attrs), "")
            if not label and len(labels) == 1:
                label = next(iter(labels))
            for key in ("targetrect", "boundingbox", "rect", "targetregion"):
                region = attrs.get(key)
                if isinstance(region, dict) and (
                    box := rectangle({k.lower(): v for k, v in region.items()})
                ):
                    boxes[label] = box
            for child in node.values():
                inspect(child)

        def unpack(node):
            return {
                local_name(child.tag): unpack(child) if len(child) else child.text
                for child in node
            }

        try:
            if body.lstrip().startswith(b"{"):
                inspect(json.loads(body))
            else:
                for node in ET.fromstring(body).iter():
                    if any(
                        local_name(e.tag).lower()
                        in ("targetrect", "boundingbox", "rect", "targetregion")
                        for e in node
                    ):
                        inspect(unpack(node))
        except (RecursionError, ValueError, ET.ParseError):
            pass
    return [
        (rule, label, True, boxes[label]) if label in boxes else (rule, label, True)
        for label in sorted(labels)
    ]


def parse_alert(body: bytes, channel: int) -> tuple | None:
    """Read the first recognized class for single-alarm clients."""
    return next(
        (item for item in alerts(body, channel) if item[1] or not item[2]), None
    )


async def discover(settings: "CameraEventsConfig") -> set[str]:
    base = URL.build(
        scheme="https" if settings.https else "http",
        host=settings.host,
        port=settings.port or None,
    )
    auth = aiohttp.DigestAuthMiddleware(settings.user, settings.password)
    channel = settings.channel
    paths = [
        "/ISAPI/Event/triggers",
        "/ISAPI/Event/triggers/capabilities",
        f"/ISAPI/System/Video/inputs/channels/{channel}/motionDetection/capabilities",
        f"/ISAPI/Smart/LineDetection/{channel}/capabilities",
        f"/ISAPI/Smart/FieldDetection/{channel}/capabilities",
        "/ISAPI/Smart/capabilities",
    ]
    found = set()
    # Return partial results before the runtime's 15-second discovery deadline.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 14
    async with aiohttp.ClientSession(middlewares=(auth,)) as session:
        for path in paths:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            timeout = aiohttp.ClientTimeout(total=min(2.5, remaining))
            try:
                async with session.get(
                    base.with_path(path), allow_redirects=False, timeout=timeout
                ) as response:
                    # A 403 can mean invalidOperation or notSupport for this URL only.
                    if response.status in (401, 423, 429):
                        break
                    if response.status == 200:
                        body = bytearray()
                        async for chunk in response.content.iter_chunked(16384):
                            body.extend(chunk)
                            if len(body) > MAX_MESSAGE:
                                break
                        found.update(hik_capabilities(bytes(body), channel))
            except (aiohttp.ClientError, OSError, ValueError):
                continue
    return found


async def stream(
    settings: "CameraEventsConfig",
    *,
    ready=None,
    capture=None,
) -> AsyncIterator[tuple]:
    """Read bounded XML/JSON parts. Discard attached images as they arrive."""
    url = URL.build(
        scheme="https" if settings.https else "http",
        host=settings.host,
        port=settings.port or None,
        path="/ISAPI/Event/notification/alertStream",
    )
    auth = aiohttp.DigestAuthMiddleware(settings.user, settings.password)
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=90)
    async with (
        aiohttp.ClientSession(timeout=timeout, middlewares=(auth,)) as session,
        session.get(url, allow_redirects=False, raise_for_status=True) as response,
    ):
        if response.status != 200 or not response.content_type.startswith("multipart/"):
            raise ValueError("Expected a multipart ISAPI stream")
        mime = Message()
        mime["Content-Type"] = response.headers["Content-Type"]
        delimiter = mime.get_boundary()
        if not delimiter or len(delimiter) > 70:
            raise ValueError("Missing or invalid ISAPI boundary")
        if ready:
            ready()
        async for body in _parts(response.content, b"--" + delimiter.encode()):
            if capture:
                capture("ISAPI", body)
            for alarm in alerts(body, settings.channel):
                yield alarm


async def _parts(reader: aiohttp.StreamReader, boundary: bytes) -> AsyncIterator[bytes]:
    """Some Hikvision firmware includes the separator CRLF in Content-Length.

    Process a sized part immediately. Waiting for the next boundary can delay
    an alarm until the next heartbeat. Accept either convention on the wire.
    """
    line = await reader.readline()
    while line:
        if not line.strip():
            line = await reader.readline()
            continue
        if line.strip() == boundary + b"--":
            return
        if line.strip() != boundary:
            raise ValueError("Invalid ISAPI boundary")
        fields = {}
        budget = 8192
        while (header := await reader.readline()) not in (b"\r\n", b"\n"):
            budget -= len(header)
            if not header or budget < 0:
                raise ValueError("Invalid ISAPI part headers")
            key, _, value = header.partition(b":")
            fields[key.strip().lower()] = value.strip()
        image = fields.get(b"content-type", b"").lower().startswith(b"image/")
        if b"content-length" in fields:
            size = int(fields[b"content-length"])
            if size < 0 or size > 32 * MAX_MESSAGE:
                raise ValueError("Invalid ISAPI part length")
            if image or size > MAX_MESSAGE:
                while size:
                    size -= len(await reader.readexactly(min(size, 65536)))
            else:
                yield await reader.readexactly(size)
            line = await reader.readline()
        else:
            body = bytearray()
            while (line := await reader.readline()) and not line.startswith(boundary):
                if not image and len(body) <= MAX_MESSAGE:
                    body.extend(line)
            if not image and len(body) <= MAX_MESSAGE:
                yield bytes(body)
