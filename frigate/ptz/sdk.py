"""HCNetSDK PTZ queries and positioning. Only called by the isolated worker."""

import ctypes as ct

from .hikvision import rectangle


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
    if operation not in ("capabilities", "presets", "status"):
        return b""
    url = f"GET /ISAPI/PTZCtrl/channels/{channel}/{operation}".encode()
    request = XMLInput(
        ct.sizeof(XMLInput), url, len(url), timeout=1500, send_timeout=1000
    )
    buffer = ct.create_string_buffer(256 * 1024)
    result = XMLOutput(ct.sizeof(XMLOutput), ct.addressof(buffer), len(buffer))
    if not sdk.NET_DVR_STDXMLConfig(session, ct.byref(request), ct.byref(result)):
        return b""
    return buffer.raw[: result.written].rstrip(b"\0")


def position(sdk, session, channel, command):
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
