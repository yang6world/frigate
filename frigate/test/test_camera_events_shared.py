"""Exercise shared SDK process boundaries without touching a camera."""

import asyncio
import base64
import ctypes as ct
import json
import queue
import shutil
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from frigate.camera_events import hcnetsdk as sdk
from frigate.camera_events import sdk_manager
from frigate.camera_events.controls import Controls
from frigate.camera_events.inputs import NetworkInputs
from frigate.camera_events.sdk_alarms import COMM_ALARM
from frigate.camera_events.sdk_worker import Device, Worker
from frigate.config.camera.camera_events import CameraEventsConfig


def device(host: str, arm: bool = True) -> Device:
    return Device(host, 8000, "admin", "dummy", False, arm, True, "ffmpeg")


class TestSharedWorker(unittest.TestCase):
    def test_independent_sessions_and_reconnect(self):
        native = Mock()
        messages = queue.Queue()
        moves = queue.Queue()
        native.NET_DVR_Login_V40.side_effect = lambda login, info: {
            b"door": 0,
            b"yard": 8,
            b"bad": -1,
            b"controls": 9,
        }[ct.cast(login, ct.POINTER(sdk.Login)).contents.host]
        native.NET_DVR_GetLastError.return_value = 1
        native.NET_DVR_SetupAlarmChan_V41.side_effect = lambda user, setup: user + 20
        native.NET_DVR_PTZControl_Other.side_effect = lambda *args: moves.put(args) or 1
        worker = Worker(native, lambda *args: messages.put(args))
        devices = {
            "door": device("door"),
            "yard": device("yard"),
            "bad": device("bad"),
            "controls": device("controls", False),
        }

        def next_message():
            return messages.get(timeout=8)

        def alarm(user):
            callback = native.NET_DVR_SetDVRMessageCallBack_V31.call_args.args[0]
            source = sdk.Alarmer(user_id_valid=1, user_id=user)
            value = ct.c_uint32(3)
            callback(COMM_ALARM, ct.byref(source), ct.byref(value), 4, None)

        def commands():
            self.assertEqual(next_message(), (None, "initialized"))
            results = {
                name: (kind, token)
                for name, kind, token in (next_message() for _ in devices)
            }
            self.assertEqual(results.pop("bad"), ("rejected", 1))
            self.assertEqual({kind for kind, _ in results.values()}, {"ready"})
            self.assertEqual(len({token for _, token in results.values()}), 3)
            door, yard = results["door"][1], results["yard"][1]
            alarm(88)
            alarm(9)
            alarm(0)
            self.assertEqual(
                next_message(), ("door", "alarm", "sdk_motion", "motion", True)
            )
            yield f"{yard} move_left\n".encode()
            self.assertEqual(moves.get(timeout=5), (8, 1, 23, 0))
            exception = native.NET_DVR_SetExceptionCallBack_V30.call_args.args[2]
            exception(sdk.EXCEPTION_AUDIOEXCHANGE, 8, 0, None)
            self.assertEqual(next_message(), ("yard", "talk_error"))
            exception(sdk.EXCEPTION_ALARM, 0, 20, None)
            self.assertEqual(next_message(), ("door", "offline"))
            alarm(8)
            self.assertEqual(
                next_message(), ("yard", "alarm", "sdk_motion", "motion", True)
            )
            yield f"{yard} stop\n".encode()
            self.assertEqual(moves.get(timeout=5), (8, 1, 23, 1))
            name, event, new_door = next_message()
            self.assertEqual((name, event), ("door", "ready"))
            self.assertNotEqual(new_door, door)
            yield f"{door} move_left\n".encode()
            yield f"{new_door} move_right\n".encode()
            self.assertEqual(moves.get(timeout=5), (0, 1, 24, 0))
            alarm(0)
            self.assertEqual(
                next_message(), ("door", "alarm", "sdk_motion", "motion", True)
            )

        worker.run(devices, commands())
        self.assertEqual(moves.get(timeout=5), (0, 1, 24, 1))
        native.NET_DVR_Init.assert_called_once_with()
        native.NET_DVR_SetDVRMessageCallBack_V31.assert_called_once()
        native.NET_DVR_SetExceptionCallBack_V30.assert_called_once()
        pool = native.NET_DVR_SetSDKInitCfg.call_args.args
        self.assertEqual(pool[0], 6)
        self.assertEqual(
            ct.cast(pool[1], ct.POINTER(sdk.ThreadPool)).contents.async_io_threads, 4
        )
        self.assertEqual(native.NET_DVR_Login_V40.call_count, 5)
        self.assertCountEqual(
            [x.args[0] for x in native.NET_DVR_CloseAlarmChan_V30.call_args_list],
            [20, 20, 28],
        )
        self.assertCountEqual(
            [x.args[0] for x in native.NET_DVR_Logout.call_args_list], [0, 0, 8, 9]
        )
        self.assertEqual(native.method_calls[-1], call.NET_DVR_Cleanup())
        native.NET_DVR_Cleanup.assert_called_once()
        self.assertFalse(worker.sessions)
        self.assertFalse(worker.routes)

    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires FFmpeg on PATH")
    def test_concurrent_microphones_use_separate_voice_handles(self):
        native = Mock()
        ready = queue.Queue()
        opened = queue.Queue()
        closed = queue.Queue()
        delivered = queue.Queue()
        native.NET_DVR_Login_V30.side_effect = lambda host, *_: {b"a": 0, b"b": 1}[host]

        def audio_info(session, pointer):
            ct.memmove(pointer, bytes([2, 5]), 2)
            return True

        def open_voice(session, *_):
            opened.put(session)
            return session + 10

        native.NET_DVR_GetCurrentAudioCompress.side_effect = audio_info
        native.NET_DVR_StartVoiceCom_MR_V30.side_effect = open_voice
        native.NET_DVR_VoiceComSendData.side_effect = lambda handle, *_: (
            delivered.put(handle) or 1
        )
        native.NET_DVR_StopVoiceCom.side_effect = closed.put
        worker = Worker(native, lambda *args: ready.put(args))
        cameras = {
            n: Device(n, 8000, "admin", "dummy", True, False, False, "ffmpeg")
            for n in ("a", "b")
        }

        def commands():
            self.assertEqual(ready.get(timeout=5), (None, "initialized"))
            routes = {
                name: token
                for name, _, token in (ready.get(timeout=5) for _ in cameras)
            }
            for name in cameras:
                yield f"{routes[name]} talk\n".encode()
            self.assertCountEqual([opened.get(timeout=5) for _ in cameras], [0, 1])
            for name, handle in (("b", 11), ("a", 10)):
                pcm = (
                    str(routes[name]).encode()
                    + b" pcm "
                    + base64.b64encode(bytes(640))
                    + b"\n"
                )
                for _ in range(50):
                    yield pcm
                    try:
                        active = delivered.get(timeout=0.025)
                    except queue.Empty:
                        continue
                    self.assertEqual(active, handle)
                    break
                else:
                    self.fail("Missing encoded speaker data")
                yield f"{routes[name]} hangup\n".encode()
                self.assertEqual(closed.get(timeout=5), handle)
                while not delivered.empty():
                    self.assertEqual(delivered.get_nowait(), handle)

        worker.run(cameras, commands())
        self.assertEqual(native.NET_DVR_StopVoiceCom.call_count, 2)

    def test_blocked_login_does_not_delay_other_controls(self):
        native = Mock()
        release = threading.Event()
        moved = threading.Event()
        ready = queue.Queue()

        def login(host, *_):
            if host == b"slow":
                release.wait(5)
                return 5
            return 1

        native.NET_DVR_Login_V30.side_effect = login
        native.NET_DVR_PTZControl_Other.side_effect = lambda *_: moved.set() or 1
        worker = Worker(native, lambda *args: ready.put(args))

        def commands():
            try:
                self.assertEqual(ready.get(timeout=3), (None, "initialized"))
                name, _, token = ready.get(timeout=3)
                self.assertEqual(name, "fast")
                yield f"{token} move_up\n".encode()
                self.assertTrue(moved.wait(2))
            finally:
                release.set()

        worker.run(
            {
                n: Device(n, 8000, "admin", "dummy", True, False, False, "ffmpeg")
                for n in ("slow", "fast")
            },
            commands(),
        )
        native.NET_DVR_SetupAlarmChan_V41.assert_not_called()
        native.NET_DVR_Cleanup.assert_called_once()


