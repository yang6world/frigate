"""Per-camera mapping, detection modes and same-frame MQTT behavior."""

import ctypes as ct
import json
import threading
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from frigate.api.config_util import preserve_bindings, swap_runtime_config, undiscovered
from frigate.camera_events import hcnetsdk, isapi
from frigate.camera_events.discovery import hik_capabilities
from frigate.camera_events.hybrid import Scan, infer
from frigate.camera_events.inputs import Report
from frigate.comms.dispatcher import Dispatcher
from frigate.comms.mqtt import MqttClient
from frigate.config.profile_manager import ProfileManager
from frigate.test import test_camera_events as lifecycle


def settings(
    mode="camera",
    strategy="precision",
    bindings="[{event: person, label: person}, {event: car, label: car}]",
):
    return f"{{mode: {mode}, source: hikvision, host: door, password: example, hybrid: {strategy}, bindings: {bindings}}}"


class TestModes(unittest.TestCase):
    build = lifecycle.TestLifecycle.build
    send = lifecycle.TestLifecycle.send
    published = lifecycle.TestLifecycle.published

    def fake_scan(self, camera, frame, frame_time, **kwargs):
        scan = Scan(camera, frame, frame_time)
        self.events.scans.pending.append(scan)
        return scan

    def jpeg(self, label="person"):
        return cv2.imdecode(
            np.frombuffer(self.published("door/" + label + "/snapshot")[-1], np.uint8),
            1,
        )

    def test_modes(self):
        for mode, strategy, motion, enabled, alarms in [
            ("model", "precision", True, True, False),
            ("camera", "precision", False, True, True),
            ("hybrid", "assist", False, True, True),
            ("hybrid", "precision", True, True, True),
            ("off", "precision", False, False, False),
        ]:
            with self.subTest(mode=mode, strategy=strategy):
                self.build(settings(mode, strategy))
                camera = self.config.cameras["door"]
                self.assertEqual(camera.motion.enabled, motion)
                self.assertEqual(camera.detect.enabled, enabled)
                self.assertEqual("door" in self.events.cameras, alarms)
                self.assertTrue(camera.record.enabled)
                if not alarms:
                    self.send("vmd", "person", True)
                    self.assertFalse(self.published("events"))

    def test_native_tracking_survives_config_swap(self):
        source = (
            "{mode: model, source: hikvision, host: door, password: test, ptz: true}"
        )
        self.build(source)
        live = self.config.cameras["door"]
        live.onvif.autotracking.enabled = True
        live.camera_events._tracking_ready = True
        mqtt = MqttClient(self.config)
        mqtt.publish = self.publish
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.native_ptz = {"door": Mock(camera=live)}
        dispatcher.comms = [mqtt]
        dispatcher.config_updater = Mock()
        dispatcher._runtime_state = Mock()
        dispatcher._runtime_state.load.return_value = {}
        fresh = lifecycle.config_for(source, mqtt=True)
        swap_runtime_config(Mock(dispatcher=dispatcher), fresh)
        mqtt._publish_retained_state()
        self.assertEqual(self.published("door/ptz_autotracker/state")[-1], "ON")
        live.onvif.autotracking.enabled = False
        live.camera_events._tracking_ready = False
        dispatcher.publish_autotracker_state("door", "OFF")
        self.assertFalse(
            dispatcher.config_updater.publish_update.call_args.args[1].enabled
        )
        mqtt._publish_retained_state()
        self.assertEqual(self.published("door/ptz_autotracker/state")[-1], "OFF")

    def test_mqtt_reconnect_uses_native_tracking_readiness(self):
        self.build(
            "{mode: model, source: hcnetsdk, host: door, password: test, ptz: true}"
        )
        camera = self.config.cameras["door"]
        tracking = camera.onvif.autotracking
        tracking.enabled_in_config = True
        mqtt = MqttClient(self.config)
        mqtt.publish = self.publish
        for ready, enabled, expected in (
            (False, True, "OFF"),
            (True, True, "ON"),
            (False, False, "OFF"),
        ):
            camera.camera_events._tracking_ready = ready
            tracking.enabled = enabled
            mqtt._publish_retained_state()
            self.assertEqual(self.published("door/ptz_autotracker/state")[-1], expected)

    def test_motion_state_follows_analysis_on_reconnect_command_and_profile(self):
        for mode, strategy in (
            ("hybrid", "precision"),
            ("hybrid", "assist"),
            ("camera", "precision"),
            ("off", "precision"),
        ):
            with self.subTest(mode=mode, strategy=strategy):
                self.build(settings(mode, strategy))
                dispatcher = Dispatcher.__new__(Dispatcher)
                dispatcher.config = self.config
                dispatcher.publish = self.publish
                dispatcher.config_updater = Mock()
                dispatcher._runtime_state = Mock()
                mqtt = MqttClient(self.config)
                mqtt.publish = self.publish
                manager = ProfileManager(self.config, Mock(), dispatcher)
                for enabled in (False, True):
                    expected = (
                        "ON"
                        if enabled and mode == "hybrid" and strategy == "precision"
                        else "OFF"
                    )
                    dispatcher._on_detect_command("door", "ON" if enabled else "OFF")
                    if mode == "hybrid" and strategy == "precision":
                        self.assertEqual(
                            self.published("door/motion/state")[-1], expected
                        )
                    for action in (
                        mqtt._publish_retained_state,
                        lambda: dispatcher._on_motion_command("door", "OFF"),
                        lambda: manager._publish_updates({"door": {"detect"}}),
                        lambda: manager._publish_updates({"door": {"motion"}}),
                        lambda: manager._publish_updates(
                            {"door": {"motion", "detect"}}
                        ),
                    ):
                        self.publish.reset_mock()
                        action()
                        self.assertEqual(
                            self.published("door/motion/state"), [expected]
                        )
                        self.publish.assert_any_call(
                            "door/motion/state", expected, retain=True
                        )

    def test_profile_respects_detection_mode(self):
        from frigate.config.camera.profile import CameraProfileConfig
        from frigate.config.profile_manager import SECTION_STATE_TOPICS

        for mode, strategy in (
            ("off", "precision"),
            ("camera", "precision"),
            ("hybrid", "precision"),
            ("hybrid", "assist"),
            ("model", "precision"),
        ):
            with self.subTest(mode=mode, strategy=strategy):
                self.build(settings(mode, strategy))
                camera = self.config.cameras["door"]
                manager = ProfileManager(self.config, Mock())
                for enabled in (False, True):
                    camera.profiles["test"] = CameraProfileConfig(
                        detect={"enabled": enabled}, motion={"enabled": enabled}
                    )
                    _, error = manager._apply_to_config("test")
                    self.assertIsNone(error)
                    expected = enabled and mode != "off"
                    self.assertEqual(camera.detect.enabled, expected)
                    self.assertEqual(
                        SECTION_STATE_TOPICS["detect"][0][1](camera),
                        "ON" if expected else "OFF",
                    )
                    self.assertEqual(
                        camera.motion.enabled,
                        enabled if mode == "model" else camera.camera_events.precision,
                    )
                manager._apply_to_config(None)
                self.assertEqual(camera.detect.enabled, mode != "off")

    def test_switch_discards_pending_scans(self):
        for strategy in ("precision", "assist"):
            self.build(settings("hybrid", strategy))
            self.events.scans.request = self.fake_scan
            self.send("line", "person", True)
            scan = self.events.scans.pending[0]
            scan.results["car"] = (0.1, 0.1, 0.4, 0.6)
            scan.done.set()
            self.config.cameras["door"].detect.enabled = False
            self.events.poll()
            self.assertFalse(self.events.scans.pending)
            self.assertFalse(self.events.active)
            self.assertFalse(self.published("door/person/snapshot"))
            self.assertNotIn(1, self.published("door/car"))

    def test_preserve_source_only_mapping_on_mode_change(self):
        updates = {"cameras.door.camera_events.mode": "off"}
        preserve_bindings(
            updates, "cameras:\n  door:\n    camera_events: " + lifecycle.HIK
        )
        self.assertEqual(
            updates["cameras.door.camera_events.bindings"],
            [
                {"event": "motion", "label": "motion"},
                {"event": "person", "label": "person"},
            ],
        )
        self.build(settings("off"))
        self.assertIsNone(
            undiscovered(
                self.processor,
                lifecycle.config_for(settings("hybrid")),
                f"cameras:\n  door:\n    camera_events: {settings('off')}",
            )
        )

    def test_sdk_and_yi_catalog(self):
        self.build(
            "{mode: camera, source: hcnetsdk, host: entrance, password: example}"
        )
        self.events.network._report("door", "__capability", "car", True)
        self.assertEqual(self.events.catalog.read("door")["declared"], ["car"])
        self.assertTrue(self.events.reports.empty())
        self.build("{mode: camera, source: yi_mqtt, topic_prefix: room}")
        self.broker.connect(Mock())
        for suffix, payload in (
            ("availability", b"online"),
            ("capabilities/state", b'{"protocol":1,"motion_events_write":false}'),
            ("motion_alert/state", b"ON"),
        ):
            msg = Mock(topic="room/" + suffix, payload=payload)
            self.broker._receive(Mock(), None, msg)
        self.assertEqual(
            self.events.catalog.read("door"),
            {"declared": ["motion"], "observed": ["motion"]},
        )
        self.events.poll()
        self.assertFalse(self.published("events"))

    def test_simultaneous_targets(self):
        self.build(settings())
        self.send("vmd", "person", True)
        self.send("vmd", "car", True)
        self.send("line", "car", True)
        self.send("vmd", "person", False)
        self.assertEqual(self.published("door/person"), [1, 0])
        self.assertEqual(self.published("door/car"), [0, 1])
        self.assertEqual(self.published("door/all"), [1, 2, 1])
        self.send("vmd", "", False)
        self.assertIn(("door", "car"), self.events.active)
        self.send("line", "", False)
        self.assertFalse(self.events.active)
        self.assertEqual(len(self.published("door/car/snapshot")), 1)
        self.assertEqual(self.published("door/car/active")[-1], 0)
        self.assertEqual(self.published("door/all")[-1], 0)

    def test_only_discovered_bindings(self):
        self.build(settings(bindings="[]"))
        saved = f"cameras:\n  door:\n    camera_events: {settings(bindings='[]')}"
        update = lifecycle.config_for(settings())
        self.assertTrue(undiscovered(self.processor, update, saved))
        self.events.network._report("door", "vmd", "person", True)
        self.events.poll()
        self.assertFalse(self.published("events"))
        self.assertTrue(undiscovered(self.processor, update, saved))
        self.events.catalog.add("door", ["car"])
        self.assertIsNone(undiscovered(self.processor, update, saved))
        update.cameras["door"].camera_events.host = "other"
        self.assertTrue(undiscovered(self.processor, update, saved))

    def test_one_rule_multiple_outputs(self):
        self.build(
            settings(
                bindings="[{event: 'line:car', label: motion}, {event: 'line:car', label: car}]"
            )
        )
        self.send("line", "person", True)
        self.assertFalse(self.published("events"))
        self.send("line", "car", True)
        self.assertEqual(self.published("door/motion"), ["ON"])
        self.assertEqual(self.published("door/car"), [1])
        self.assertFalse(self.published("door/motion/snapshot"))
        self.send("line", "", False)
        self.assertEqual(self.published("door/motion"), ["ON", "OFF"])

    def test_assist_only_adds_matching_box(self):
        self.build(settings("hybrid", "assist"))
        self.events.scans.request = Mock(side_effect=self.fake_scan)
        self.send("line", "person", True)
        self.send("line", "person", True)
        self.events.scans.request.assert_called_once()
        self.assertEqual(self.published("door/person"), [1])
        self.assertFalse(self.published("door/person/snapshot"))
        scan = self.events.scans.pending[0]
        scan.results = {"car": (0.2, 0.2, 0.5, 0.7), "person": (0.1, 0.1, 0.9, 0.9)}
        scan.done.set()
        self.send("irrelevant", "", False)
        self.assertGreater(int(self.jpeg()[27, 48, 1]), 155)
        self.assertEqual(len(self.published("events")), 1)
        self.assertNotIn(("door", "car"), self.events.active)
        self.assertTrue(np.all(scan.frame == 120))

    def test_timeout_and_stale_result(self):
        self.build(settings("hybrid", "assist"))
        self.events.scans.request = Mock(side_effect=self.fake_scan)
        self.send("line", "person", True)
        scan = self.events.scans.pending[0]
        scan.expires = 0
        self.send("other", "", False)
        np.testing.assert_allclose(self.jpeg(), 120, atol=2)
        scan.results = {"person": (0.1, 0.1, 0.5, 0.5)}
        scan.done.set()
        self.send("line", "", False)
        self.assertEqual(len(self.published("door/person/snapshot")), 1)

    def test_device_box_wins(self):
        self.build(settings("hybrid", "assist"))
        self.events.scans.request = Mock()
        self.events._apply(
            Report("door", "line", "car", True, box=(0.25, 0.2, 0.5, 0.6))
        )
        self.events.scans.request.assert_not_called()
        self.assertGreater(int(self.jpeg("car")[54, 120, 1]), 155)
        saved = self.processor.event_sender.publish.call_args.args[0][4]
        self.assertEqual(saved["draw"]["boxes"][0]["label"], "car")

    def test_precision_or_and_deduplication(self):
        self.build(settings("hybrid", "precision"))
        self.events.scans.request = Mock(side_effect=self.fake_scan)
        self.send("line", "car", True)
        self.assertEqual(self.published("door/car"), [1])
        scan = self.events.scans.pending[0]
        scan.results = {"car": (0.1, 0.1, 0.3, 0.3), "person": (0.2, 0.2, 0.6, 0.6)}
        scan.done.set()
        self.send("line", "car", False, 101)
        self.assertEqual(
            [json.loads(v)["after"]["label"] for v in self.published("events")],
            ["car", "person"],
        )
        self.assertEqual(len(self.published("door/car/snapshot")), 1)
        self.assertEqual(len(self.published("door/person/snapshot")), 1)
        self.send("line", "person", True, 102)
        self.assertEqual(len(self.published("events")), 2)
        self.send("unused", "", False, 113)
        self.assertFalse(self.events.active)

    def test_model_from_local_motion(self):
        self.build(settings("hybrid", "precision"))
        self.events.scans.request = Mock(side_effect=self.fake_scan)
        self.processor.update_mqtt_motion(
            "door", self.config.cameras["door"], 10, [(1, 2, 10, 20)]
        )
        scan = self.events.scans.pending[0]
        scan.results = {"car": (0.1, 0.1, 0.6, 0.6)}
        self.processor.camera_states["door"].current_frame_time = scan.frame_time + 1
        scan.done.set()
        self.send("unused", "", False)
        self.assertEqual(self.published("door/car"), [1])
        self.assertFalse(self.published("door/motion"))
        event = json.loads(self.published("events")[0])
        self.assertEqual(event["after"]["snapshot"]["frame_time"], scan.frame_time)

    def test_camera_off_before_precision_result(self):
        self.build(settings("hybrid", "precision"))
        self.events.scans.request = Mock(side_effect=self.fake_scan)
        self.send("line", "person", True)
        self.send("line", "person", False)
        scan = self.events.scans.pending[0]
        scan.results = {"person": (0.2, 0.2, 0.5, 0.6)}
        scan.done.set()
        self.send("unused", "", False)
        self.assertEqual(len(self.published("events")), 1)
        self.assertEqual(self.published("door/person"), [1])
        self.send("unused", "", False, 111)
        self.assertEqual(self.published("door/person"), [1, 0])

    def test_assist_worker_does_not_create_other_labels(self):
        self.build(settings("hybrid", "assist"))
        self.processor.stop_event = threading.Event()
        self.processor.detection_queues = {
            model.scene: Mock() for model in self.config.models
        }
        with patch("frigate.object_detection.base.RemoteObjectDetector") as factory:
            detector = factory.return_value
            detector.detect.return_value = [("car", 0.95, (0.1, 0.1, 0.4, 0.6))]
            try:
                self.events._apply(Report("door", "vmd", "person", True))
                scan = self.events.scans.pending[0]
                self.assertTrue(scan.done.wait(3))
                self.events.poll()
                detector.detect.assert_called_once()
                model = self.config.model_for_camera("door")
                self.assertIs(
                    factory.call_args.args[2],
                    self.processor.detection_queues[model.scene],
                )
                self.assertIs(factory.call_args.args[3], model)
                self.assertNotIn(("door", "car"), self.events.active)
                np.testing.assert_allclose(self.jpeg(), 120, atol=2)
            finally:
                self.events.stop()
            detector.shm.close.assert_called_once()
            detector.shm.unlink.assert_not_called()

    def test_real_tensor_conversion_and_filtering(self):
        self.build(settings("hybrid", "assist"))
        camera = self.config.cameras["door"]
        detector = Mock()
        detector.detect.return_value = [
            ("person", 0.2, (0.2, 0.2, 0.5, 0.5)),
            ("car", 0.9, (0.1, 0.1, 0.5, 0.5)),
        ]
        results = infer(
            np.full((360, 640, 3), 120, np.uint8),
            camera,
            self.config.model_for_camera("door"),
            detector,
        )
        self.assertEqual(set(results), {"car"})
        self.assertAlmostEqual(results["car"][3], 320 / 360)
        self.assertEqual(
            detector.detect.call_args.args[0].shape,
            (
                1,
                self.config.model_for_camera("door").height,
                self.config.model_for_camera("door").width,
                3,
            ),
        )


