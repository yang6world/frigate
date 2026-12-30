"""Bindings for the Linux amd64 and arm64 HCNetSDK libraries."""

import ctypes as ct
import hashlib
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .sdk_alarms import Alarm, read_alarm

logger = logging.getLogger(__name__)

# HCNetSDK.h uses 32-bit LONG and DWORD even on LP64.
_LONG = ct.c_int32
_DWORD = ct.c_uint32
_POINTER = ct.c_void_p
_Message = ct.CFUNCTYPE(ct.c_int, _LONG, _POINTER, _POINTER, _DWORD, _POINTER)

_ExceptionCallback = ct.CFUNCTYPE(None, _DWORD, _LONG, _LONG, _POINTER)
NET_SDK_INIT_CFG_THREAD_POOL = 6
EXCEPTION_EXCHANGE = 0x8000
EXCEPTION_AUDIOEXCHANGE = 0x8001
EXCEPTION_ALARM = 0x8002
EXCEPTION_RELOGIN_FAILED = 0x8044
EXCEPTION_ALARM_RECONNECT_CLOSED = 0x8046

NET_DVR_LOCAL_CFG_TYPE_GENERAL = 17


def _separate_pictures(sdk: ct.CDLL) -> None:
    """Request XML/JSON without binary attachments, preserving SDK defaults."""
    # NET_DVR_LOCAL_GENERAL_CFG.byAlarmJsonPictureSeparate is byte 3.
    settings = (ct.c_ubyte * 256)()
    try:
        if sdk.NET_DVR_GetSDKLocalCfg(
            NET_DVR_LOCAL_CFG_TYPE_GENERAL, ct.byref(settings)
        ):
            settings[3] = 1
            if sdk.NET_DVR_SetSDKLocalCfg(
                NET_DVR_LOCAL_CFG_TYPE_GENERAL, ct.byref(settings)
            ):
                return
    except (AttributeError, OSError):
        pass
    logger.debug("SDK alarm picture separation unavailable")


class Alarmer(ct.Structure):
    """NET_DVR_ALARMER prefix identifying the login that armed this device."""

    _fields_ = [
        ("user_id_valid", ct.c_ubyte),
        ("other_flags", ct.c_ubyte * 7),
        ("user_id", _LONG),
    ]


class ThreadPool(ct.Structure):
    """NET_DVR_INIT_CFG_Thread_Pool in HCNetSDK 6.1.11.30."""

    _fields_ = [("async_io_threads", _DWORD), ("reserved", ct.c_ubyte * 64)]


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


class SDKError(Exception):
    """Expose only the SDK operation and numeric error code."""

    def __init__(self, operation: str, code: int) -> None:
        self.code = code
        super().__init__(f"{operation} failed (SDK error {code})")


class Ability(ct.Structure):
    """NET_DVR_STD_ABILITY from HCNetSDK 6.1.11.30."""

    _fields_ = [
        ("condition", _POINTER),
        ("condition_size", _DWORD),
        ("output", _POINTER),
        ("output_size", _DWORD),
        ("status", _POINTER),
        ("status_size", _DWORD),
        ("returned", _DWORD),
        ("reserved", ct.c_ubyte * 32),
    ]


def _motion_enabled(sdk, session: int, channel: int) -> bool:
    """Read the channel's motion switch when the alarm XML omits motion."""
    # HCNetSDK 6.1.11.30 Linux: GET_PICCFG command, sizeof(PICCFG),
    # offsetof(struMotion.byEnableHandleMotion) for V40 and V30.
    for command, size, offset in ((6179, 77140, 41264), (1002, 7752, 6913)):
        config = ct.create_string_buffer(size)
        _DWORD.from_buffer(config).value = size
        returned = _DWORD()
        try:
            ok = sdk.NET_DVR_GetDVRConfig(
                session, command, channel, config, size, ct.byref(returned)
            )
        except (AttributeError, OSError):
            continue
        # H6c can report success for V40 without returning any data.
        if ok and offset < returned.value <= size:
            enabled = ct.c_ubyte.from_buffer(config, offset).value
            if enabled in (0, 1):
                return bool(enabled)
    return False


