"""Check the native SDK and simulate camera callbacks without a device."""

import ctypes as ct
import platform
import sys
import unittest
from contextlib import chdir
from unittest.mock import Mock, call

from frigate.camera_events import hcnetsdk as sdk
from frigate.camera_events import sdk_alarms as alarms
from frigate.camera_events.isapi import parse_alert
from frigate.camera_events.sdk_manager import sdk_path


class TestSDK(unittest.TestCase):
    def test_sdk_paths(self):
        for machine, arch in (
            ("x86_64", "amd64"),
            ("amd64", "amd64"),
            ("aarch64", "arm64"),
            ("arm64", "arm64"),
        ):
            self.assertEqual(sdk_path(machine).parent.name, arch)
        with self.assertRaises(RuntimeError):
            sdk_path("armv7l")

    @unittest.skipUnless(
        sys.platform == "linux" and platform.machine() in ("x86_64", "aarch64"),
        "HCNetSDK requires Linux amd64 or arm64",
    )
    def test_packaged_library_without_camera(self):
        library = sdk_path(platform.machine())
        self.enterContext(chdir(library.parent))
        native = ct.CDLL(str(library))
        for operation in (
            "GetLastError",
            "GetDeviceAbility",
            "GetDVRConfig",
            "GetSTDAbility",
            "Login_V30",
            "Login_V40",
            "Logout",
            "SetupAlarmChan_V41",
            "CloseAlarmChan_V30",
            "PTZControl_Other",
            "PTZControlWithSpeed_Other",
            "PTZPreset_Other",
            "PTZSelZoomIn_EX",
            "STDXMLConfig",
            "GetCurrentAudioCompress",
            "StartVoiceCom_MR_V30",
            "VoiceComSendData",
            "StopVoiceCom",
        ):
            self.assertTrue(callable(getattr(native, f"NET_DVR_{operation}")))
        with sdk.initialize(native, Mock(), Mock()):
            self.assertEqual(native.NET_DVR_GetSDKBuildVersion(), 0x06010B1E)
            for component in ("HCAlarm", "HCVoiceTalk", "HCPreview", "AudioIntercom"):
                ct.CDLL(str(library.parent / "HCNetSDKCom" / f"lib{component}.so"))

    def test_linux_64_bit_layout(self):
        self.assertEqual(ct.sizeof(sdk.ThreadPool), 68)
        self.assertEqual(sdk.Alarmer.user_id.offset, 8)
        # Both supported Linux architectures use the LP64 data model.
        self.assertEqual(ct.sizeof(sdk.Login), 416)
        self.assertEqual(sdk.Login.port.offset, 130)
        self.assertEqual(sdk.Login.user.offset, 132)
        self.assertEqual(sdk.Login.password.offset, 196)
        self.assertEqual(ct.sizeof(sdk.SetupAlarm), 20)
        self.assertEqual(ct.sizeof(alarms.IsapiAlarm), 56)

    def test_motion_discovery_from_picture_config(self):
        native = Mock()
        native.NET_DVR_GetDeviceAbility.return_value = 0
        native.NET_DVR_GetSTDAbility.return_value = 0

        def picture(session, command, channel, output, size, returned):
            self.assertEqual((session, channel), (4, 2))
            self.assertEqual(ct.c_uint32.from_buffer(output).value, size)
            if command == 6179:
                self.assertEqual(size, 77140)
                output[41264] = v40_enabled
                returned._obj.value = v40_length
            else:
                self.assertEqual((command, size), (1002, 7752))
                output[6913] = 1
                returned._obj.value = v30_length
            return 1

        native.NET_DVR_GetDVRConfig.side_effect = picture
        for v40_length, v40_enabled, v30_length, expected, calls in (
            (0, 0, 7752, {"motion"}, 2),  # H6c returns success but no V40 data.
            (77140, 1, 0, {"motion"}, 1),
            (77140, 0, 7752, set(), 1),
            (41264, 1, 6913, set(), 2),
        ):
            with self.subTest(v40_length=v40_length, enabled=v40_enabled):
                native.reset_mock()
                self.assertEqual(sdk.capabilities(native, 4, 2), expected)
                self.assertEqual(native.NET_DVR_GetDVRConfig.call_count, calls)

        def xml(session, code, request, length, output, size):
            output.value = b"<AlarmAbility><VMD>true</VMD></AlarmAbility>"
            return 1

        native.reset_mock()
        native.NET_DVR_GetDeviceAbility.side_effect = xml
        self.assertEqual(sdk.capabilities(native, 4, 2), {"motion"})
        native.NET_DVR_GetDVRConfig.assert_not_called()

    def test_local_login_and_control_only(self):
        native = Mock()
        native.NET_DVR_Login_V30.return_value = 3
        with sdk.login_device(
            native, "door", 8000, "admin", "abc", local=True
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
            alarm = sdk.read_alarm(alarms.COMM_ALARM_V40, address, len(payload))
            self.assertEqual(alarm.label, {0: "motion", 1: "person", 2: "car"}[target])
        self.assertEqual(sdk.read_alarm(alarms.COMM_ALARM_V40, address, 25).kind, 3)
        payload[0] = 0
        empty = sdk.read_alarm(
            alarms.COMM_PEOPLE_DETECTION_UPLOAD, address, len(payload)
        )
        self.assertEqual(
            (empty.rule, empty.label, empty.active), ("sdk_people", "person", False)
        )
        payload[161] = 2
        self.assertEqual(
            sdk.read_alarm(
                alarms.COMM_PEOPLE_DETECTION_UPLOAD, address, len(payload)
            ).label,
            "person",
        )
        self.assertEqual(
            parse_alert(b'{"eventType":"humanDetection","eventState":"active"}', 1),
            ("humandetection", "person", True),
        )
        payload[0] = 15
        smart = sdk.read_alarm(alarms.COMM_ALARM_V30, address, len(payload))
        self.assertEqual((smart.rule, smart.label), ("smartdetection", ""))

    def test_callbacks_and_cleanup(self):
        native = Mock()
        native.NET_DVR_Login_V40.return_value = 0
        native.NET_DVR_SetupAlarmChan_V41.return_value = 7
        received = []
        with (
            sdk.initialize(
                native, lambda user, data: received.append((user, data.kind)), Mock()
            ),
            sdk.login_device(native, "camera", 8000, "test", "fake") as session,
            sdk.arm_device(native, session, False),
        ):
            alarmer = sdk.Alarmer(user_id_valid=1, user_id=0)
            source = ct.byref(alarmer)
            callback = native.NET_DVR_SetDVRMessageCallBack_V31.call_args.args[0]
            value = ct.c_uint32(3)
            for command in (
                alarms.COMM_ALARM,
                alarms.COMM_ALARM_V30,
                alarms.COMM_ALARM_V40,
            ):
                callback(command, source, ct.byref(value), 4, None)
            callback(alarms.COMM_ALARM, source, ct.byref(value), 2, None)
            callback(alarms.COMM_ALARM, source, None, 4, None)
            callback(0xFFFF, None, ct.byref(value), 4, None)
            value.value = 1
            callback(alarms.COMM_ALARM, source, ct.byref(value), 4, None)
            alarmer.user_id_valid = 0
            callback(alarms.COMM_ALARM, source, ct.byref(value), 4, None)
            callback(alarms.COMM_ALARM, None, ct.byref(value), 4, None)
        self.assertEqual(received, [(0, 3), (0, 3), (0, 3), (0, 1)])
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
        alarm = alarms.IsapiAlarm(data=ct.addressof(body), length=len(body), format=1)
        payload = sdk.read_alarm(
            alarms.COMM_ISAPI_ALARM, ct.addressof(alarm), ct.sizeof(alarm)
        )
        body.value = b"changed"
        self.assertEqual(payload.body, b"<event/>")
        alarm.length = 0xFFFFFFFF
        self.assertIsNone(
            sdk.read_alarm(
                alarms.COMM_ISAPI_ALARM, ct.addressof(alarm), ct.sizeof(alarm)
            )
        )

    def test_failure_after_login(self):
        native = Mock()
        native.NET_DVR_Login_V40.return_value = 11
        native.NET_DVR_SetupAlarmChan_V41.return_value = -1
        native.NET_DVR_GetLastError.return_value = 23
        with (
            self.assertRaisesRegex(sdk.SDKError, "SDK error 23"),
            sdk.initialize(native, Mock(), Mock()),
            sdk.login_device(native, "camera", 8000, "test", "fake") as session,
            sdk.arm_device(native, session, True),
        ):
            self.fail("Unexpected successful arming")
        native.NET_DVR_CloseAlarmChan_V30.assert_not_called()
        native.NET_DVR_Logout.assert_called_once_with(11)
        native.NET_DVR_Cleanup.assert_called_once()

    def test_reject_long_password_before_login(self):
        native = Mock()
        with (
            self.assertRaises(ValueError),
            sdk.login_device(native, "camera", 8000, "test", "a" * 64),
        ):
            self.fail("Unexpected login")
        native.NET_DVR_Init.assert_not_called()
