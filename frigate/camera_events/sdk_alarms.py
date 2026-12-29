"""Copy bounded HCNetSDK alarm data while native callback pointers are valid."""

import ctypes as ct
from dataclasses import dataclass

COMM_ALARM = 0x1100
COMM_ALARM_V30 = 0x4000
COMM_ALARM_V40 = 0x4007
COMM_ALARM_RULE = 0x1102
COMM_PEOPLE_DETECTION_UPLOAD = 0x4014
COMM_ISAPI_ALARM = 0x6009
COMM_VCA_ALARM = 0x4993
COMM_IPC_AUXALARM_RESULT = 0x2820
COMM_ALARM_AUDIOEXCEPTION = 0x1150

# NET_DVR_ALARMINFO dwAlarmType, independent of the outer command.
BASIC = {
    0: "alarminput",
    1: "diskfull",
    2: "videoloss",
    3: "motion",
    4: "diskunformatted",
    5: "diskerror",
    6: "tamperdetection",
    7: "videostandardmismatch",
    8: "illegalaccess",
    9: "videoexception",
    10: "recordexception",
    11: "scenechangedetection",
    12: "arrayexception",
    13: "resolutionmismatch",
    15: "smartdetection",
    16: "poeexception",
    19: "audioloss",
    23: "pulseinput",
    24: "facediskerror",
    25: "facelibrarychange",
    26: "facepicturechange",
}
CHANNEL_TYPES = {2, 3, 6, 9, 10, 11, 13, 15, 16, 19}
MOTION_TARGETS = {1: "person", 2: "car", 3: "animal"}
AUXILIARY = {1: "pir", 2: "wirelessalarm", 3: "callhelp"}
AUDIO = {1: "audioloss", 2: "audiosurge", 3: "audiodrop"}

# VCA_RULE_EVENT_TYPE_EX. Keep each configured rule separate from its peers.
RULES = {
    1: "linedetection",
    2: "regionentrance",
    3: "regionexiting",
    4: "fielddetection",
    5: "loitering",
    6: "lefttake",
    7: "parking",
    8: "running",
    9: "highdensity",
    10: "violentmotion",
    11: "climbing",
    12: "getup",
    13: "unattendedbaggage",
    14: "attendedbaggage",
    15: "leaveposition",
    16: "trailing",
    17: "keypersongetup",
    18: "standup",
    20: "falldown",
    21: "audioexception",
    22: "advancedclimbing",
    23: "toilettarry",
    24: "yardtarry",
    25: "advancedlinedetection",
    26: "lecture",
    27: "answer",
    29: "humanenter",
    30: "overtime",
    31: "stickup",
    32: "installscanner",
    35: "peoplenumchange",
    36: "spacingchange",
    37: "combinedrule",
    38: "sitquietly",
    39: "highdensitystatus",
    42: "blackboardwrite",
}

# Name, NET_VCA_DEV_INFO offset, optional extended IVMS channel offset.
DEVICE_EVENTS = {
    0x1130: ("scenechangedetection", 4, 152),
    0x1151: ("defocus", 4, 152),
    0x4013: ("vandalproof", 12, None),
    0x4010: ("facedetection", 16, None),
}


@dataclass(frozen=True, slots=True)
class Alarm:
    """Owned values only. An empty rule and body indicate diagnostics only."""

    command: int
    length: int
    kind: int | None = None
    channels: tuple[int, ...] = ()
    rule: str = ""
    label: str = ""
    active: bool = True
    body: bytes = b""


class IsapiAlarm(ct.Structure):
    """NET_DVR_ALARM_ISAPI_INFO, excluding pointed-to images."""

    _fields_ = [
        ("data", ct.c_void_p),
        ("length", ct.c_uint32),
        ("format", ct.c_ubyte),
        ("pictures", ct.c_ubyte),
        ("reserved", ct.c_ubyte * 2),
        ("images", ct.c_void_p),
        ("reserved1", ct.c_ubyte * 32),
    ]


def _device(header: bytes, start: int, extended: int | None = None) -> tuple[int, ...]:
    # NVR input takes precedence over the remote IPC's own channel.
    number = (
        int.from_bytes(header[extended : extended + 2], "little") if extended else 0
    )
    number = number or header[start + 147] or header[start + 146]
    return (number,) if number else ()