class TestWorkerSupervisor(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def control(name):
        settings = CameraEventsConfig(
            mode="camera",
            host=name,
            user="test",
            password="private-value",
            source="hcnetsdk",
            sdk_local=True,
            talk=True,
            ptz=True,
            ptz_speed=0,
        )
        return Controls(
            SimpleNamespace(
                name=name,
                enabled=True,
                camera_events=settings,
                ffmpeg=SimpleNamespace(ffmpeg_path="ffmpeg"),
            )
        )

    async def test_restart_skips_rejected_login_and_drops_old_audio(self):
        devices = {name: self.control(name) for name in ("door", "yard")}
        events = []
        mic = Mock()
        processes = []

        async def start(*args, **kwargs):
            self.assertNotIn("private-value", repr(args))
            self.assertNotIn("private-value", repr(kwargs))
            process = Mock()
            processes.append(process)
            process.stdin.drain = AsyncMock()
            process.stdin.is_closing.return_value = False
            process.stdin.transport.get_write_buffer_size.return_value = 0
            process.wait = AsyncMock(return_value=0)

            async def frames():
                yield [None, "initialized"]
                if len(processes) == 1:
                    yield ["yard", "rejected", 153]
                    yield ["door", "ready", 7]
                    self.assertTrue(devices["door"].start(mic))
                    devices["door"].audio(mic, bytes(640))
                    await asyncio.sleep(0)
                    yield ["door", "alarm", "sdk_motion", "motion", True]
                else:
                    self.assertIsNone(devices["door"].speaker)
                    yield ["door", "ready", 11]
                    yield ["door", "rejected", 1]

            stream = frames()

            async def read():
                frame = await anext(stream, None)
                return (json.dumps(frame) + "\n").encode() if frame else b""

            process.stdout.readline = read
            return process

        def report(*args):
            events.append(args)

        with (
            patch.object(sdk_manager.sys, "platform", "linux"),
            patch.object(sdk_manager.platform, "machine", return_value="x86_64"),
            patch.object(asyncio, "create_subprocess_exec", side_effect=start),
            self.assertLogs(sdk_manager.logger, level="WARNING") as logs,
        ):
            await asyncio.wait_for(sdk_manager.run(devices, report), 10)
        self.assertEqual(len(processes), 2)
        self.assertNotIn("private-value", str(logs.output))
        mic.close.assert_called_once()
        self.assertEqual(events, [("door", "sdk_motion", "motion", True)])
        first, second = [proc.stdin.write.call_args_list for proc in processes]
        self.assertEqual(set(json.loads(first[0].args[0])), {"door", "yard"})
        self.assertEqual(first[1], call(b"7 talk\n"))
        self.assertTrue(first[2].args[0].startswith(b"7 pcm "))
        self.assertEqual(list(json.loads(second[0].args[0])), ["door"])
        self.assertEqual(len(second), 1)
        for proc in processes:
            proc.stdin.close.assert_called_once()
        self.assertFalse(devices["door"].ptz("move_left"))

    async def test_network_inputs_group_alarms_and_control_only_cameras(self):
        devices = {name: self.control(name) for name in ("entry", "native")}
        native = devices["native"].config.camera_events
        native.mode = "model"
        native.sdk_local = False
        native.ptz_speed = 4
        entry = sdk_manager._settings(devices["entry"])
        model = sdk_manager._settings(devices["native"])
        self.assertTrue(entry["arm"])
        self.assertTrue(entry["local"])
        self.assertEqual(entry["speed"], 0)
        self.assertFalse(model["arm"])
        self.assertFalse(model["local"])
        self.assertEqual(model["speed"], 4)
        for device in devices.values():
            device.config.enabled_in_config = True
        config = SimpleNamespace(
            cameras={name: c.config for name, c in devices.items()}
        )
        network = NetworkInputs(config, queue.SimpleQueue(), devices)

        async def run(controls, report):
            self.assertEqual(set(controls), {"entry", "native"})
            report("entry", "sdk_motion", "motion", True)
            network.closing.set()

        with patch.object(sdk_manager, "run", side_effect=run) as shared:
            await asyncio.wait_for(network._run(), 3)
        shared.assert_awaited_once()
        alarm = network.reports.get_nowait()
        self.assertEqual(
            (alarm.camera, alarm.label, alarm.active), ("entry", "motion", True)
        )

    async def test_init_timeout_kills_stalled_worker(self):
        proc = Mock()
        proc.stdin.drain = AsyncMock()
        proc.stdout.readline = AsyncMock(side_effect=TimeoutError)
        proc.wait = AsyncMock(side_effect=[TimeoutError, -9])
        proc.returncode = None
        with (
            patch.object(asyncio, "create_subprocess_exec", return_value=proc),
            self.assertRaises(TimeoutError),
        ):
            await sdk_manager._run_worker(
                {"entry": self.control("entry")}, Mock(), sdk_manager.SDK_ROOT
            )
        proc.stdin.close.assert_called_once()
        proc.kill.assert_called_once()

    async def test_no_sdk_cameras(self):
        with patch.object(asyncio, "create_subprocess_exec") as start:
            await sdk_manager.run({}, Mock())
        start.assert_not_called()
