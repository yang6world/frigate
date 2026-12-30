"""Exercise both native PTZ transports without any camera connection."""

import asyncio
import ctypes as ct
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, call, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from frigate.api.defs.request.app_body import NativeProbeBody
from frigate.camera import PTZMetrics
from frigate.camera_events.controls import Controls
from frigate.camera_events.sdk_actions import Actions
from frigate.comms.dispatcher import Dispatcher
from frigate.config.camera.camera_events import CameraEventsConfig, configure_ptz
from frigate.ptz.autotrack import PtzAutoTracker
from frigate.ptz.hikvision import (
    capabilities,
    motion_status,
    presets,
    rectangle,
    validate,
    zoom_range,
    zoom_status,
)
from frigate.ptz.isapi import control
from frigate.ptz.native import NativePTZ
from frigate.ptz.probe import probe, probe_sdk
from frigate.ptz.sdk import XMLInput, XMLOutput, position, query, read_ptz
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
        for source in ["hikvision", "hcnetsdk", "onvif"]:
            cam = camera(source)
            self.assertEqual(cam.onvif.host, "127.0.0.1" if source == "onvif" else "")
            self.assertEqual(cam.camera_events.sdk_enabled, source == "hcnetsdk")
        self.assertTrue(
            CameraEventsConfig(
                source="hcnetsdk", host="cam", password="dummy"
            ).sdk_enabled
        )
        self.assertEqual(
            camera(
                autotracking={"enabled": True, "zooming": "absolute"}
            ).onvif.autotracking.zooming,
            "absolute",
        )

    def test_device_default_speed_is_sdk_only(self):
        self.assertEqual(camera("hcnetsdk", ptz_speed=0).camera_events.ptz_speed, 0)
        with self.assertRaises(ValueError):
            camera("hikvision", ptz_speed=0)

    def test_roundtrip(self):
        for source in ("hikvision", "hcnetsdk", "onvif"):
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

    def test_channel_declarations_override_generic_motor_ranges(self):
        listing = b"""<PTZChannelList xmlns="urn:example"><PTZChannel>
        <id>1</id><enabled>true</enabled><panSupport>true</panSupport>
        <tiltSupport>true</tiltSupport><zoomSupport>false</zoomSupport>
        </PTZChannel></PTZChannelList>"""
        caps = CAPS.replace(b"true", b"false").replace(b"<focus/>", b"")
        self.assertEqual(capabilities(caps, listing), ["pt"])
        self.assertEqual(capabilities(caps, listing, 2), [])
        self.assertEqual(capabilities(caps, b"<PTZChannelList/>"), [])
        self.assertEqual(
            capabilities(b"<Cap><isSupportPTZ>false</isSupportPTZ></Cap>"), []
        )
        self.assertEqual(capabilities(caps, listing.replace(b">1<", b"> 1 <")), ["pt"])
        self.assertIsNone(capabilities(b"<Cap><zoomSupport>false</zoomSupport></Cap>"))
        self.assertEqual(
            capabilities(
                b"<Cap><panSupport>false</panSupport><tiltSupport>false</tiltSupport></Cap>"
            ),
            [],
        )
        self.assertIsNone(capabilities(b"<ResponseStatus/>"))
        self.assertIsNone(zoom_range(CAPS))
        ranges = b"<PTZChanelCap><AbsoluteZoomPositionSpace><ZRange><Min>10</Min><Max>250</Max></ZRange></AbsoluteZoomPositionSpace></PTZChanelCap>"
        self.assertIn("zoom-a", capabilities(ranges))
        self.assertEqual(zoom_range(ranges), [10, 250])
        self.assertEqual(
            zoom_range(b'<Cap><absoluteZoom min="10" max="250"/></Cap>'), [10, 250]
        )
        self.assertIsNone(zoom_status(b"<PTZStatus><AbsoluteHigh/></PTZStatus>"))

    async def test_unknown_ptz_is_distinct_from_absent(self):
        for reported, allowed in ((None, True), ([], False)):
            driver = NativePTZ(camera())
            driver.request = AsyncMock(
                side_effect={
                    "capabilities": reported,
                    "move_up": True,
                    "stop": True,
                }.get
            )
            self.assertEqual(await driver.command("move_up"), allowed)
            self.assertEqual("pt" in (await driver.info())["features"], allowed)
            self.assertTrue(await driver.command("stop"))
            self.assertFalse(await driver.command("absolute_20"))

    async def test_native_probe_reads_selected_channel_only(self):
        calls = []

        async def handler(req):
            calls.append(req.method)
            return web.Response(
                body={
                    "deviceInfo": b"<DeviceInfo><model>PTZ-1</model><serialNumber>secret</serialNumber></DeviceInfo>",
                    "channels": b"<StreamingChannelList><StreamingChannel><id>101</id></StreamingChannel><StreamingChannel><id>301</id></StreamingChannel></StreamingChannelList>",
                    "capabilities": CAPS,
                    "presets": PRESETS,
                    "status": b"<PTZStatus><MoveStatus>IDLE</MoveStatus></PTZStatus>",
                }[req.path.split("/")[-1]]
            )

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        async with TestServer(app) as server:
            result = await probe(
                NativeProbeBody(
                    provider="isapi",
                    host="127.0.0.1",
                    port=server.port,
                    channel=3,
                    user="test",
                    password="secret",
                )
            )
        self.assertEqual(result["stream_paths"], ["/Streaming/Channels/301"])
        self.assertTrue(result["autotrack_supported"])
        self.assertEqual(result["presets_count"], 1)
        self.assertEqual(result["model"], "PTZ-1")
        self.assertNotIn("secret", str(result))
        self.assertEqual(set(calls), {"GET"})

    def test_sdk_local_unreported_capabilities_keep_rtsp_candidate(self):
        sdk = Mock()
        sdk.NET_DVR_STDXMLConfig.return_value = False
        sdk.NET_DVR_GetSTDAbility.return_value = False
        result = probe_sdk(sdk, 4, 1, True)
        self.assertIsNone(result["ptz_supported"])
        self.assertEqual(result["stream_paths"], ["/h264/ch1/main/av_stream"])
        self.assertEqual(sdk.NET_DVR_GetSTDAbility.call_args.args[:2], (4, 3619))
        sdk.NET_DVR_SetDVRConfig.assert_not_called()
        sdk.NET_DVR_PTZControl_Other.assert_not_called()

    async def test_probe_timeout_reaps_worker(self):
        worker = NS(
            returncode=None,
            communicate=AsyncMock(side_effect=TimeoutError),
            kill=Mock(),
            wait=AsyncMock(),
        )
        body = NativeProbeBody(
            provider="hcnetsdk",
            host="127.0.0.1",
            port=8000,
            user="admin",
            password="dummy",
        )
        with patch(
            "frigate.camera_events.sdk_manager.start_worker", return_value=worker
        ) as start:
            self.assertFalse((await probe(body))["success"])
            self.assertNotIn("dummy", str(start.call_args))
        worker.kill.assert_called_once()
        worker.wait.assert_awaited_once()

    async def test_isapi_absolute_preserves_position(self):
        sent = []

        async def handler(req):
            if req.method == "GET":
                return web.Response(
                    body=b"<PTZStatus><AbsoluteHigh><azimuth>55</azimuth><elevation>-20</elevation><absoluteZoom>15</absoluteZoom></AbsoluteHigh></PTZStatus>"
                )
            sent.append((req.path, await req.text()))
            return web.Response(status=204)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        async with TestServer(app) as server:
            driver = NativePTZ(camera(port=server.port))
            self.assertTrue(await driver.request("absolute_120"))
        self.assertEqual(sent[0][0], "/ISAPI/PTZCtrl/channels/3/absolute")
        self.assertIn("<azimuth>55</azimuth>", sent[0][1])
        self.assertIn("<elevation>-20</elevation>", sent[0][1])
        self.assertIn("<absoluteZoom>120</absoluteZoom>", sent[0][1])

    def test_native_sdk_zoom_units_and_position_fallback(self):
        sdk = Mock()
        sdk.NET_DVR_STDXMLConfig.return_value = False

        def read(session, code, channel, out, size, written):
            out._obj[:] = (
                [0, 0, 0, 0, 0x10, 0x250] if code == 294 else [0, 0x1750, 0x150, 0x120]
            )
            written._obj.value = size
            return True

        sdk.NET_DVR_GetDVRConfig.side_effect = read
        self.assertEqual(read_ptz(sdk, 1, 3, "zoom_range"), [10, 250])
        self.assertEqual(read_ptz(sdk, 1, 3, "zoom_status"), [1750, 150, 120])
        self.assertEqual(read_ptz(sdk, 1, 3, "status"), [1750, 150])
        position(sdk, 1, 3, "absolute_150")
        args = sdk.NET_DVR_SetDVRConfig.call_args.args
        self.assertEqual(args[:3], (1, 292, 3))
        self.assertEqual(list(args[3]._obj), [4, 0, 0, 0x150])
        self.assertFalse(position(sdk, 1, 3, "absolute_10000"))

    async def test_tracking_lens_and_feedback_loss(self):
        for source, mode in (("hikvision", "absolute"), ("hcnetsdk", "relative")):
            cam = camera(source, autotracking={"enabled": True, "zooming": mode})
            replies = {
                "capabilities": capabilities(CAPS),
                "presets": presets(PRESETS),
                "status": False,
                "zoom_range": [10, 110],
                "zoom_status": [40, 20, 30],
                "absolute_60": True,
                "move_relative_0.5_0_0.4": True,
            }
            driver = NativePTZ(cam, NS(route=1) if source == "hcnetsdk" else None)
            driver.request = AsyncMock(side_effect=replies.get)
            metrics = PTZMetrics(autotracker_enabled=True)
            tracker = TrackingControl(
                NS(loop=asyncio.get_running_loop(), cams={}),
                {"door": driver},
                {"door": metrics},
            )
            self.assertTrue(await tracker._init_onvif("door"))
            self.assertAlmostEqual(metrics.zoom_level.value, 0.2)
            self.assertEqual((metrics.min_zoom.value, metrics.max_zoom.value), (0, 1))
            if mode == "absolute":
                await tracker._zoom_absolute("door", 0.5, 1)
                driver.request.assert_awaited_with("absolute_60")
            else:
                await tracker._move_relative("door", 0.5, 0, 0.4, 1)
                driver.request.assert_awaited_with("move_relative_0.5_0_0.4")
            replies["zoom_status"] = [40, 20, 60]
            self.assertTrue(await tracker.moving("door"))
            self.assertAlmostEqual(metrics.zoom_level.value, 0.5)
            replies["zoom_status"] = None
            await tracker.get_camera_status("door")
            self.assertFalse(tracker.cams["door"]["init"])
            self.assertTrue(metrics.motor_stopped.is_set())
            replies["zoom_range"] = None
            self.assertFalse(await tracker._init_onvif("door"))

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
            self.assertIn("<pan>-57</pan>", requests[-8][2])
            self.assertIn("<pan>0</pan>", requests[-7][2])
            self.assertIn("<zoom>57</zoom>", requests[-6][2])
            self.assertIn("<focus>0</focus>", requests[-3][2])
            self.assertTrue(requests[-2][1].endswith("/3/presets/2/goto"))
            self.assertTrue(requests[-1][1].endswith("/3/position3D"))
            cam.enabled = False
            self.assertFalse(await driver.command("move_right"))

    async def test_safety_stop(self):
        driver = NativePTZ(camera())
        driver.request = AsyncMock(
            side_effect=lambda op: {"capabilities": ["pt"], "presets": {}}.get(op, True)
        )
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

    def create_tracker(self, source, request):
        cam = camera(source, autotracking={"enabled": True, "required_zones": ["yard"]})
        cam.onvif.autotracking.enabled_in_config = True
        cam.detect = NS(fps=5)
        sdk = NS(route=1) if source == "hcnetsdk" else None
        driver = NativePTZ(cam, sdk)
        driver.request = request
        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.config = NS(cameras={"door": cam})
        dispatcher.native_ptz = {"door": driver}
        dispatcher.onvif = NS(loop=asyncio.get_running_loop(), cams={})
        dispatcher.ptz_metrics = {"door": PTZMetrics(autotracker_enabled=True)}
        dispatcher.publish = Mock()
        dispatcher.config_updater = Mock()
        with patch("frigate.ptz.autotrack.CameraConfigUpdateSubscriber"):
            return PtzAutoTracker(
                dispatcher.config,
                dispatcher.onvif,
                dispatcher.ptz_metrics,
                dispatcher,
                threading.Event(),
            )

    async def test_native_fault_and_manual_recovery(self):
        for source in ("hikvision", "hcnetsdk"):
            with self.subTest(source=source):
                replies = {
                    "capabilities": capabilities(CAPS),
                    "presets": presets(PRESETS),
                    "status": False,
                    "move_relative_0.3_0": True,
                }
                request = AsyncMock(side_effect=replies.get)
                tracker = self.create_tracker(source, request)
                dispatcher = tracker.dispatcher
                control = tracker.onvif
                state = "door/ptz_autotracker/state"
                await asyncio.sleep(0)
                await control.pending["door"]
                self.assertTrue(tracker.autotracker_init["door"])
                worker = tracker.move_threads["door"]
                replies["status"] = None
                await control.get_camera_status("door")
                self.assertFalse(tracker.autotracker_init["door"])
                self.assertTrue(worker.cancelled())
                dispatcher.publish.assert_called_with(state, "OFF", retain=True)
                dispatcher.publish.assert_any_call(
                    "door/ptz_autotracker/active", "OFF", retain=False
                )

                # An unsuccessful retry must never acknowledge ON.
                dispatcher.publish.reset_mock()
                dispatcher._on_ptz_autotracker_command("door", "ON")
                await asyncio.sleep(0)
                await control.pending["door"]
                dispatcher.publish.assert_called_with(state, "OFF", retain=True)
                self.assertNotIn(
                    call(state, "ON", retain=True), dispatcher.publish.call_args_list
                )

                replies["status"] = False
                tracker._calibrate_camera = AsyncMock()
                settings = tracker.config.cameras["door"].onvif.autotracking
                settings.calibrate_on_startup = True
                settings.movement_weights = "0, 1, 0.1, 0.1, 0.5, 0"
                for _ in range(2):
                    dispatcher._on_ptz_autotracker_command("door", "ON")
                await asyncio.sleep(0)
                await control.pending["door"]
                self.assertTrue(tracker.autotracker_init["door"])
                self.assertTrue(tracker.ptz_metrics["door"].autotracker_enabled.value)
                dispatcher.publish.assert_called_with(state, "ON", retain=True)
                tracker._calibrate_camera.assert_not_called()
                self.assertEqual(tracker.move_coefficients["door"], [0.1, 0.5])
                self.assertEqual(request.await_args_list.count(call("capabilities")), 3)
                await control._move_relative("door", 0.3, 0, 0, 1)
                request.assert_awaited_with("move_relative_0.3_0")
                dispatcher._on_ptz_autotracker_command("door", "OFF")
                await asyncio.sleep(0)
                self.assertFalse(tracker.move_threads)
                dispatcher.publish.assert_called_with(state, "OFF", retain=True)

    async def test_native_startup_failure_can_retry_without_restarting(self):
        replies = {"capabilities": [], "presets": presets(PRESETS), "status": False}
        tracker = self.create_tracker("hikvision", AsyncMock(side_effect=replies.get))
        await asyncio.sleep(0)
        await tracker.onvif.pending["door"]
        events = tracker.config.cameras["door"].camera_events
        self.assertFalse(events._tracking_ready)
        tracker.dispatcher.publish.assert_called_with(
            "door/ptz_autotracker/state", "OFF", retain=True
        )
        replies["capabilities"] = capabilities(CAPS)
        tracker.dispatcher._on_ptz_autotracker_command("door", "ON")
        await asyncio.sleep(0)
        await tracker.onvif.pending["door"]
        self.assertTrue(events._tracking_ready)
        tracker.onvif.disable("door")
        self.assertFalse(events._tracking_ready)

    async def test_off_discards_inflight_preset_status(self):
        replies = {
            "capabilities": capabilities(CAPS),
            "presets": presets(PRESETS),
            "status": False,
        }
        request = AsyncMock(side_effect=replies.get)
        tracker = self.create_tracker("hikvision", request)
        await asyncio.sleep(0)
        await tracker.onvif.pending["door"]
        waiting = asyncio.Event()
        resume = asyncio.Event()

        async def read_status(operation):
            self.assertEqual(operation, "status")
            waiting.set()
            await resume.wait()
            return False

        request.side_effect = read_status
        move = asyncio.create_task(tracker.onvif._move_to_preset("door", "home"))
        await asyncio.wait_for(waiting.wait(), timeout=1)
        tracker.onvif.set_enabled("door", False)
        resume.set()
        await move
        self.assertNotIn(call("preset_2"), request.await_args_list)
        self.assertTrue(tracker.ptz_metrics["door"].motor_stopped.is_set())

    async def test_off_cancels_pending_initialization(self):
        tracker = self.create_tracker("hcnetsdk", AsyncMock(return_value=None))
        tracker.native_ptz["door"].sdk.route = None
        await asyncio.sleep(0)
        task = tracker.onvif.pending["door"]
        tracker.dispatcher._on_ptz_autotracker_command("door", "OFF")
        await asyncio.sleep(0)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(tracker.onvif.pending)
        self.assertFalse(tracker.autotracker_init["door"])
        tracker.dispatcher.publish.assert_called_with(
            "door/ptz_autotracker/state", "OFF", retain=True
        )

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
