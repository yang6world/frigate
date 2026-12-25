"""Exercise both native PTZ transports without any camera connection."""

import asyncio
import ctypes as ct
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from frigate.camera_events.controls import Controls
from frigate.camera_events.sdk_actions import Actions
from frigate.config.camera.camera_events import CameraEventsConfig, configure_ptz
from frigate.ptz.hikvision import (
    capabilities,
    motion_status,
    presets,
    rectangle,
    validate,
)
from frigate.ptz.isapi import control
from frigate.ptz.native import NativePTZ
from frigate.ptz.sdk import XMLInput, XMLOutput, query
from frigate.ptz.tracking import TrackingControl

CAPS = b"<PTZChanelCap><ContinuousZoomSpace/><isSupportPosition3D>true</isSupportPosition3D><focus/></PTZChanelCap>"
PRESETS = b"<PTZPresetList><PTZPreset><id>2</id><presetName>Home</presetName></PTZPreset><PTZPreset><id>3</id><enabled>false</enabled></PTZPreset></PTZPresetList>"


def camera(source="hikvision", **extra):
    settings = CameraEventsConfig(
        mode="model",
        source=source,
        ptz=True,
        host="127.0.0.1",
        password="dummy",
        channel=3,
        **extra,
    )
    cam = NS(name="door", enabled=True, camera_events=settings, onvif=NS(host="unused"))
    configure_ptz(cam)
    return cam


