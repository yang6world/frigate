"""HCNetSDK PTZ queries and positioning. Only called by the isolated worker."""

import ctypes as ct

from frigate.camera_events.hcnetsdk import Ability

from .hikvision import capabilities, parse_reply, read_path, rectangle, zoom_target


class XMLInput(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32),
        ("url", ct.c_char_p),
        ("length", ct.c_uint32),
        ("data", ct.c_void_p),
        ("data_size", ct.c_uint32),
        ("timeout", ct.c_uint32),
        ("flags", ct.c_byte * 4),
        ("send_timeout", ct.c_uint32),
        ("password", ct.c_void_p),
        ("reserved", ct.c_byte * 16),
    ]


class XMLOutput(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32),
        ("buffer", ct.c_void_p),
        ("capacity", ct.c_uint32),
        ("written", ct.c_uint32),
        ("status", ct.c_void_p),
        ("status_size", ct.c_uint32),
        ("data", ct.c_void_p),
        ("reserved", ct.c_byte * 24),
    ]


class PointFrame(ct.Structure):
    _fields_ = [
        (name, ct.c_int32) for name in ("left", "top", "right", "bottom", "reserved")
    ]


def query(sdk, session, channel, operation):
    """Use the logged-in SDK channel, never a second HTTP connection."""
    return xml_exchange(sdk, session, read_path(channel, operation))


def xml_exchange(sdk, session, path: str, body: bytes | None = None):
    """Exchange XML on the existing private SDK session using internal paths."""
    url = (("GET " if body is None else "PUT ") + path).encode()
    data = ct.create_string_buffer(body) if body is not None else None
    request = XMLInput(
        ct.sizeof(XMLInput),
        url,
        len(url),
        ct.addressof(data) if data is not None else None,
        len(body) if body is not None else 0,
        timeout=1500,
        send_timeout=1000,
    )
    buffer = ct.create_string_buffer(256 * 1024)
    result = XMLOutput(ct.sizeof(XMLOutput), ct.addressof(buffer), len(buffer))
    if not sdk.NET_DVR_STDXMLConfig(session, ct.byref(request), ct.byref(result)):
        if body is not None:
            if sdk.NET_DVR_GetLastError() == 13:  # NET_DVR_OPERNOPERMIT
                raise PermissionError("Camera configuration permission denied")
            raise OSError("SDK light update failed")
        return b""
    return buffer.raw[: result.written].rstrip(b"\0")


def _ability(sdk, session, channel):
    output = ct.create_string_buffer(256 * 1024)
    number = ct.c_uint32(channel)
    params = Ability(
        ct.addressof(number), ct.sizeof(number), ct.addressof(output), len(output)
    )
    if sdk.NET_DVR_GetSTDAbility(session, 3619, ct.byref(params)):
        return output.value
    return b""


def _coordinates(sdk, session, channel, scope=False):
    # NET_DVR_PTZSCOPE and NET_DVR_PTZPOS store tenths as packed BCD.
    data = (ct.c_uint16 * (6 if scope else 4))()
    size = ct.c_uint32()
    if not sdk.NET_DVR_GetDVRConfig(
        session,
        294 if scope else 293,
        channel,
        ct.byref(data),
        ct.sizeof(data),
        ct.byref(size),
    ) or size.value != ct.sizeof(data):
        return None
    try:
        values = [int(format(v, "x")) for v in (data[4:] if scope else data[1:])]
    except ValueError:
        return None
    if scope:
        return values if 0 < values[0] < values[1] else None
    if values[0] <= 3600 and values[1] <= 3600 and any(values):
        return values
    return None


def read_ptz(sdk, session, channel, operation):
    if operation == "capabilities":
        channels = query(sdk, session, channel, "channels")
        if capabilities(b"", channels, channel) == []:
            return []
        body = query(sdk, session, channel, operation)
        if not body or b"ResponseStatus" in body:
            body = _ability(sdk, session, channel)
        return capabilities(body, channels, channel)
    if operation in ("zoom_range", "zoom_status"):
        return _coordinates(sdk, session, channel, scope=operation == "zoom_range")
    body = query(sdk, session, channel, operation)
    result = parse_reply(operation, body) if body else None
    if operation == "status" and result is None:
        pose = _coordinates(sdk, session, channel)
        if pose and any(pose[:2]):
            return pose[:2]
    return result


def position(sdk, session, channel, command):
    if target := zoom_target(command):
        if target > 9999:
            return False
        # NET_DVR_SET_PTZPOS, action 4 changes only the lens.
        data = (ct.c_uint16 * 4)(4, 0, 0, int(str(target), 16))
        return sdk.NET_DVR_SetDVRConfig(
            session, 292, channel, ct.byref(data), ct.sizeof(data)
        )
    if (
        command.startswith("preset_")
        and command[7:].isdigit()
        and 0 < int(command[7:]) <= 9999
    ):
        return sdk.NET_DVR_PTZPreset_Other(session, channel, 39, int(command[7:]))
    if coords := rectangle(command):
        frame = PointFrame(*coords, 0)
        return sdk.NET_DVR_PTZSelZoomIn_EX(session, channel, ct.byref(frame))
    return False
