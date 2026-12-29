"""Check native notifications, independent end signals and SDK capture."""

import base64
import ctypes as ct
import json
import unittest
from unittest.mock import Mock, call, patch

from frigate.camera_events import sdk_alarms as sdk
from frigate.camera_events.debug import sanitize
from frigate.camera_events.discovery import keys
from frigate.camera_events.inputs import Report
from frigate.camera_events.sdk_worker import Channel, Device
from frigate.test import test_camera_events as lifecycle


def decode(command, data):
    return sdk.read_alarm(command, ct.addressof(data), ct.sizeof(data))


def message(kind="VMD", state="inactive", **fields):
    body = json.dumps({"eventType": kind, "eventState": state, **fields}).encode()
    return decode(sdk.COMM_VCA_ALARM, ct.create_string_buffer(body))


def motion(target=0):
    data = (ct.c_ubyte * 160)()
    data[0] = 3
    data[25] = target
    return decode(sdk.COMM_ALARM_V40, data)


class TestNativeAlarms(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.emit = Mock()
        device = Device("cam", 8000, "test", "dummy", False, True, True, "ffmpeg")
        self.channel = Channel("door", device, self.emit)
        self.addCleanup(self.channel.close)
        self.channel.loop = Mock()
        self.channel.loop.time.return_value = 10.0

    def test_basic_and_auxiliary(self):
        for kind, rule in [
            (2, "videoloss"),
            (6, "tamperdetection"),
            (15, "smartdetection"),
        ]:
            value = decode(sdk.COMM_ALARM, ct.c_uint32(kind))
            self.assertEqual((value.rule, value.label), (rule, ""))
        data = (ct.c_ubyte * 220)()
        data[4] = 1
        data[8] = 1
        self.channel.alarm(decode(sdk.COMM_IPC_AUXALARM_RESULT, data))
        self.emit.assert_called_once_with("door", "alarm", "pir", "", True)
        data[4] = 2
        data[154] = 1
        self.channel.alarm(decode(sdk.COMM_ALARM_AUDIOEXCEPTION, data))
        self.emit.assert_called_with("door", "alarm", "audiosurge", "", True)

    def test_channel_masks_and_pointer_copy(self):
        for code, offset in [(sdk.COMM_ALARM, 92), (sdk.COMM_ALARM_V30, 169)]:
            data = (ct.c_ubyte * 268)()
            data[0], data[offset] = 3, 1
            self.channel.alarm(decode(code, data))
        data = (ct.c_ubyte * 160)()
        data[0], data[16] = 3, 2
        inputs = (ct.c_uint32 * 2)(2, 4)
        ct.c_void_p.from_buffer(data, 152).value = ct.addressof(inputs)
        alarm = decode(sdk.COMM_ALARM_V40, data)
        inputs[0] = 1
        self.assertEqual(alarm.channels, (2, 4))
        self.channel.alarm(alarm)
        ct.c_void_p.from_buffer(data, 152).value = None
        self.channel.alarm(decode(sdk.COMM_ALARM_V40, data))
        self.emit.assert_not_called()

    def test_rule_variants_and_channel_precedence(self):
        data = (ct.c_ubyte * 352)()
        data[12], data[14], data[48] = 2, 1, 8
        data[314], data[315] = 1, 2
        value = decode(sdk.COMM_ALARM_RULE, data)
        self.assertEqual(value.rule, "linedetection-2")
        self.channel.alarm(value)
        self.emit.assert_not_called()
        data[14], data[328] = 0, 1
        self.channel.alarm(decode(sdk.COMM_ALARM_RULE, data))
        self.emit.assert_called_once_with("door", "alarm", "fielddetection-2", "", True)
        data[48] = 3
        self.assertFalse(decode(sdk.COMM_ALARM_RULE, data).rule)

    def test_empty_people_report_requires_complete_frame(self):
        for stride in (52, 56):
            size = 160 + 8 * stride + 256
            data = (ct.c_ubyte * size)()
            ct.c_uint32.from_buffer(data).value = size
            for n in range(8):
                data[161 + n * stride] = 4
                self.assertTrue(decode(sdk.COMM_PEOPLE_DETECTION_UPLOAD, data).active)
                data[161 + n * stride] = 0
            self.assertFalse(decode(sdk.COMM_PEOPLE_DETECTION_UPLOAD, data).active)
            self.assertFalse(
                sdk.read_alarm(
                    sdk.COMM_PEOPLE_DETECTION_UPLOAD, ct.addressof(data), size - 1
                ).rule
            )

    def test_metadata_only_for_unknown_commands(self):
        alarm = decode(0x7FFF, ct.create_string_buffer(b"secret binary sample"))
        self.channel.alarm(alarm)
        self.emit.assert_not_called()
        self.channel.command(b"capture 600")
        self.channel.alarm(alarm)
        self.emit.assert_called_once()
        name, category, body = self.emit.call_args.args
        self.assertEqual((name, category), ("door", "raw"))
        record = sanitize(base64.b64decode(body))
        self.assertEqual(json.loads(record)["command"], "0x7FFF")
        self.assertNotIn("secret", record)

    def test_repeated_motion_never_schedules_an_inferred_end(self):
        for now in (1, 2, 3, 4, 9, 10, 11):
            self.channel.loop.time.return_value = now
            self.channel.alarm(motion(1))
        self.channel.loop.call_later.assert_not_called()
        self.assertEqual(self.emit.call_count, 7)
        self.channel.close()
        self.assertEqual(self.emit.call_count, 7)

    def test_generic_end_only_clears_reported_motion_targets(self):
        self.channel.alarm(motion(3))
        self.channel.alarm(motion(1))
        self.channel.alarm(message(targetType="unknown"))
        self.channel.alarm(message(channelID=2))
        self.assertEqual(set(self.channel.motion), {"animal", "person"})
        self.emit.reset_mock()
        self.channel.alarm(message())
        self.emit.assert_has_calls(
            [
                call("door", "alarm", "sdk_animal", "animal", False),
                call("door", "alarm", "sdk_person", "person", False),
            ],
            any_order=True,
        )
        self.assertFalse(self.channel.motion)

    def test_explicit_target_end_and_malformed_input(self):
        self.channel.alarm(motion(1))
        self.channel.alarm(motion(2))
        self.channel.alarm(message(state="stop", targetType="human"))
        self.assertEqual(set(self.channel.motion), {"car"})
        self.emit.assert_called_with("door", "alarm", "sdk_person", "person", False)
        self.emit.reset_mock()
        for body in (b'{"eventType":"VMD"}', b"{", b"<bad>", b"jpeg", b""):
            self.channel.alarm(
                decode(sdk.COMM_VCA_ALARM, ct.create_string_buffer(body))
            )
        self.emit.assert_not_called()
        self.channel.alarm(message("videoloss", "on"))
        self.channel.alarm(message("videoloss", "cleared"))
        self.assertEqual(
            self.emit.call_args_list,
            [
                call("door", "alarm", "videoloss", "", True),
                call("door", "alarm", "videoloss", "", False),
            ],
        )


class TestSdkLifecycle(unittest.IsolatedAsyncioTestCase):
    build = lifecycle.TestLifecycle.build
    published = lifecycle.TestLifecycle.published

    async def asyncSetUp(self):
        self.build("""{mode: camera, source: hcnetsdk, host: door, password: test, timeout: 120,
        bindings: [{event: sdk_person, label: person}, {event: linedetection, label: person}]}""")
        device = Device("cam", 8000, "test", "dummy", False, True, True, "ffmpeg")

        def deliver(name, category, *event):
            self.assertEqual(category, "alarm")
            self.events.network._report(name, *event)
            self.events.poll()

        self.channel = Channel("door", device, deliver)
        self.addCleanup(self.channel.close)

    def test_timeout_runs_from_last_binary_report(self):
        def deliver(name, category, *event):
            self.events.reports.put(Report(name, *event, clock=clock))

        self.channel.emit = deliver
        with patch("frigate.camera_events.runtime.time.monotonic") as now:
            for clock in (100, 101, 102, 103, 108):
                now.return_value = clock
                self.channel.alarm(motion(1))
                self.events.poll()
            # The configured 120 seconds start at the final report.
            now.return_value = 227
            self.events.poll()
            self.assertEqual(self.published("door/person"), [1])
            now.return_value = 228
            self.events.poll()
            self.assertEqual(self.published("door/person"), [1, 0])

    def test_count_does_not_close_motion_or_duplicate_person(self):
        data = (ct.c_ubyte * 864)()
        data[161] = 1
        self.channel.alarm(decode(sdk.COMM_PEOPLE_DETECTION_UPLOAD, data))
        self.assertEqual(self.published("door/person"), [1])
        self.channel.alarm(motion(1))
        data[161] = 0
        self.channel.alarm(decode(sdk.COMM_PEOPLE_DETECTION_UPLOAD, data))
        self.assertEqual(self.published("door/person"), [1])
        self.channel.alarm(message())
        self.channel.alarm(message())
        self.assertEqual(self.published("door/person"), [1, 0])
        events = [json.loads(v) for v in self.published("events")]
        self.assertEqual([v["type"] for v in events], ["new", "end"])
        self.assertEqual(events[0]["after"]["id"], events[1]["after"]["id"])

    def test_people_clear_skips_long_timeout(self):
        data = (ct.c_ubyte * 864)()
        for number in (2, 1, 0, 0):
            data[161] = number
            self.channel.alarm(decode(sdk.COMM_PEOPLE_DETECTION_UPLOAD, data))
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertFalse(self.events.active)
        self.assertNotIn("sdk_motion_any", keys("sdk_people", "person"))
        self.assertIn("sdk_motion_any", keys("sdk_car", "car"))

    def test_rule_specific_clear(self):
        for number in (1, 2):
            self.channel.alarm(
                message("linedetection", "active", ruleID=number, targetType="human")
            )
        self.channel.alarm(message("linedetection", "inactive", ruleID=2))
        self.assertEqual(self.published("door/person"), [1])
        self.channel.alarm(message("linedetection", "end", ruleID=1))
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertIn(
            "linedetection:person", self.events.catalog.read("door")["observed"]
        )

    def test_unnumbered_clear_requires_unambiguous_rule(self):
        for number in (1, 2):
            self.channel.alarm(message("linedetection", "start", regionID=number))
        self.channel.alarm(message("linedetection"))
        self.assertEqual(self.published("door/person"), [1])
        self.channel.alarm(message("linedetection", ruleID=2))
        self.assertEqual(self.published("door/person"), [1])
        self.channel.alarm(message("linedetection"))
        self.assertEqual(self.published("door/person"), [1, 0])

    def test_binary_rule_ends_from_matching_xml(self):
        data = (ct.c_ubyte * 352)()
        data[12], data[14] = 2, 1
        self.channel.alarm(decode(sdk.COMM_ALARM_RULE, data))
        self.assertEqual(self.published("door/person"), [1])
        xml = ct.create_string_buffer(
            b"<alert><eventType>linedetection</eventType><ruleID>2</ruleID>"
            b"<eventState>inactive</eventState></alert>"
        )
        packet = sdk.IsapiAlarm(data=ct.addressof(xml), length=len(xml), format=1)
        self.channel.alarm(decode(sdk.COMM_ISAPI_ALARM, packet))
        self.assertEqual(self.published("door/person"), [1, 0])
