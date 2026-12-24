"""Exercise the SDK callback without a physical camera or native library."""

import ctypes as ct
import platform
import sys
import unittest
from unittest.mock import Mock, call

from frigate.camera_events import hcnetsdk as sdk
from frigate.camera_events.ezviz import LIB, decode_alarm


class TestSDK(unittest.TestCase):
    @unittest.skipUnless(
        sys.platform == "linux" and platform.machine() == "x86_64",
        "The supplied SDK requires Linux x86-64",
    )
    def test_packaged_library_without_camera(self):
        native = ct.CDLL(str(LIB))
        ct.CDLL(str(LIB.parent / "HCNetSDKCom" / "libHCAlarm.so"))
        callback = sdk._Message(lambda *args: 1)
        self.assertTrue(native.NET_DVR_Init())
        try:
            self.assertTrue(native.NET_DVR_SetConnectTime(3000, 1))
            self.assertTrue(native.NET_DVR_SetReconnect(5000, 1))
            self.assertTrue(native.NET_DVR_SetDVRMessageCallBack_V31(callback, None))
        finally:
            self.assertTrue(native.NET_DVR_Cleanup())

    def test_linux_amd64_layout(self):
        # Compared to clang -target x86_64-pc-linux-gnu record layouts.
        self.assertEqual(ct.sizeof(sdk.Login), 416)
        self.assertEqual(sdk.Login.port.offset, 130)
        self.assertEqual(sdk.Login.user.offset, 132)
        self.assertEqual(sdk.Login.password.offset, 196)
        self.assertEqual(ct.sizeof(sdk.SetupAlarm), 20)
        self.assertEqual(ct.sizeof(sdk.IsapiAlarm), 56)

    def test_local_login_and_control_only(self):
        native = Mock()
        native.NET_DVR_Login_V30.return_value = 3
        with sdk.listen(
            native, "door", 8000, "admin", "abc", None, local=True
        ) as session:
            self.assertEqual(session, 3)
            self.assertEqual(
                native.NET_DVR_Login_V30.call_args.args[:4],
                (b"door", 8000, b"EZ_LOCAL_USER", b"3cd24fb0d6963f7d"),
            )
        native.NET_DVR_Login_V40.assert_not_called()
        native.NET_DVR_SetupAlarmChan_V41.assert_not_called()
        native.NET_DVR_Logout.assert_called_once_with(3)

    def test_sdk_people_and_motion_are_distinct(self):
        payload = (ct.c_ubyte * 864)()
        address = ct.addressof(payload)
        payload[0] = 3
        for target in (0, 2, 1):
            payload[25] = target
            alarm = sdk.read_alarm(sdk.COMM_ALARM_V40, address, len(payload))
            self.assertEqual(
                decode_alarm(alarm)[1], "person" if target == 1 else "motion"
            )
        self.assertEqual(sdk.read_alarm(sdk.COMM_ALARM_V40, address, 25), 3)
        self.assertIsNone(
            sdk.read_alarm(sdk.COMM_PEOPLE_DETECTION_UPLOAD, address, len(payload))
        )
        payload[161] = 2
        self.assertEqual(
            sdk.read_alarm(sdk.COMM_PEOPLE_DETECTION_UPLOAD, address, len(payload)),
            "person",
        )
        self.assertEqual(
            decode_alarm(b'{"eventType":"humanDetection","eventState":"active"}'),
            ("humandetection", "person", True),
        )
        self.assertIsNone(decode_alarm(15))

    def test_callbacks_and_cleanup(self):
        native = Mock()
        native.NET_DVR_Login_V40.return_value = 0
        native.NET_DVR_SetupAlarmChan_V41.return_value = 7
        received = []
        with sdk.listen(native, "camera", 8000, "test", "fake", received.append):
            callback = native.NET_DVR_SetDVRMessageCallBack_V31.call_args.args[0]
            value = ct.c_uint32(3)
            for command in (sdk.COMM_ALARM, sdk.COMM_ALARM_V30, sdk.COMM_ALARM_V40):
                callback(command, None, ct.byref(value), 4, None)
            callback(sdk.COMM_ALARM, None, ct.byref(value), 2, None)
            callback(sdk.COMM_ALARM, None, None, 4, None)
            callback(0xFFFF, None, ct.byref(value), 4, None)
            value.value = 1
            callback(sdk.COMM_ALARM, None, ct.byref(value), 4, None)
        self.assertEqual(received, [3, 3, 3, 1])
        self.assertEqual(
            native.method_calls[-3:],
            [
                call.NET_DVR_CloseAlarmChan_V30(7),
                call.NET_DVR_Logout(0),
                call.NET_DVR_Cleanup(),
            ],
        )

    def test_isapi_copies_bytes(self):
        body = ct.create_string_buffer(b"<event/>")
        alarm = sdk.IsapiAlarm(data=ct.addressof(body), length=len(body), format=1)
        payload = sdk.read_alarm(
            sdk.COMM_ISAPI_ALARM, ct.addressof(alarm), ct.sizeof(alarm)
        )
        body.value = b"changed"
        self.assertEqual(payload, b"<event/>")
        alarm.length = 0xFFFFFFFF
        self.assertIsNone(
            sdk.read_alarm(sdk.COMM_ISAPI_ALARM, ct.addressof(alarm), ct.sizeof(alarm))
        )

    def test_failure_after_login(self):
        native = Mock()
        native.NET_DVR_Login_V40.return_value = 11
        native.NET_DVR_SetupAlarmChan_V41.return_value = -1
        native.NET_DVR_GetLastError.return_value = 23
        with (
            self.assertRaisesRegex(sdk.SDKError, "SDK error 23"),
            sdk.listen(native, "camera", 8000, "test", "fake", Mock()),
        ):
            self.fail("Unexpected successful arming")
        native.NET_DVR_CloseAlarmChan_V30.assert_not_called()
        native.NET_DVR_Logout.assert_called_once_with(11)
        native.NET_DVR_Cleanup.assert_called_once()

    def test_reject_long_password_before_login(self):
        native = Mock()
        with (
            self.assertRaises(ValueError),
            sdk.listen(native, "camera", 8000, "test", "a" * 64, Mock()),
        ):
            self.fail("Unexpected login")
        native.NET_DVR_Init.assert_not_called()
