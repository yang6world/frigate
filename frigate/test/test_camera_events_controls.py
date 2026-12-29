"""Exercise direct SDK controls with a simulated device and local audio."""

import asyncio
import ctypes as ct
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call

from frigate.camera_events.controls import Controls
from frigate.camera_events.sdk_actions import Actions, encoder_options


class TestControls(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.camera = SimpleNamespace(
            enabled=True,
            camera_events=SimpleNamespace(control_provider="hcnetsdk", talk=True),
        )
        self.controls = Controls(self.camera)
        self.writer = Mock()
        self.writer.is_closing.return_value = False
        self.writer.transport.get_write_buffer_size.return_value = 0
        self.sdk = Mock()
        self.notify = Mock()
        self.actions = Actions(
            self.sdk, 2, shutil.which("ffmpeg") or "ffmpeg", self.notify
        )

    async def test_exclusive_speaker_and_no_replay(self):
        one, two = Mock(), Mock()
        self.assertFalse(self.controls.start(one))
        self.controls.attach(self.writer, 7)
        self.assertTrue(self.controls.start(one))
        self.assertFalse(self.controls.start(two))
        self.controls.audio(two, bytes(640))
        self.controls.stop(two)
        self.controls.audio(one, bytes(640))
        self.controls.stop(one)
        await asyncio.sleep(0)
        sent = [c.args[0].split()[1] for c in self.writer.write.call_args_list]
        self.assertEqual(sent, [b"talk", b"pcm", b"hangup"])
        self.controls.start(two)
        self.controls.detach()
        self.controls.attach(self.writer, 8)
        two.close.assert_called_once()
        await asyncio.sleep(0)
        self.assertEqual(self.writer.write.call_count, 3)

    async def test_independent_toggles_and_ptz(self):
        self.controls.attach(self.writer, 7)
        self.camera.camera_events.talk = False
        self.assertFalse(self.controls.start(Mock()))
        self.assertTrue(self.controls.ptz("move_left"))
        self.assertFalse(self.controls.ptz("invalid"))
        self.camera.enabled = False
        self.assertFalse(self.controls.ptz("move_right"))
        self.assertTrue(self.controls.ptz("stop"))
        await asyncio.sleep(0)
        self.assertEqual(
            self.writer.write.call_args_list,
            [call(b"7 move_left\n"), call(b"7 stop\n")],
        )
        self.actions.move("move_left")
        self.actions.move("move_up")
        self.actions.move("stop")
        self.assertEqual(
            self.sdk.NET_DVR_PTZControl_Other.call_args_list,
            [
                call(2, 1, 23, 0),
                call(2, 1, 23, 1),
                call(2, 1, 21, 0),
                call(2, 1, 21, 1),
            ],
        )

    async def test_ptz_automatic_stop(self):
        self.actions.move("move_right")
        await asyncio.sleep(2.1)
        self.sdk.NET_DVR_PTZControl_Other.assert_called_with(2, 1, 24, 1)
        self.assertIsNone(self.actions.direction)

    async def test_unsupported_format_never_starts(self):
        with self.assertRaises(ValueError):
            await self.actions.talk()
        self.sdk.NET_DVR_StartVoiceCom_MR_V30.assert_not_called()
        self.assertEqual(encoder_options(1, 0)[-1], "mulaw")
        self.assertEqual(encoder_options(2, 5)[-1], "alaw")

    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires FFmpeg on PATH")
    async def test_pcm_to_sdk_audio(self):
        for codec, rate in ((7, 1), (2, 5), (1, 5)):
            with self.subTest(codec=codec):

                def info(session, pointer, codec=codec, rate=rate):
                    ct.memmove(pointer, bytes([codec, rate]), 2)
                    return True

                self.sdk.NET_DVR_GetCurrentAudioCompress.side_effect = info
                self.sdk.NET_DVR_StartVoiceCom_MR_V30.return_value = 0
                self.sdk.NET_DVR_VoiceComSendData.reset_mock()
                self.sdk.NET_DVR_StopVoiceCom.reset_mock()
                await self.actions.talk()
                try:
                    for _ in range(65):
                        self.actions.feed(bytes(640))
                        await asyncio.sleep(0.02)
                        if self.sdk.NET_DVR_VoiceComSendData.call_count >= 2:
                            break
                    self.assertGreaterEqual(
                        self.sdk.NET_DVR_VoiceComSendData.call_count, 2
                    )
                    handle, packet, size = (
                        self.sdk.NET_DVR_VoiceComSendData.call_args.args
                    )
                    self.assertEqual(handle, 0)
                    self.assertEqual(len(packet), size)
                    if codec == 7:
                        self.assertEqual(packet[:2], b"\xff\xf1")
                        self.assertEqual((packet[2] >> 2) & 15, 8)
                    else:
                        self.assertEqual(size, 160)
                finally:
                    await self.actions.hangup()
                self.sdk.NET_DVR_StopVoiceCom.assert_called_once_with(0)
                self.notify.assert_not_called()
