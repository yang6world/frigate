"""Regression checks for live-only cameras and camera-supplied detections."""

import queue
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
from pydantic import ValidationError

from frigate.api.config_util import swap_runtime_config
from frigate.api.defs.query.media_query_parameters import (
    Extension,
    MediaLatestFrameQueryParams,
)
from frigate.api.media import latest_frame
from frigate.app import FrigateApp
from frigate.camera.maintainer import CameraMaintainer
from frigate.camera_events.frames import CameraFrameQueue
from frigate.config import FrigateConfig
from frigate.output.output import OutputProcess
from frigate.util.config import apply_section_update

CONFIG = """
mqtt: {enabled: false}
go2rtc:
  streams:
    robot_hd: rtsp://example.invalid/stream
record: {enabled: true}
detect: {enabled: true}
cameras:
  robot:
    live: {mode: on_demand, streams: {Main: robot_hd}}
"""
INPUT = """
    ffmpeg:
      inputs: [{path: rtsp://example.invalid/stream, roles: [detect]}]
"""


class TestLiveOnly(unittest.IsolatedAsyncioTestCase):
    @patch("frigate.config.config.stream_info_retriever.get_stream_info")
    def test_no_preflight_or_capture(self, probe):
        for extra in ("", INPUT):
            config = FrigateConfig.parse_yaml(CONFIG + extra)
            camera = config.cameras["robot"]
            self.assertTrue(camera.enabled_in_config)
            self.assertEqual(camera.live.streams, {"Main": "robot_hd"})
            self.assertFalse(camera.record.enabled_in_config)
            self.assertFalse(camera.audio.enabled_in_config)
            self.assertFalse(camera.detect.enabled)
            self.assertFalse(camera.motion.enabled)
            self.assertFalse(camera.camera_events.receives)
            self.assertFalse(camera.ffmpeg_cmds)
            maintainer = CameraMaintainer.__new__(CameraMaintainer)
            maintainer._CameraMaintainer__start_camera_processor("robot", camera)
            maintainer._CameraMaintainer__start_camera_capture("robot", camera)
            output = OutputProcess.__new__(OutputProcess)
            output.config = config
            players = {}
            output.add_camera("robot", Mock(), players, {}, {}, None)
            self.assertFalse(players)
        probe.assert_not_called()

    @patch("frigate.config.config.stream_info_retriever.get_stream_info")
    def test_on_demand_accepts_ordered_transcodes_without_probing(self, probe):
        yaml = CONFIG.replace(
            "streams: {Main: robot_hd}",
            "streams: {Low: robot_transcode_360p, Main: robot_hd}, "
            "transcode: {enabled: true, qualities: [{height: 360, bitrate: 400}]}",
        )
        camera = FrigateConfig.parse_yaml(yaml).cameras["robot"]
        self.assertEqual(
            list(camera.live.streams.values()), ["robot_transcode_360p", "robot_hd"]
        )
        self.assertEqual(camera.live.transcode.source, "robot_hd")
        self.assertFalse(camera.ffmpeg_cmds)
        probe.assert_not_called()

    def test_stream_and_input_validation(self):
        with self.assertRaisesRegex(ValidationError, "requires go2rtc"):
            FrigateConfig.parse_yaml(CONFIG.replace("Main: robot_hd", "Main: missing"))
        with self.assertRaisesRegex(ValidationError, "FFmpeg detect input"):
            FrigateConfig.parse_yaml(CONFIG.replace("on_demand", "continuous"))
        camera = FrigateConfig.parse_yaml(
            CONFIG.replace("robot_hd", "robot").replace(", streams: {Main: robot}", "")
        ).cameras["robot"]
        self.assertEqual(camera.live.streams, {"robot": "robot"})

    def test_mode_change_waits_for_restart(self):
        yaml = CONFIG + INPUT + "    detect: {width: 640, height: 360}\n"
        running = FrigateConfig.parse_yaml(yaml.replace("on_demand", "continuous"))
        idle = FrigateConfig.parse_yaml(yaml)
        app = Mock(frigate_config=running, dispatcher=None)
        swap_runtime_config(app, idle)
        camera = app.frigate_config.cameras["robot"]
        self.assertFalse(camera.live.on_demand)
        self.assertTrue(camera.ffmpeg_cmds)
        self.assertIn(
            "restart", apply_section_update(camera, "live", {"mode": "on_demand"})
        )
        self.assertFalse(camera.live.on_demand)
        self.assertIn(
            "FFmpeg detect input",
            apply_section_update(camera, "ffmpeg", {"inputs": []}),
        )
        self.assertTrue(camera.ffmpeg.inputs)

    def test_profile_cannot_start_background_audio_or_recording(self):
        camera = FrigateConfig.parse_yaml(
            CONFIG + INPUT.replace("[detect]", "[detect, audio]")
        ).cameras["robot"]
        for section in ("audio", "record", "snapshots", "birdseye"):
            self.assertIsNone(apply_section_update(camera, section, {"enabled": True}))
            self.assertFalse(getattr(camera, section).enabled)

    async def test_idle_image_never_reads_camera(self):
        request = Mock()
        request.app.frigate_config = FrigateConfig.parse_yaml(CONFIG)
        for fmt in Extension:
            response = await latest_frame(
                request, "robot", fmt, MediaLatestFrameQueryParams(height=180)
            )
            self.assertEqual(response.media_type, fmt.get_mime_type())
            image = cv2.imdecode(np.frombuffer(response.body, np.uint8), 1)
            self.assertEqual(image.shape[:2], (180, 320))
        request.app.detected_frames_processor.get_current_frame.assert_not_called()

    @patch("frigate.app.create_detection_input_shm")
    @patch("frigate.app.ObjectDetectProcess")
    @patch("frigate.app.UntrackedSharedMemory")
    def test_shared_detector_only_allocates_model_inputs(self, shm, process, input_shm):
        config = FrigateConfig.parse_yaml(
            CONFIG
            + "".join(
                f"  {name}:" + INPUT + "    detect: {width: 640, height: 360}\n"
                f"    camera_events: {{mode: {name}, source: hcnetsdk, host: door, password: test}}\n"
                for name in ("camera", "model", "hybrid")
            )
        )
        app = FrigateApp.__new__(FrigateApp)
        app.config_holder = Mock(config=config)
        app.detectors = {}
        app.detection_shms = []
        app.detection_queues = {model.scene: Mock() for model in config.models}
        app.stop_event = Mock()
        app.start_detectors()
        self.assertEqual(
            process.call_count,
            sum(len(config.devices_for_model(model)) for model in config.models),
        )
        self.assertEqual(
            {c.args[0] for c in input_shm.call_args_list}, {"model", "hybrid"}
        )
        self.assertEqual(process.call_args.args[2], ["model", "hybrid"])
        self.assertEqual(
            {c.kwargs["name"] for c in shm.call_args_list},
            {"out-model", "out-hybrid"},
        )
        maintainer = CameraMaintainer.__new__(CameraMaintainer)
        camera = config.cameras["camera"]
        maintainer.camera_stop_events = {}
        maintainer.camera_metrics = {"camera": Mock()}
        maintainer.ptz_metrics = {"camera": Mock()}
        maintainer.detected_frames_queue = queue.Queue()
        maintainer.capture_processes = {}
        maintainer.shm_count = 1
        maintainer.frame_manager = Mock()
        maintainer.config = config
        with patch("frigate.camera.maintainer.CameraCapture") as capture:
            maintainer._CameraMaintainer__start_camera_processor("camera", camera)
            maintainer._CameraMaintainer__start_camera_capture("camera", camera)
            capture.return_value.start.assert_called_once()
            forward = capture.call_args.kwargs["frame_queue"]
            self.assertIsInstance(forward, CameraFrameQueue)
            self.assertIs(forward.output, maintainer.detected_frames_queue)

    def test_camera_frames_preserve_timestamp_and_queue_pressure(self):
        metrics, ptz = Mock(), Mock()
        output = queue.Queue(maxsize=1)
        forward = CameraFrameQueue("door", output, metrics, ptz)
        forward.put(("door_frame1", 12.5), False)
        with self.assertRaises(queue.Full):
            forward.put(("door_frame2", 13.5), False)
        self.assertEqual(output.get_nowait(), ("door", "door_frame1", 12.5, {}, [], []))
        self.assertEqual(metrics.detection_frame.value, 12.5)
        self.assertEqual(ptz.frame_time.value, 12.5)
