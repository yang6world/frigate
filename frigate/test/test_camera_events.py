"""Integration tests for camera source selection and alarm lifecycle."""

import json
import tempfile
import threading
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from peewee import SqliteDatabase
from pydantic import ValidationError

from frigate.camera.activity_manager import CameraActivityManager
from frigate.camera.state import CameraState
from frigate.camera_events.inputs import BrokerInputs, Report
from frigate.camera_events.runtime import CameraEvents
from frigate.comms.dispatcher import Dispatcher
from frigate.comms.ws import _check_ws_authorization
from frigate.config import FrigateConfig
from frigate.config.camera.camera_events import CameraEventsConfig
from frigate.events.maintainer import EventProcessor
from frigate.models import Event
from frigate.review.maintainer import ReviewSegmentMaintainer
from frigate.track.object_processing import TrackedObjectProcessor
from frigate.util.file import get_event_snapshot_bytes, get_event_thumbnail_bytes


def config_for(source, mqtt=False):
    return FrigateConfig.parse_yaml(f"""
mqtt:
  enabled: {mqtt}
  host: localhost
detect:
  enabled: true
  width: 640
  height: 360
record:
  enabled: true
cameras:
  door:
    ffmpeg:
      inputs:
        - path: rtsp://example.invalid/live
          roles: [detect, record]
    camera_events: {source}
  native:
    ffmpeg:
      inputs:
        - path: rtsp://example.invalid/live
          roles: [detect, record]
""")


HIK = "{source: hikvision, host: door, password: example, person: true}"
YI = "{source: yi_mqtt, topic_prefix: yi12cn/camera}"


class TestSelection(unittest.TestCase):
    def test_one_source_per_camera(self):
        config = config_for(HIK)
        native, door = config.cameras["native"], config.cameras["door"]
        self.assertTrue(native.detect.enabled)
        self.assertTrue(native.motion.enabled)
        self.assertTrue(door.detect.enabled)
        self.assertFalse(door.motion.enabled)
        self.assertEqual(door.record.alerts.retain.mode, "all")
        self.assertEqual(door.record.detections.retain.mode, "all")
        self.assertEqual(native.record.alerts.retain.mode, "motion")
        self.assertEqual(
            door.record.alerts.retain.days, native.record.alerts.retain.days
        )
        self.assertNotIn("example", repr(door.camera_events))

    def test_camera_scoped_talk_and_direct_ptz(self):
        for camera, allowed in (("door", True), ("native", False)):
            self.assertEqual(
                _check_ws_authorization(
                    camera + "/sdk_talk",
                    "custom",
                    ",",
                    {"custom": ["door"]},
                    {"door", "native"},
                ),
                allowed,
            )
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.config = config_for(
            "{mode: model, source: hcnetsdk, host: door, password: example, ptz: true}"
        )
        dispatcher.native_ptz = {"door": Mock()}
        dispatcher.onvif = Mock()
        with patch("frigate.comms.dispatcher.asyncio.run_coroutine_threadsafe") as run:
            dispatcher._on_ptz_command("door", b"MOVE_LEFT")
        dispatch = dispatcher.native_ptz["door"].dispatch
        dispatch.assert_called_once_with("move_left")
        run.assert_called_once_with(dispatch.return_value, dispatcher.onvif.loop)
        dispatcher.onvif.handle_command.assert_not_called()

    def test_removed_sdk_options_are_rejected(self):
        for option in (
            {"source": "ezviz"},
            {"ezviz_local": True},
            {"ezviz_talk": True},
            {"ezviz_ptz": True},
        ):
            with self.subTest(option=option), self.assertRaises(ValidationError):
                CameraEventsConfig(
                    mode="model", host="cam", password="example", **option
                )

    def test_invalid_settings(self):
        for settings in (
            {"source": "yi_mqtt", "topic_prefix": "a/#"},
            {"source": "yi_mqtt", "topic_prefix": "a", "person": True},
            {
                "source": "hcnetsdk",
                "host": "cam",
                "password": "example",
                "person": True,
                "motion_as_person": True,
            },
            {
                "source": "hcnetsdk",
                "host": "cam",
                "password": "example",
                "motion": False,
                "motion_as_person": True,
            },
            {
                "source": "hikvision",
                "host": "cam",
                "password": "example",
                "motion_as_person": True,
            },
            {"source": "yi_mqtt", "topic_prefix": "a", "talk": True},
            {"source": "frigate", "ptz": True},
            {"source": "frigate", "talk": True, "host": "cam", "password": "test"},
            {"source": "onvif", "sdk_local": True, "host": "cam", "password": "test"},
            {"source": "hikvision", "host": "cam"},
            {
                "source": "hikvision",
                "host": "cam",
                "password": "example",
                "motion": False,
            },
            {"source": "hikvision", "host": "http://cam", "password": "example"},
        ):
            with self.assertRaises(ValidationError):
                CameraEventsConfig(**settings)
        with self.assertRaisesRegex(ValidationError, "require MQTT"):
            config_for(YI)

    def test_sdk_controls_with_native_detection(self):
        for key in ("talk", "ptz"):
            config = config_for(
                "{mode: model, source: hcnetsdk, host: door, password: example, "
                + key
                + ": true}"
            )
            camera = config.cameras["door"]
            self.assertTrue(camera.detect.enabled)
            self.assertTrue(camera.motion.enabled)
            self.assertTrue(camera.camera_events.sdk_enabled)
            self.assertFalse(camera.camera_events.external)

    def test_runtime_switch_cannot_start_local_detection(self):
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.config = config_for(HIK)
        dispatcher.publish = Mock()
        dispatcher._runtime_state = Mock()
        dispatcher.config_updater = Mock()
        dispatcher._runtime_state.load.return_value = {"door": {"detect": False}}
        dispatcher.reapply_runtime_state_to_config()
        self.assertFalse(dispatcher.config.cameras["door"].detect.enabled)
        dispatcher._on_motion_command("door", "ON")
        dispatcher._on_detect_command("door", "ON")
        camera = dispatcher.config.cameras["door"]
        self.assertTrue(camera.detect.enabled)
        self.assertFalse(camera.motion.enabled)
        dispatcher._runtime_state.set.assert_called_once_with("door", "detect", True)
        dispatcher.publish.assert_called_with("door/detect/state", "ON", retain=True)