def _channels(command: int, data: int, length: int) -> tuple[int, ...] | None:
    """Return listed inputs, an empty tuple if unspecified, or None if invalid."""
    if command == COMM_ALARM_V40:
        # Linux LP64: aligned 128-byte union at 16, 8 bytes of time
        # difference fields, then pAlarmData at 152 in NET_DVR_ALARMINFO_V40.
        if length < 20:
            return ()
        count = ct.c_uint32.from_address(data + 16).value
        if not count:
            return ()
        if count > 512 or length != 160:
            return None
        address = ct.c_void_p.from_address(data + 152).value
        if not address or address < 4096 or address % 4:
            return None
        return tuple((ct.c_uint32 * count).from_address(address))

    # dwChannel[16] follows 4 outputs and 16 related channels. V30 uses
    # byte flags after 96 outputs and 64 related channels.
    offset, flags = (
        (88, ct.c_uint32 * 16) if command == COMM_ALARM else (168, ct.c_ubyte * 64)
    )
    if length < offset + ct.sizeof(flags):
        return ()
    return tuple(
        i for i, flag in enumerate(flags.from_address(data + offset), 1) if flag == 1
    )


def read_alarm(command: int, data: int, length: int) -> Alarm | None:
    """Decode fixed prefixes without retaining buffers, addresses or pictures."""
    if not data or not length:
        return None
    if command == COMM_ISAPI_ALARM:
        if length < ct.sizeof(IsapiAlarm):
            return None
        info = IsapiAlarm.from_address(data)
        if (
            not info.data
            or info.format not in (1, 2)
            or not 0 < info.length <= 1024 * 1024
        ):
            return None
        return Alarm(
            command, length, body=ct.string_at(info.data, info.length).rstrip(b"\0")
        )
    if command == COMM_VCA_ALARM:
        # SDK separation is preferred. Accept direct XML/JSON on older builds.
        if length <= 1024 * 1024 and ct.string_at(
            data, min(length, 64)
        ).lstrip().startswith((b"{", b"<")):
            return Alarm(command, length, body=ct.string_at(data, length).rstrip(b"\0"))
        return Alarm(command, length)
    if command in (COMM_ALARM, COMM_ALARM_V30, COMM_ALARM_V40):
        if length < 4:
            return None
        kind = ct.c_uint32.from_address(data).value
        channels = _channels(command, data, length) if kind in CHANNEL_TYPES else ()
        if channels is None:
            return Alarm(command, length, kind)
        if kind == 3:
            target = (
                ct.c_ubyte.from_address(data + 25).value
                if command == COMM_ALARM_V40 and length > 25
                else 0
            )
            label = MOTION_TARGETS.get(target, "motion")
            return Alarm(command, length, kind, channels, f"sdk_{label}", label)
        return Alarm(command, length, kind, channels, BASIC.get(kind, ""))

    if command == COMM_PEOPLE_DETECTION_UPLOAD:
        # Eight regions and 256 reserved bytes. Never interpret a short
        # packet as an empty room. Older headers use 52-byte regions.
        stride = {832: 52, 864: 56}.get(length)
        if not stride or ct.c_uint32.from_address(data).value not in (0, length):
            return Alarm(command, length)
        header = ct.string_at(data, 160 + 8 * stride)
        occupied = any(header[161::stride])
        return Alarm(
            command, length, None, _device(header, 12), "sdk_people", "person", occupied
        )
    if command == COMM_IPC_AUXALARM_RESULT and length >= 12:
        channel = ct.c_uint32.from_address(data + 4).value
        kind = ct.c_ubyte.from_address(data + 8).value
        return Alarm(
            command,
            length,
            kind,
            (channel,) if channel else (),
            AUXILIARY.get(kind, ""),
        )
    if command == COMM_ALARM_AUDIOEXCEPTION and length >= 158:
        header = ct.string_at(data, 158)
        kind = header[4]
        return Alarm(
            command, length, kind, _device(header, 8, 156), AUDIO.get(kind, "")
        )
    if command == COMM_ALARM_RULE and length >= 330:
        # 12 byte prefix, 132 byte rule, 24 byte target, 148 byte device.
        header = ct.string_at(data, 330)
        kind = int.from_bytes(header[14:16], "little")
        if not kind:
            legacy = int.from_bytes(header[48:52], "little")
            if legacy.bit_count() == 1:
                kind = legacy.bit_length()
        rule = RULES.get(kind)
        return Alarm(
            command,
            length,
            kind,
            _device(header, 168, 328),
            f"{rule}-{header[12]}" if rule else "",
        )
    if command in DEVICE_EVENTS:
        rule, start, extended = DEVICE_EVENTS[command]
        size = max(start + 148, extended + 2 if extended else 0)
        if length >= size:
            return Alarm(
                command,
                length,
                None,
                _device(ct.string_at(data, size), start, extended),
                rule,
            )
    return Alarm(command, length)
