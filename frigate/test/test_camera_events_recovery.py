"""Exercise provider recovery and diagnostic capture without physical cameras."""

import json
import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from frigate.camera_events.debug import Diagnostics, sanitize
from frigate.camera_events.inputs import NetworkInputs, Report
from frigate.camera_events.isapi import alerts
from frigate.camera_events.sdk_alarms import COMM_ALARM, Alarm
from frigate.camera_events.sdk_worker import Channel, Device
from frigate.test import test_camera_events as lifecycle


class TestRecovery(unittest.TestCase):
    build = lifecycle.TestLifecycle.build
    send = lifecycle.TestLifecycle.send
    published = lifecycle.TestLifecycle.published

    def test_isapi_sparse_human_reports_keep_one_event(self):
        self.build()
        # The camera reported human VMD 8.37 seconds apart, with a separate
        # video-loss recovery message between them. Only human VMD renews it.
        human = (
            b"<event><eventType>VMD</eventType><eventState>active</eventState>"
            b"<targetType>human</targetType></event>"
        )
        recovery = (
            b"<event><eventType>videoloss</eventType>"
            b"<eventState>inactive</eventState></event>"
        )
        for clock, body in ((100, human), (105, recovery), (108.37, human)):
            for item in alerts(body, 1):
                self.send(*item, clock=clock)
            self.assertEqual(self.published("door/person"), [1])
        self.send("vmd", "motion", True, 118)
        self.assertEqual(self.published("door/person"), [1])
        self.send("vmd", "motion", True, 119)
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertEqual(len(self.published("door/person/snapshot")), 1)

    def test_online_timeout_ignores_retained_replay(self):
        self.build(
            "{source: yi_mqtt, topic_prefix: room, motion_as_person: true, max_on_seconds: 15}"
        )
        self.send("yi", "motion", True, 100)
        self.send("yi", "motion", True, 109)
        self.send("unrelated", "", False, 115)
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertEqual(self.published("door/motion"), ["ON", "OFF"])
        self.events.reports.put(
            Report("door", "yi", "motion", True, clock=116, retained=True)
        )
        self.send("unrelated", "", False, 116)
        self.assertFalse(self.events.active)
        self.send("yi", "motion", True, 120)
        self.assertEqual(self.published("door/person"), [1, 0, 1])

    def test_reconnect_does_not_replay_an_expired_alarm(self):
        self.build()
        self.send("human", "person", True)
        self.publish.reset_mock()
        self.events.reports.put(Report("", "sync", "", None))
        self.send("__restore", "", None, 111)
        self.assertNotIn(1, self.published("door/person"))
        self.assertEqual(self.published("door/person")[-1], 0)

    def test_motion_does_not_rescan_a_frozen_frame(self):
        self.build()
        scans = self.events.scans
        with patch("frigate.camera_events.hybrid.Scanner") as worker:
            scan = scans.request("door", Mock(), 123, motion=True)
            self.assertIsNotNone(scan)
            scan.done.set()
            list(scans.ready(set()))
            scans.next_motion.clear()
            self.assertIsNone(scans.request("door", Mock(), 123, motion=True))
            self.assertIsNotNone(scans.request("door", Mock(), 124, motion=True))
            self.assertEqual(worker.return_value.requests.put_nowait.call_count, 2)

    def test_reconnect_with_overlapping_rules(self):
        self.build()
        self.send("human", "person", True)
        self.send("field", "person", True, 101)
        self.send("__lost", "", None, 103)
        self.send("__restore", "", None, 104)
        self.send("field", "person", True, 105)
        self.send("human", "", False, 106)
        self.assertEqual(len(self.published("events")), 1)
        self.assertEqual(len(self.published("door/person/snapshot")), 1)
        self.send("unused", "", False, 115)
        self.assertEqual(self.published("door/person")[-1], 0)
        self.assertEqual(
            [json.loads(x)["type"] for x in self.published("events")], ["new", "end"]
        )

    def test_mqtt_capture_and_reconnect(self):
        self.build(lifecycle.YI)
        self.events.debug.snapshot("door", "start")
        client = Mock()
        for _ in range(2):
            self.broker.connect(client)
            for suffix, body in [
                ("availability", b"online"),
                ("capabilities/state", b'{"protocol":1,"motion_events_write":true}'),
                ("motion_alert/state", b"ON"),
            ]:
                self.broker._receive(
                    client,
                    None,
                    SimpleNamespace(
                        topic="yi12cn/camera/" + suffix, payload=body, retain=True
                    ),
                )
            self.events.poll()
            self.broker.disconnect()
            self.events.poll()
        snap = self.events.debug.snapshot("door")
        self.assertEqual(len(snap["records"]), 6)
        self.assertEqual(snap["status"], "offline")
        self.assertEqual(len(self.published("events")), 1)

    def test_capture_limits(self):
        log = Diagnostics()
        log.record("door", "alarm", b"ON")
        self.assertFalse(log.snapshot("door")["records"])
        log.snapshot("door", "start")
        for i in range(75):
            log.record(
                "door", "alarm", json.dumps({"alarm": i, "password": "key"}).encode()
            )
        self.assertFalse(log.snapshot("other")["records"])
        state = log.snapshot("door")
        self.assertEqual(len(state["records"]), 50)
        self.assertEqual(json.loads(state["records"][0]["payload"])["alarm"], 74)
        self.assertNotIn("key", str(state))
        self.assertFalse(log.snapshot("door", "clear")["records"])
        log.record("door", "alarm", b"OFF")
        log.sessions["door"].expires = 0
        self.assertFalse(log.snapshot("door")["records"])
        self.assertNotIn("door", log.sessions)

    def test_redaction(self):
        xml = b'<Alarm><eventType>VMD</eventType><password>abc</password><SimpleItem Name="Password" Value="sensitive"/><ipAddress>127.0.0.1</ipAddress></Alarm>'
        cleaned = sanitize(xml)
        self.assertIn("VMD", cleaned)
        for value in ("abc", "sensitive", "127.0.0.1"):
            self.assertNotIn(value, cleaned)
        self.assertNotIn("private", sanitize(b"<bad>private"))
        self.assertNotIn(
            "private", sanitize(b'{"url":"rtsp://private", "eventType":"VMD"}')
        )