class TestLifecycle(unittest.TestCase):
    def build(self, source=HIK):
        self.config = config_for(source, mqtt=True)
        self.broker = BrokerInputs(self.config)
        self.publish = Mock()
        self.processor = TrackedObjectProcessor.__new__(TrackedObjectProcessor)
        processor = self.processor
        processor.config = self.config
        processor.camera_states = {}
        processor.camera_states_lock = threading.Lock()
        processor.camera_activity = {}
        processor.ongoing_manual_events = {}
        processor.event_sender = Mock()
        processor.detection_publisher = Mock()
        processor.dispatcher = SimpleNamespace(
            comms=[SimpleNamespace(camera_inputs=self.broker)], publish=self.publish
        )
        processor.requestor = Mock()
        processor.frame_manager = Mock()
        processor.ptz_autotracker_thread = Mock()
        with patch("frigate.camera.activity_manager.CameraConfigUpdateSubscriber"):
            manager = CameraActivityManager(
                self.config, self.publish, lambda: self.config
            )
        manager.config_subscriber.check_for_updates.return_value = {}
        processor.requestor.send_data.side_effect = lambda _, data: (
            manager.update_activity(dict(data))
        )
        self.events = processor.camera_events = CameraEvents(processor)
        with patch("frigate.track.object_processing.CameraState") as create:
            state = create.return_value
            state.current_frame_time = 1
            state.save_manual_event_image.return_value = True
            state.get_current_frame.return_value = np.full((360, 640, 3), 120, np.uint8)
            state.callbacks = defaultdict(list)
            state.on.side_effect = lambda name, callback: state.callbacks[name].append(
                callback
            )
            processor.create_camera_state("door")

    def send(self, rule, label, active, clock=100):
        self.events.reports.put(Report("door", rule, label, active, clock=clock))
        with patch("frigate.camera_events.runtime.time.monotonic", return_value=clock):
            self.events.poll()

    def published(self, topic):
        return [c.args[1] for c in self.publish.call_args_list if c.args[0] == topic]

    def test_detection_switch(self):
        self.build()
        self.send("line", "person", True)
        self.send("vmd", "motion", True)
        camera = self.config.cameras["door"]
        camera.detect.enabled = False
        self.send("line", "person", True)
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertEqual(self.published("door/motion"), ["ON", "OFF"])
        self.assertFalse(self.processor.ongoing_manual_events)
        camera.camera_events._detect_changed = 102
        camera.detect.enabled = True
        self.send("line", "person", True, 101)
        self.assertEqual(len(self.published("door/person/snapshot")), 1)
        self.send("line", "person", True, 103)
        self.assertEqual(self.published("door/person"), [1, 0, 1])

    def test_api_accepts_disabled_detection(self):
        from frigate.api.event import create_event

        self.build()
        self.config.cameras["door"].detect.enabled = False
        request = Mock()
        request.app.frigate_config = self.config
        response = create_event(request, "door", "person")
        self.assertEqual(response.status_code, 200)
        request.app.event_metadata_updater.publish.assert_called_once()

    def test_api_person_snapshot(self):
        self.build()
        camera = self.config.cameras["door"]
        camera.detect.enabled = False
        camera.mqtt.height = 180
        payload = (
            100,
            "door",
            "person",
            "manual",
            True,
            None,
            None,
            5,
            "api",
            {},
            0,
            None,
        )
        topic = "door/person/snapshot"
        with tempfile.TemporaryDirectory() as directory:
            with patch("frigate.const.CLIPS_DIR", directory):
                path = Path(directory) / "door-manual-clean.webp"
                cv2.imwrite(str(path), np.full((360, 640, 3), 120, np.uint8))
                for enabled in (False, True):
                    camera.detect.enabled = enabled
                    self.processor.create_manual_event(payload)
                    image = self.published(topic)[-1]
                    self.publish.assert_called_with(topic, image, retain=True)
                    decoded = cv2.imdecode(np.frombuffer(image, np.uint8), 1)
                    self.assertEqual(decoded.shape[:2], (180, 320))
                self.assertEqual(self.processor.event_sender.publish.call_count, 2)
                camera.mqtt.required_zones = ["front"]
                self.processor.create_manual_event(payload)
                camera.mqtt.required_zones = []
                camera.mqtt.enabled = False
                self.processor.create_manual_event(payload)
                self.assertEqual(len(self.published(topic)), 2)

    def test_event_media_transition(self):
        for source in ("hikvision", "onvif", "hcnetsdk", "yi_mqtt"):
            with self.subTest(source=source):
                config = (
                    "{mode: camera, source: " + source + ", host: door, "
                    "password: example, bindings: [{event: motion, label: motion}]}"
                )
                self.build(YI if source == "yi_mqtt" else config)
                state = self.processor.camera_states["door"]
                state.current_frame_time = 42.5
                rule = "yi" if source == "yi_mqtt" else "motion"
                self.send(rule, "motion", True)
                self.send(rule, "motion", True, 101)
                state.current_frame_time = 43
                self.send(rule, "motion", False, 102)
                start, end = map(json.loads, self.published("events"))
                self.assertEqual((start["type"], end["type"]), ("new", "end"))
                self.assertIsNone(start["before"]["snapshot"])
                self.assertFalse(start["before"]["has_snapshot"])
                self.assertFalse(start["before"]["has_clip"])
                self.assertTrue(start["after"]["has_clip"])
                self.assertTrue(start["after"]["has_snapshot"])
                self.assertEqual(start["after"]["snapshot"], {"frame_time": 42.5})
                self.assertEqual(start["after"], end["before"])
                self.assertEqual(end["after"]["snapshot"], end["before"]["snapshot"])
                self.assertIsNotNone(end["after"]["end_time"])

    def test_person_and_motion_independent(self):
        self.build()
        self.send("line", "person", True)
        self.send("line", "person", True)
        self.send("field", "person", True)
        self.send("vmd", "motion", True)
        self.send("line", "", False)
        self.assertEqual(self.published("door/person"), [1])
        self.send("field", "", False)
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertEqual(self.published("door/person/active"), [1, 0])
        self.assertEqual(self.published("door/motion"), ["ON"])
        self.send("vmd", "", False)
        self.send("vmd", "", False)
        self.assertEqual(self.published("door/motion"), ["ON", "OFF"])
        self.assertEqual(len(self.published("door/person/snapshot")), 1)
        self.assertFalse(self.published("door/motion/snapshot"))
        events = [json.loads(v) for v in self.published("events")]
        self.assertEqual([v["type"] for v in events], ["new", "new", "end", "end"])
        self.assertEqual(events[0]["after"]["id"], events[2]["after"]["id"])
        self.assertIsNone(events[0]["after"]["score"])
        self.assertNotIn("box", events[0]["after"])
        self.assertEqual(events[0]["after"]["source"], "hikvision")
        self.assertFalse(self.processor.ongoing_manual_events)
        self.assertEqual(self.processor.event_sender.publish.call_count, 4)
        self.check_reviews()

    def check_reviews(self):
        messages = [
            (call.args[1], call.args[0])
            for call in self.processor.detection_publisher.publish.call_args_list
        ]
        maintainer = ReviewSegmentMaintainer.__new__(ReviewSegmentMaintainer)
        maintainer.config = self.config
        maintainer.config_subscriber = Mock()
        maintainer.config_subscriber.check_for_updates.return_value = {}
        maintainer.detection_subscriber = Mock()
        maintainer.detection_subscriber.check_for_update.side_effect = lambda timeout: (
            messages.pop(0)
        )
        maintainer.stop_event = Mock()
        maintainer.stop_event.is_set.side_effect = lambda: not messages
        maintainer.active_review_segments = {}
        maintainer.recent_classification_state_changes = {}
        maintainer.indefinite_events = {}
        maintainer.requestor = Mock()
        maintainer.review_publisher = Mock()
        maintainer.run()
        self.assertFalse(maintainer.indefinite_events["door"])
        maintainer.forcibly_end_segment("door")
        reviews = [
            c.args[0] for c in maintainer.review_publisher.publish.call_args_list
        ]
        self.assertEqual([r["type"] for r in reviews], ["new", "update", "end"])
        self.assertCountEqual(
            reviews[-1]["after"]["data"]["objects"], ["person", "motion"]
        )

        return reviews

    def test_retained_person_snapshot(self):
        self.build()
        mqtt = self.config.cameras["door"].mqtt
        mqtt.height = 180
        mqtt.quality = 55
        state = self.processor.camera_states["door"]
        frame = state.get_current_frame.return_value
        frame[:, :320] = (0, 0, 255)
        self.send("line", "person", True)
        state.get_current_frame.assert_called_once_with()
        self.assertIs(state.save_manual_event_image.call_args.args[0], frame)
        expected = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA)
        _, jpeg = cv2.imencode(".jpg", expected, [cv2.IMWRITE_JPEG_QUALITY, 55])
        self.publish.assert_any_call(
            "door/person/snapshot", jpeg.tobytes(), retain=True
        )
        self.send("line", "", False)
        self.send("sync", "", None)
        self.assertEqual(len(self.published("door/person/snapshot")), 1)

        mqtt.height = 0
        self.send("line", "person", True)
        images = self.published("door/person/snapshot")
        self.assertEqual(len(images), 2)
        self.assertEqual(
            cv2.imdecode(np.frombuffer(images[1], np.uint8), 1).shape, frame.shape
        )

    def test_person_snapshot_gates(self):
        for gate in ("global", "camera", "zones", "no_frame"):
            with self.subTest(gate=gate):
                self.build()
                mqtt = self.config.cameras["door"].mqtt
                if gate == "global":
                    self.config.mqtt.enabled = False
                elif gate == "camera":
                    mqtt.enabled = False
                elif gate == "zones":
                    mqtt.required_zones = ["front"]
                else:
                    self.processor.camera_states["door"].current_frame_time = 0
                self.send("line", "person", True)
                self.assertFalse(self.published("door/person/snapshot"))
                self.assertEqual(len(self.published("events")), 1)

    def test_snapshot_encoding_failure_keeps_person_event(self):
        self.build()
        with (
            patch(
                "frigate.camera_events.runtime.cv2.imencode", return_value=(False, None)
            ),
            self.assertLogs("frigate.camera_events.runtime", level="WARNING"),
        ):
            self.send("line", "person", True)
        self.assertFalse(self.published("door/person/snapshot"))
        self.assertEqual(self.published("door/person"), [1])
        self.assertTrue(
            json.loads(self.published("events")[0])["after"]["has_snapshot"]
        )

    def test_failed_snapshot_write_preserves_alarm_without_snapshot(self):
        self.build()
        self.processor.camera_states[
            "door"
        ].save_manual_event_image.return_value = False
        self.send("line", "person", True)
        self.assertFalse(self.published("door/person/snapshot"))
        self.assertFalse(
            json.loads(self.published("events")[0])["after"]["has_snapshot"]
        )
        data = self.processor.event_sender.publish.call_args.args[0][4]
        self.assertFalse(data["has_snapshot"])
        self.assertIsNone(data["path_data"])

    def test_full_snapshot_thumbnail_and_review(self):
        self.build("{source: yi_mqtt, topic_prefix: room, motion_as_person: true}")
        db = SqliteDatabase(":memory:")
        with (
            tempfile.TemporaryDirectory() as directory,
            db.bind_ctx([Event]),
            db.connection_context(),
            patch("frigate.camera.state.CLIPS_DIR", directory),
            patch("frigate.camera.state.THUMB_DIR", directory),
            patch("frigate.util.file.CLIPS_DIR", directory),
            patch("frigate.util.file.THUMB_DIR", directory),
            patch("frigate.camera_events.thumbnail.THUMB_DIR", directory),
            patch("frigate.review.maintainer.CLIPS_DIR", directory),
        ):
            # Old model columns are nullable in the migrated events database.
            columns = [
                name + (" TEXT PRIMARY KEY" if name == "id" else "")
                for name in Event._meta.fields
            ]
            db.execute_sql("CREATE TABLE event (" + ",".join(columns) + ")")
            state = self.processor.camera_states["door"]
            state.name = "door"
            state.save_manual_event_image.side_effect = lambda *args: (
                CameraState.save_manual_event_image(state, *args)
            )
            self.send("yi", "motion", True)
            self.send("yi", "motion", False)
            processor = EventProcessor.__new__(EventProcessor)
            for call in self.processor.event_sender.publish.call_args_list:
                _, kind, _, _, data, _ = call.args[0]
                processor.handle_external_detection(kind, data)
                event = Event.get_by_id(data["id"])
                self.assertEqual(event.end_time is None, kind == "start")
                self.assertTrue(event.has_snapshot)
                self.assertTrue(get_event_thumbnail_bytes(event))
                image, _ = get_event_snapshot_bytes(
                    event, ext="jpg", crop=True, bounding_box=True
                )
                decoded = cv2.imdecode(np.frombuffer(image, dtype=np.uint8), 1)
                self.assertEqual(decoded.shape, (360, 640, 3))
                self.assertLess(int(decoded.max()) - int(decoded.min()), 6)
            self.assertCountEqual(
                [e.label for e in Event.select()], ["motion", "person"]
            )
            reviews = self.check_reviews()
            self.assertTrue(Path(reviews[0]["after"]["thumb_path"]).is_file())
            self.assertCountEqual(
                reviews[-1]["after"]["data"]["detections"],
                [e.id for e in Event.select()],
            )

    def test_conversion_keeps_both_events_and_motion_state(self):
        for rule, config in (
            ("yi", "{source: yi_mqtt, topic_prefix: room, motion_as_person: true}"),
            (
                "sdk_motion",
                "{source: hcnetsdk, host: door, password: example, motion_as_person: true}",
            ),
        ):
            with self.subTest(rule=rule):
                self.build(config)
                self.send(rule, "motion", True)
                self.send(rule, "motion", True, 108)
                self.send("ignored", "", False, 111)
                self.assertEqual(len(self.events.active), 2)
                if rule == "yi":
                    self.send(rule, "motion", None, 200)
                    self.send(rule, "motion", True, 203)
                    self.send(rule, "motion", False, 204)
                else:
                    self.send("ignored", "", False, 118)
                self.assertFalse(self.events.active)
                self.assertEqual(self.published("door/motion"), ["ON", "OFF"])
                self.assertEqual(self.published("door/person"), [1, 0])
                self.assertEqual(len(self.published("door/person/snapshot")), 1)
                entries = [json.loads(m)["after"] for m in self.published("events")]
                self.assertEqual(
                    [e["label"] for e in entries], ["motion", "person"] * 2
                )
                self.assertNotEqual(entries[0]["id"], entries[1]["id"])
                self.assertEqual(set(entries[0]), set(entries[1]))
                self.assertIsNone(entries[1]["sub_label"])
                self.assertNotIn("derived_from", entries[1])
                starts = self.processor.event_sender.publish.call_args_list[:2]
                self.assertEqual(
                    starts[0].args[0][4]["type"], starts[1].args[0][4]["type"]
                )
                self.assertEqual(
                    self.processor.camera_states[
                        "door"
                    ].save_manual_event_image.call_count,
                    2,
                )
                self.check_reviews()

    def test_explicit_sdk_human(self):
        self.build(
            "{source: hcnetsdk, host: camera, password: example, person: true, motion: false}"
        )
        self.send("sdk_motion", "motion", True)
        self.assertFalse(self.events.active)
        self.send("sdk_person", "person", True)
        self.assertEqual(self.published("door/person"), [1])
        self.assertFalse(self.published("door/motion"))
        self.assertEqual(len(self.published("door/person/snapshot")), 1)
        self.send("ignored", "", False, 110)
        self.assertEqual(self.published("door/person"), [1, 0])

    def test_alarm_timeout_and_disable(self):
        self.build("{source: hcnetsdk, host: camera, password: example}")
        self.send("sdk", "person", True)
        self.assertFalse(self.events.active)
        self.send("sdk", "motion", True)
        self.send("sdk", "motion", True, 105)
        self.send("ignored", "", False, 111)
        self.assertEqual(len(self.events.active), 1)
        self.send("ignored", "", False, 115)
        self.assertFalse(self.events.active)
        self.send("sdk", "motion", True, 120)
        self.config.cameras["door"].enabled = False
        self.events.poll()
        self.assertFalse(self.events.active)

    def test_yi_on_off_and_reconnect(self):
        self.build(YI)
        client = Mock()

        def send(suffix, payload):
            msg = SimpleNamespace(topic="yi12cn/camera/" + suffix, payload=payload)
            self.broker._receive(client, None, msg)
            self.events.poll()

        for cycle in range(2):
            if cycle:
                self.broker.disconnect()
                self.events.poll()
            self.broker.connect(client)
            send("motion_alert/state", b"ON")
            send("availability", b"online")
            send("capabilities/state", b'{"protocol":1,"motion_events_write":true}')
            send("motion/event", b"ON:1")
            send("motion_alert/state", b"ON")
            self.assertEqual(len(self.published("events")), 1)
        send("motion_alert/state", b"OFF")
        self.assertEqual(len(self.published("events")), 2)
        self.assertFalse(self.events.active)
        self.assertEqual(client.subscribe.call_count, 2)
        self.assertFalse(self.published("door/person/snapshot"))
        self.assertEqual(self.published("door/motion")[-1], "OFF")

    def test_no_video_does_not_suppress_alarm_or_fake_snapshot(self):
        self.build()
        state = self.processor.camera_states["door"]
        state.current_frame_time = 0.0
        self.send("vmd", "motion", True)
        state.save_manual_event_image.assert_not_called()
        self.assertIsNone(json.loads(self.published("events")[0])["after"]["snapshot"])
        self.assertFalse(
            json.loads(self.published("events")[0])["after"]["has_snapshot"]
        )
        self.assertFalse(
            self.processor.event_sender.publish.call_args.args[0][4]["has_snapshot"]
        )

    def test_yi_offline_grace_expires(self):
        self.build(YI)
        self.send("yi", "motion", True)
        self.send("yi", "motion", None, 200)
        self.assertEqual(self.published("door/motion"), ["ON"])
        self.send("ignored", "", False, 210)
        self.assertEqual(self.published("door/motion"), ["ON", "OFF"])
