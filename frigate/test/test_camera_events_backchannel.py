"""Exercise SDK speaker routing without camera hardware."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from frigate.camera_events.backchannel import add_backchannels, receive, socket_path
from frigate.camera_events.controls import Controls


class TestBackchannel(unittest.IsolatedAsyncioTestCase):
    def test_matching_live_stream_only(self):
        camera = {
            "camera_events": {"source": "hcnetsdk", "talk": True},
            "live": {"streams": {"HD": "main", "SD": "sub"}},
        }
        streams = {"main": "rtsp://camera", "sub": ["rtsp://camera/sub"]}
        config = {"cameras": {"door": camera}, "go2rtc": {"streams": streams}}
        add_backchannels(config, "/ffmpeg")
        add_backchannels(config, "/ffmpeg")
        self.assertEqual(len(streams["main"]), 2)
        self.assertIn(socket_path("door"), streams["main"][0])
        self.assertTrue(streams["main"][0].endswith("#backchannel=1#audio=pcma/8000"))
        self.assertEqual(streams["main"][1], "rtsp://camera")
        self.assertEqual(streams["sub"], ["rtsp://camera/sub"])

    def test_shared_or_disabled_stream(self):
        events = {"source": "hcnetsdk", "talk": False}
        cameras = {"door": {"camera_events": events}}
        streams = {"door": "rtsp://camera"}
        config = {"cameras": cameras, "go2rtc": {"streams": streams}}
        add_backchannels(config, "/ffmpeg")
        self.assertEqual(streams["door"], "rtsp://camera")
        events["talk"] = True
        cameras["door"]["live"] = {"mode": "on_demand"}
        add_backchannels(config, "/ffmpeg")
        self.assertEqual(streams["door"], "rtsp://camera")
        cameras["door"].pop("live")
        cameras["other"] = {"live": {"streams": {"main": "door"}}}
        add_backchannels(config, "/ffmpeg")
        self.assertEqual(streams["door"], "rtsp://camera")

    async def test_probe_frames_and_exclusion(self):
        control = Controls(
            SimpleNamespace(enabled=True, camera_events=SimpleNamespace(talk=True))
        )
        control._send = Mock(return_value=True)

        async def send(payload):
            reader = asyncio.StreamReader()
            reader.feed_data(payload)
            reader.feed_eof()
            writer = Mock()
            writer.is_closing.return_value = False
            await receive(control, reader, writer)
            writer.close.assert_called_once()

        await send(b"")
        control._send.assert_not_called()
        owner = Mock()
        self.assertTrue(control.start(owner))
        await send(bytes(640))
        self.assertIs(control.speaker, owner)
        control.stop(owner)
        control._send.reset_mock()
        await send(bytes(1281))
        self.assertEqual(
            [c.args[0].split()[0] for c in control._send.call_args_list],
            [b"talk", b"pcm", b"pcm", b"hangup"],
        )
        self.assertIsNone(control.speaker)