def capabilities(sdk, session: int, channel: int) -> set[str]:
    """Query alarm, smart and trigger XML on the existing login."""
    from .discovery import hik_capabilities

    result = set()
    request = f'<AlarmAbility version="2.0"><channelID>{channel}</channelID></AlarmAbility>'.encode()
    for code in (0x00A, 3500, 3501):
        output = ct.create_string_buffer(256 * 1024)
        try:
            if code == 0x00A:
                ok = sdk.NET_DVR_GetDeviceAbility(
                    session, code, request, len(request), output, len(output)
                )
            else:
                params = Ability(
                    None,
                    0,
                    ct.addressof(output),
                    len(output),
                )
                ok = sdk.NET_DVR_GetSTDAbility(session, code, ct.byref(params))
            if ok and output.value:
                result.update(hik_capabilities(output.value, channel))
        except (ValueError, AttributeError, OSError):
            continue
    if "motion" not in result and _motion_enabled(sdk, session, channel):
        result.add("motion")
    return result


def _credential(value: str, size: int) -> bytes:
    encoded = value.encode()
    if not encoded or len(encoded) >= size or b"\0" in encoded:
        raise ValueError("Invalid HCNetSDK login field length or embedded null")
    return encoded


def _check(sdk: ct.CDLL, operation: str, success: bool) -> None:
    if not success:
        raise SDKError(operation, sdk.NET_DVR_GetLastError())


@contextmanager
def initialize(
    sdk: ct.CDLL,
    receive: Callable[[int, Alarm], None],
    exception: Callable[[int, int], None],
) -> Iterator[None]:
    """Own the process-wide callbacks until every camera has logged out."""

    @_Message
    def on_alarm(command, alarmer, data, length, context):
        if alarmer:
            source = Alarmer.from_address(alarmer)
            if source.user_id_valid == 1:
                value = read_alarm(command, data, length)
                if value is not None:
                    receive(source.user_id, value)
        return 1

    @_ExceptionCallback
    def on_exception(kind, session, handle, context):
        exception(session, kind)

    pool = ThreadPool(async_io_threads=4)
    _check(
        sdk,
        "ThreadPool",
        sdk.NET_DVR_SetSDKInitCfg(NET_SDK_INIT_CFG_THREAD_POOL, ct.byref(pool)),
    )
    _check(sdk, "Init", sdk.NET_DVR_Init())
    try:
        _separate_pictures(sdk)
        _check(sdk, "SetConnectTime", sdk.NET_DVR_SetConnectTime(3000, 1))
        _check(sdk, "SetReconnect", sdk.NET_DVR_SetReconnect(5000, 1))
        _check(
            sdk, "SetCallback", sdk.NET_DVR_SetDVRMessageCallBack_V31(on_alarm, None)
        )
        _check(
            sdk,
            "SetExceptionCallback",
            sdk.NET_DVR_SetExceptionCallBack_V30(0, None, on_exception, None),
        )
        yield
    finally:
        sdk.NET_DVR_Cleanup()


@contextmanager
def login_device(
    sdk: ct.CDLL,
    host: str,
    port: int,
    user: str,
    password: str,
    *,
    local: bool = False,
) -> Iterator[int]:
    """Own one login without changing the global SDK state."""
    login = Login(
        host=_credential(host, 129),
        port=port,
        user=_credential(user, 64),
        password=_credential(password, 64),
    )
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
    _check(sdk, "Login", session >= 0)
    try:
        yield session
    finally:
        sdk.NET_DVR_Logout(session)


@contextmanager
def arm_device(sdk: ct.CDLL, session: int, person: bool) -> Iterator[None]:
    """Arm only once the login has a registered callback destination."""
    setup = SetupAlarm(size=ct.sizeof(SetupAlarm), level=1, return_v40=person)
    handle = sdk.NET_DVR_SetupAlarmChan_V41(session, ct.byref(setup))
    _check(sdk, "SetupAlarmChan", handle >= 0)
    try:
        yield
    finally:
        sdk.NET_DVR_CloseAlarmChan_V30(handle)
