"""Bindings for the supplied Linux x86-64 HCNetSDK."""

import ctypes as ct
import hashlib
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

# HCNetSDK.h uses 32-bit LONG and DWORD even on LP64.
_LONG = ct.c_int32
_DWORD = ct.c_uint32
_POINTER = ct.c_void_p
_Message = ct.CFUNCTYPE(ct.c_int, _LONG, _POINTER, _POINTER, _DWORD, _POINTER)

COMM_ALARM = 0x1100
COMM_ALARM_V30 = 0x4000
COMM_ALARM_V40 = 0x4007
COMM_ISAPI_ALARM = 0x6009
COMM_PEOPLE_DETECTION_UPLOAD = 0x4014


class Login(ct.Structure):
    """NET_DVR_USER_LOGIN_INFO for synchronous private protocol login."""

    _fields_ = [
        ("host", ct.c_char * 129),
        ("transport", ct.c_ubyte),
        ("port", ct.c_uint16),
        ("user", ct.c_char * 64),
        ("password", ct.c_char * 64),
        ("callback", _POINTER),
        ("user_data", _POINTER),
        ("async_login", ct.c_int),
        ("options", ct.c_ubyte * 128),
    ]


class SetupAlarm(ct.Structure):
    """NET_DVR_SETUPALARM_PARAM with default options."""

    _fields_ = [
        ("size", _DWORD),
        ("level", ct.c_ubyte),
        ("info_type", ct.c_ubyte),
        ("return_v40", ct.c_ubyte),
        ("options", ct.c_ubyte * 13),
    ]


class IsapiAlarm(ct.Structure):
    """NET_DVR_ALARM_ISAPI_INFO, excluding pointed-to images."""

    _fields_ = [
        ("data", _POINTER),
        ("length", _DWORD),
        ("format", ct.c_ubyte),
        ("pictures", ct.c_ubyte),
        ("reserved", ct.c_ubyte * 2),
        ("images", _POINTER),
        ("reserved1", ct.c_ubyte * 32),
    ]


class SDKError(Exception):
    """Expose only the SDK operation and numeric error code."""

    def __init__(self, operation: str, code: int) -> None:
        self.code = code
        super().__init__(f"{operation} failed (SDK error {code})")


def read_alarm(command: int, data: int, length: int) -> int | bytes | str | None:
    """Copy an alarm type or ISAPI payload before the native callback returns."""
    if not data:
        return None
    if command in (COMM_ALARM, COMM_ALARM_V30, COMM_ALARM_V40):
        if length >= ct.sizeof(_DWORD):
            kind = _DWORD.from_address(data).value
            # Linux amd64 NET_DVR_ALARMINFO_V40, struAlarmChannel.byTarget.
            if (
                command == COMM_ALARM_V40
                and kind == 3
                and length > 25
                and ct.c_ubyte.from_address(data + 25).value == 1
            ):
                return "person"
            return kind
    elif command == COMM_PEOPLE_DETECTION_UPLOAD:
        # NET_DVR_PEOPLE_DETECTION_RESULT contains eight 56-byte regions.
        # Only the byNumber field represents actual people in that region.
        if length >= 160 + 8 * 56 and any(
            ct.c_ubyte.from_address(data + 161 + index * 56).value for index in range(8)
        ):
            return "person"
    elif command == COMM_ISAPI_ALARM and length >= ct.sizeof(IsapiAlarm):
        alarm = IsapiAlarm.from_address(data)
        if alarm.data and alarm.format in (1, 2) and 0 < alarm.length <= 1024 * 1024:
            return ct.string_at(alarm.data, alarm.length).rstrip(b"\0")
    return None


def _credential(value: str, size: int) -> bytes:
    encoded = value.encode()
    if not encoded or len(encoded) >= size or b"\0" in encoded:
        raise ValueError("Invalid HCNetSDK login field length or embedded null")
    return encoded


@contextmanager
def listen(
    sdk: ct.CDLL,
    host: str,
    port: int,
    user: str,
    password: str,
    receive: Callable[[int | bytes | str], None] | None,
    *,
    local: bool = False,
    person: bool = False,
) -> Iterator[int]:
    """Arm a single device in a worker owning the SDK's process-wide callback."""
    login = Login(
        host=_credential(host, 129),
        port=port,
        user=_credential(user, 64),
        password=_credential(password, 64),
    )

    @_Message
    def on_alarm(command, alarmer, data, length, context):
        value = read_alarm(command, data, length)
        if value is not None and receive is not None:
            receive(value)
        return 1

    def check(operation: str, success: bool) -> None:
        if not success:
            raise SDKError(operation, sdk.NET_DVR_GetLastError())

    # Keep on_alarm alive through CloseAlarmChan, Logout and Cleanup.
    with ExitStack() as cleanup:
        check("Init", sdk.NET_DVR_Init())
        cleanup.callback(sdk.NET_DVR_Cleanup)
        check("SetConnectTime", sdk.NET_DVR_SetConnectTime(3000, 1))
        check("SetReconnect", sdk.NET_DVR_SetReconnect(5000, 1))
        check("SetCallback", sdk.NET_DVR_SetDVRMessageCallBack_V31(on_alarm, None))
        # NET_DVR_DEVICEINFO_V40 is output only, 344 bytes in this SDK.
        device_info = (_DWORD * 86)()
        if local:
            # EZVIZ LAN protocol uses the middle 16 hex digits of the
            # verification code digest. Never retry with a different identity.
            secret = hashlib.md5(login.password).hexdigest()[8:24].encode()
            session = sdk.NET_DVR_Login_V30(
                login.host, port, b"EZ_LOCAL_USER", secret, ct.byref(device_info)
            )
        else:
            session = sdk.NET_DVR_Login_V40(ct.byref(login), ct.byref(device_info))
        check("Login", session >= 0)
        cleanup.callback(sdk.NET_DVR_Logout, session)
        if receive is not None:
            setup = SetupAlarm(size=ct.sizeof(SetupAlarm), level=1, return_v40=person)
            handle = sdk.NET_DVR_SetupAlarmChan_V41(session, ct.byref(setup))
            check("SetupAlarmChan", handle >= 0)
            cleanup.callback(sdk.NET_DVR_CloseAlarmChan_V30, handle)
        yield session