class TestStreams(unittest.IsolatedAsyncioTestCase):
    async def test_provider_interrupt(self):
        network = NetworkInputs(Mock(), queue.SimpleQueue(), {})
        calls = []

        async def stream(settings, *, ready, capture):
            calls.append(1)
            ready()
            capture("ISAPI", b'{"eventType":"VMD"}')
            if len(calls) == 1:
                raise ConnectionResetError()
            yield "vmd", "motion", True
            network.closing.set()

        network.debug.snapshot("door", "start")
        with (
            patch("frigate.camera_events.inputs.isapi.stream", stream),
            patch("frigate.camera_events.inputs.asyncio.sleep"),
        ):
            await network._listen("door", SimpleNamespace(source="hikvision"))
        self.assertEqual(
            [network.reports.get_nowait().rule for _ in range(3)],
            ["__lost", "__restore", "vmd"],
        )
        self.assertEqual(len(network.debug.snapshot("door")["records"]), 2)

    async def test_sdk_diagnostic_command_is_local(self):
        emit = Mock()
        channel = Channel(
            "door",
            Device("cam", 8000, "test", "dummy", False, True, True, "ffmpeg"),
            emit,
        )
        channel.command(b"capture 600")
        channel.alarm(Alarm(COMM_ALARM, 4, 3, (), "sdk_motion", "motion"))
        self.assertEqual([c.args[1] for c in emit.call_args_list], ["raw", "alarm"])
        channel.command(b"capture 0")
        channel.alarm(Alarm(COMM_ALARM, 4, 3, (), "sdk_motion", "motion"))
        self.assertEqual(emit.call_count, 3)
        self.assertTrue(channel.commands.empty())
