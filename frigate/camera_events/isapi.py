"""Hikvision ISAPI alertStream transport and explicit target classification."""

import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from email.message import Message
from typing import TYPE_CHECKING

import aiohttp
from yarl import URL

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
        elif isinstance(value, str | int):
            fields.setdefault(key.lower(), []).append(str(value).strip().lower())

    if body.lstrip().startswith(b"{"):
        add("", json.loads(body))
    elif b"<!DOCTYPE" not in body.upper() and b"\0" not in body:
        root = ET.fromstring(body)
        for node in root.iter():
            if node.text:
                add(node.tag.rsplit("}", 1)[-1], node.text)
    return fields


def parse_alert(body: bytes, channel: int) -> tuple[str, str, bool] | None:
    """Return rule, label and active state. Never infer people from a region."""
    if not body or len(body) > MAX_MESSAGE:
        return None
    try:
        fields = _fields(body)
    except (ET.ParseError, ValueError, LookupError, RecursionError):
        return None

    def first(key: str) -> str:
        return fields.get(key, [""])[0]

    actual = first("dynchannelid") or first("channelid")
    if actual and actual != str(channel):
        return None
    rule = first("eventtype")
    kind = rule.partition("-")[0]
    state = first("eventstate")
    if kind not in MOTION | HUMAN | SMART or state not in ("active", "inactive"):
        return None

    human = kind in HUMAN or any(
        target in ("human", "person", "humanbody")
        for key in ("detectiontarget", "targettype", "recognitiontype")
        for target in fields.get(key, [])
    )
    if state == "inactive":
        # Closing packets often omit target metadata. End only this rule.
        return rule, "", False
    if human:
        return rule, "person", True
    if kind in MOTION:
        return rule, "motion", True
    return None


async def stream(
    settings: "CameraEventsConfig",
) -> AsyncIterator[tuple[str, str, bool]]:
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
        async for body in _parts(response.content, b"--" + delimiter.encode()):
            alarm = parse_alert(body, settings.channel)
            if alarm is not None:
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
