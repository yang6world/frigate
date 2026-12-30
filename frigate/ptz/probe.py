"""Read-only native camera probe for the add-camera wizard."""

import asyncio
import json
import platform
import re

import aiohttp

from frigate.camera_events.metadata import local_name, parse_xml

from .isapi import Isapi

_probe_lock = asyncio.Lock()


def describe(device, streams, channel, local, features, presets, status):
    """Only return public device fields and channel IDs, never camera credentials."""
    result = {"success": True, "ptz_supported": None}
    if device:
        root = parse_xml(device)
        for tag, key in (
            ("manufacturer", "manufacturer"),
            ("model", "model"),
            ("firmwareVersion", "firmware_version"),
        ):
            value = root.findtext("{*}" + tag, "").strip()
            if value:
                result[key] = value[:128]
    ids = set()
    if streams:
        for item in parse_xml(streams).iter():
            if local_name(item.tag) != "StreamingChannel":
                continue
            number = item.findtext("{*}id", "").strip()
            if (
                re.fullmatch(r"[1-9][0-9]{2,6}", number)
                and int(number) // 100 == channel
            ):
                ids.add(int(number))
    if features is not None:
        result["ptz_supported"] = bool(features)
        result["features"] = features
        result["move_status_supported"] = status is not None
        result["autotrack_supported"] = "pt-r-fov" in features and status is not None
    if presets is not None:
        result["presets_count"] = len(presets)
    result["profiles_count"] = len(ids)
    result["stream_paths"] = [f"/Streaming/Channels/{i}" for i in sorted(ids)]
    if not ids and local:
        result["stream_paths"] = [f"/h264/ch{channel}/main/av_stream"]
    return result


def probe_sdk(native, session, channel, local):
    """Run inside the SDK worker, including devices with no public HTTP API."""
    from .sdk import query, read_ptz

    def read(operation):
        try:
            return read_ptz(native, session, channel, operation)
        except (ValueError, OSError, AttributeError):
            return None

    features = read("capabilities")
    return describe(
        query(native, session, channel, "device"),
        query(native, session, channel, "streams"),
        channel,
        local,
        features,
        read("presets") if features != [] else None,
        read("status") if features else None,
    )


async def _probe_worker(settings):
    from frigate.camera_events.sdk_manager import sdk_path, start_worker

    data = {
        "login": {
            "host": settings.host,
            "port": settings.port,
            "user": settings.user,
            "password": settings.password,
            "local": settings.sdk_local,
        },
        "local": settings.sdk_local,
        "channel": settings.channel,
    }
    # A new device has no runtime session. Limit temporary probes to one.
    async with _probe_lock:
        child = await start_worker(sdk_path(platform.machine()).parent, "--probe")
        try:
            raw, _ = await child.communicate(json.dumps(data).encode() + b"\n")
            if child.returncode == 0:
                result = json.loads(raw)
                if len(result) == 1 and isinstance(result[0], dict):
                    return result[0]
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
    return {"success": False}


async def probe(settings):
    try:
        async with asyncio.timeout(27):
            if settings.provider == "hcnetsdk":
                return await _probe_worker(settings)
            client = Isapi(settings)
            device = await client.read("device")
            streams = await client.read("streams")
            if not device and not streams:
                return {"success": False}

            async def read(operation):
                try:
                    return await client.request(operation)
                except (aiohttp.ClientError, OSError, ValueError):
                    return None

            features = await read("capabilities")
            return describe(
                device,
                streams,
                settings.channel,
                False,
                features,
                await read("presets") if features != [] else None,
                await read("status") if features else None,
            )
    except (aiohttp.ClientError, OSError, ValueError):
        return {"success": False}
