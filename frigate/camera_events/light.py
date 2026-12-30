"""Hikvision supplement light. Only modify an advertised mode on the chosen input."""

import re

from .metadata import local_name, parse_xml

HIK_MODES = {
    "infrared": "irLight",
    "white": "colorVuWhiteLight",
    "smart": "eventIntelligence",
    "off": "close",
}
LIGHT_ACTIONS = {"light_info", "light_state", *("light_" + mode for mode in HIK_MODES)}


def light_path(channel: int, capabilities: bool = False) -> str:
    path = f"/ISAPI/Image/channels/{channel}/supplementLight"
    return path + "/capabilities" if capabilities else path


def _mode(body: bytes):
    root = parse_xml(body)
    fields = root.findall("{*}supplementLightMode")
    if local_name(root.tag) != "SupplementLight" or len(fields) != 1:
        raise ValueError("Invalid supplement light response")
    return fields[0]


def options(body: bytes) -> list[str]:
    advertised = {s.strip() for s in _mode(body).get("opt", "").split(",")}
    return [name for name, value in HIK_MODES.items() if value in advertised]


def current(body: bytes) -> str | None:
    raw = (_mode(body).text or "").strip()
    return next((k for k, v in HIK_MODES.items() if v == raw), None)


def update(body: bytes, mode: str) -> bytes:
    """Preserve vendor-specific brightness and event settings byte for byte."""
    _mode(body)
    if mode not in HIK_MODES:
        raise ValueError("Invalid light mode")
    changed, count = re.subn(
        rb"(<(?:[\w.-]+:)?supplementLightMode\b[^>]*>)[^<]*(</(?:[\w.-]+:)?supplementLightMode>)",
        lambda m: m[1] + HIK_MODES[mode].encode() + m[2],
        body,
    )
    if count != 1 or current(changed) != mode:
        raise ValueError("Ambiguous supplement light response")
    return changed


async def isapi_light(client, action: str):
    channel = client.settings.channel
    path = light_path(channel)
    if action == "light_info":
        data = await client._exchange("GET", light_path(channel, True))
        return options(data) if data else []
    body = await client._exchange("GET", path)
    if not body:
        raise OSError("Light state unavailable")
    if action != "light_state":
        mode = action.removeprefix("light_")
        if mode not in await isapi_light(client, "light_info"):
            raise ValueError("Unsupported light mode")
        if not await client._exchange("PUT", path, update(body, mode)):
            raise ValueError("Light update rejected")
        body = await client._exchange("GET", path)
    return current(body) if body else None


def sdk_light(sdk, session: int, channel: int, action: str):
    """Only run inside the shared HCNetSDK worker."""
    from frigate.ptz.sdk import xml_exchange

    path = light_path(channel)
    if action == "light_info":
        data = xml_exchange(sdk, session, light_path(channel, True))
        return options(data) if data else []
    body = xml_exchange(sdk, session, path)
    if action != "light_state":
        mode = action.removeprefix("light_")
        if mode not in sdk_light(sdk, session, channel, "light_info"):
            raise ValueError("Unsupported light mode")
        xml_exchange(sdk, session, path, update(body, mode))
        body = xml_exchange(sdk, session, path)
    return current(body)