class TestProviderMetadata(unittest.TestCase):
    def test_camera_capabilities(self):
        body = b'<Capabilities><EventTrigger><eventType>linedetection</eventType><videoInputChannelID>1</videoInputChannelID></EventTrigger><detectionTarget opt="human,vehicle"/><isSupportMotionDetection>false</isSupportMotionDetection></Capabilities>'
        self.assertEqual(hik_capabilities(body, 1), {"linedetection", "person", "car"})
        self.assertNotIn("linedetection", hik_capabilities(body, 2))
        sdk = Mock()

        def query(session, code, payload, length, out, size):
            self.assertIn(b"<channelID>1</channelID>", payload)
            out.value = body
            return 1

        sdk.NET_DVR_GetDeviceAbility.side_effect = query

        def extended(session, code, params):
            query = ct.cast(params, ct.POINTER(hcnetsdk.Ability)).contents
            self.assertFalse(query.condition)
            if code == 3501:
                ct.memmove(
                    query.output,
                    b"<EventTriggersCap><VehicleDetectionTriggerCap/></EventTriggersCap>",
                    len(
                        b"<EventTriggersCap><VehicleDetectionTriggerCap/></EventTriggersCap>"
                    ),
                )
                return 1
            return 0

        sdk.NET_DVR_GetSTDAbility.side_effect = extended
        self.assertEqual(
            hcnetsdk.capabilities(sdk, 1, 1), {"linedetection", "person", "car"}
        )
        self.assertEqual(ct.sizeof(hcnetsdk.Ability), 80)

    def test_alert_targets_and_coordinates(self):
        body = b'{"eventType":"VMD","eventState":"active","Target":[{"targetType":"human","targetRect":{"x":0.1,"y":0.2,"width":0.4,"height":0.6}},{"targetType":"vehicle"}]}'
        self.assertEqual(
            isapi.alerts(body, 1),
            [("vmd", "car", True), ("vmd", "person", True, (0.1, 0.2, 0.5, 0.8))],
        )
        self.assertEqual(
            isapi.alerts(
                b"<e><eventType>FieldDetection</eventType><eventState>active</eventState></e>",
                1,
            ),
            [("fielddetection", "", True)],
        )