class TestPTZ(unittest.IsolatedAsyncioTestCase):
    def test_provider_selection(self):
        for source in ["hikvision", "hcnetsdk", "ezviz", "onvif"]:
            cam = camera(source)
            self.assertEqual(cam.onvif.host, "127.0.0.1" if source == "onvif" else "")
            self.assertEqual(
                cam.camera_events.sdk_enabled, source in ("hcnetsdk", "ezviz")
            )
        self.assertTrue(
            CameraEventsConfig(
                source="hcnetsdk", host="cam", password="dummy"
            ).sdk_enabled
        )
        with self.assertRaises(ValueError):
            camera(autotracking={"enabled": True, "zooming": "absolute"})

    def test_roundtrip(self):
        for source in ("hikvision", "hcnetsdk", "onvif", "ezviz"):
            config = camera(source).camera_events
            self.assertEqual(
                CameraEventsConfig.model_validate(config.model_dump()), config
            )
        with self.assertRaises(ValueError):
            NativePTZ(camera("hcnetsdk"))

    async def test_pose_feedback(self):
        xml = b"<PTZStatus><AbsoluteHigh><azimuth>40</azimuth><elevation>-10</elevation></AbsoluteHigh></PTZStatus>"
        self.assertEqual(motion_status(xml), [40, -10])
        driver = NativePTZ(camera())
        driver.request = AsyncMock(side_effect=[[40, -10]] * 3 + [[42, 0]] * 3)
        tracker = TrackingControl(
            NS(loop=asyncio.get_running_loop(), cams={}), {"door": driver}, {}
        )
        self.assertEqual(
            [await tracker.moving("door") for _ in range(6)],
            [True, True, False, True, True, False],
        )

    def test_limits(self):
        self.assertEqual(rectangle("move_relative_-1_1"), (0, 0, 0, 0))
        self.assertEqual(rectangle("move_relative_0_0"), (128, 128, 128, 128))
        self.assertEqual(rectangle("move_relative_0_0_-1"), (255, 255, 0, 0))
        for cmd in (
            "move_relative_nan_0",
            "move_relative_3_0",
            "move_relative_1_0\n",
            "preset_0",
            "preset_1\ntalk",
            "preset_../1",
            "talk",
        ):
            self.assertIsNone(validate(cmd, capabilities(CAPS), {}))
        self.assertNotIn("pt-r-fov", capabilities(CAPS.replace(b"true", b"false")))
        self.assertEqual(presets(PRESETS), {"home": 2})
        self.assertIsNone(
            motion_status(
                b"<PTZStatus><AbsoluteHigh><azimuth>0</azimuth></AbsoluteHigh></PTZStatus>"
            )
        )
        self.assertTrue(
            motion_status(b"<PTZStatus><MoveStatus>MOVING</MoveStatus></PTZStatus>")
        )
        self.assertFalse(
            motion_status(b"<PTZStatus><MoveStatus>IDLE</MoveStatus></PTZStatus>")
        )
        self.assertIn(
            "<positionX>255</positionX>", control(1, "move_relative_1_0", 4)[1]
        )

    async def test_http(self):
        requests = []

        async def handler(req):
            requests.append((req.method, req.path, await req.text()))
            if req.path.endswith("capabilities"):
                return web.Response(body=CAPS)
            if req.path.endswith("presets"):
                return web.Response(body=PRESETS)
            return web.Response(
                body=b"<ResponseStatus><statusCode>1</statusCode></ResponseStatus>"
            )

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        async with TestServer(app) as server:
            cam = camera(port=server.port)
            driver = NativePTZ(cam)
            self.assertEqual((await driver.info())["presets"], ["home"])
            for command in [
                "move_left",
                "zoom_in",
                "focus_out",
                "stop",
                "preset_home",
                "move_relative_1_-1",
            ]:
                self.assertTrue(await driver.command(command))
            self.assertIn("<pan>-57</pan>", requests[2][2])
            self.assertIn("<pan>0</pan>", requests[3][2])
            self.assertIn("<zoom>57</zoom>", requests[4][2])
            self.assertIn("<focus>0</focus>", requests[-3][2])
            self.assertTrue(requests[-2][1].endswith("/3/presets/2/goto"))
            self.assertTrue(requests[-1][1].endswith("/3/position3D"))
            cam.enabled = False
            self.assertFalse(await driver.command("move_right"))

    async def test_safety_stop(self):
        driver = NativePTZ(camera())
        driver.request = AsyncMock(return_value=True)
        await driver.command("move_left")
        driver.schedule_stop(0.001)
        await asyncio.sleep(0.05)
        driver.request.assert_awaited_with("stop")
        self.assertIsNone(driver.current)

    async def test_worker(self):
        sdk = Mock()

        def read(session, request, response):
            self.assertEqual(
                request._obj.url, b"GET /ISAPI/PTZCtrl/channels/3/capabilities"
            )
            ct.memmove(response._obj.buffer, CAPS, len(CAPS))
            response._obj.written = len(CAPS)
            return 1

        sdk.NET_DVR_STDXMLConfig.side_effect = read
        self.assertEqual((ct.sizeof(XMLInput), ct.sizeof(XMLOutput)), (72, 72))
        self.assertEqual(query(sdk, 11, 3, "capabilities"), CAPS)
        actions = Actions(sdk, 11, "ffmpeg", Mock())
        actions.speed = 4
        actions.channel = 3
        actions.move("focus_in")
        sdk.NET_DVR_PTZControlWithSpeed_Other.assert_called_once_with(11, 3, 13, 0, 4)
        actions.respond(1, "preset_2")
        sdk.NET_DVR_PTZControl_Other.assert_called_once_with(11, 3, 13, 1)
        sdk.NET_DVR_PTZPreset_Other.assert_called_once_with(11, 3, 39, 2)
        actions.respond(2, "move_relative_1_-1")
        frame = sdk.NET_DVR_PTZSelZoomIn_EX.call_args.args[-1]._obj
        self.assertEqual((frame.left, frame.top), (255, 255))

    async def test_reply_and_disconnect(self):
        ctrl = Controls(camera("hcnetsdk"))
        writer = Mock()
        writer.is_closing.return_value = False
        ctrl.attach(writer, 17)
        task = asyncio.create_task(ctrl.request("status"))
        await asyncio.sleep(0.01)
        writer.write.assert_called_with(b"17 ptz 0 status\n")
        ctrl.reply(0, False)
        self.assertFalse(await task)
        task = asyncio.create_task(ctrl.request("presets"))
        await asyncio.sleep(0.01)
        ctrl.detach()
        self.assertIsNone(await task)
        self.assertFalse(ctrl.requests)

    async def test_tracker_uses_only_selected_transport(self):
        cam = camera(
            "hcnetsdk", autotracking={"enabled": True, "required_zones": ["drive"]}
        )
        sdk = NS(
            route=1,
            request=AsyncMock(
                side_effect=[
                    capabilities(CAPS),
                    presets(PRESETS),
                    False,
                    False,
                    True,
                    True,
                    False,
                    None,
                ]
            ),
        )
        driver = NativePTZ(cam, sdk)
        metrics = NS(
            start_time=NS(value=0),
            stop_time=NS(value=0),
            frame_time=NS(value=42),
            motor_stopped=threading.Event(),
            tracking_active=threading.Event(),
            autotracker_enabled=NS(value=True),
        )
        tracker = TrackingControl(
            NS(loop=asyncio.get_running_loop(), cams={}),
            {"door": driver},
            {"door": metrics},
        )
        self.assertTrue(await tracker._init_onvif("door"))
        await tracker._move_relative("door", 0.5, 0, 0, 1)
        sdk.request.assert_awaited_with("move_relative_0.5_0")
        await tracker.get_camera_status("door")
        self.assertFalse(metrics.motor_stopped.is_set())
        await tracker.get_camera_status("door")
        self.assertTrue(metrics.motor_stopped.is_set())
        await tracker._move_to_preset("door", "home")
        self.assertFalse(cam.onvif.autotracking.enabled)

    async def test_no_feedback_no_tracking(self):
        cam = camera()
        driver = NativePTZ(cam)
        driver.request = AsyncMock(
            side_effect=[capabilities(CAPS), presets(PRESETS), None]
        )
        tracker = TrackingControl(
            NS(loop=asyncio.get_running_loop(), cams={}), {"door": driver}, {}
        )
        self.assertFalse(await tracker._init_onvif("door"))
        self.assertFalse(tracker.cams["door"]["init"])
