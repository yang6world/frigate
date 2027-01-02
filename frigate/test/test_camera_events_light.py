"""Camera light discovery, permissions and confirmed state."""

import asyncio
import ctypes as ct
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from frigate.camera_events.inputs import BrokerInputs
from frigate.camera_events.light import current, isapi_light, options, update
from frigate.camera_events.lighting import CameraLights
from frigate.camera_events.metadata import parse_xml
from frigate.camera_events.onvif_light import (
    LampService,
    advertised,
    legacy_settings,
    onvif_light,
)
from frigate.camera_events.sdk_actions import Actions
from frigate.comms.mqtt import MqttClient
from frigate.comms.ws import _check_ws_authorization
from frigate.ptz.isapi import Isapi
from frigate.test.test_camera_events import config_for

CAPS = b'<SupplementLight><supplementLightMode opt="eventIntelligence,colorVuWhiteLight,irLight,close,other"/></SupplementLight>'
BODY = b'<SupplementLight xmlns="urn:test"><supplementLightMode>eventIntelligence</supplementLightMode><irLightBrightness>90</irLightBrightness><EventIntelligenceModeCfg><associatedVMDHuman>true</associatedVMDHuman></EventIntelligenceModeCfg></SupplementLight>'


class TestCameraLights(unittest.IsolatedAsyncioTestCase):
    def make(self, source):
        config = config_for(source, mqtt=True)
        dispatcher = NS(
            config=config,
            sdk_controls={"door": Mock()},
            publish=Mock(),
            onvif=NS(loop=asyncio.get_running_loop()),
        )
        return CameraLights(dispatcher)

    def test_invalid_legacy_host_does_not_block_startup(self):
        cfg = NS(host="camera:bad-port", user="admin", password="dummy")
        self.assertIsNone(legacy_settings(NS(onvif=cfg)))

    def test_mode_preserves_vendor_fields(self):
        self.assertEqual(options(CAPS), ["infrared", "white", "smart", "off"])
        for mode in options(CAPS):
            changed = update(BODY, mode)
            self.assertEqual(current(changed), mode)
            self.assertEqual(update(changed, "smart"), BODY)
        with self.assertRaises(ValueError):
            update(BODY, "eventIntelligence")
        with self.assertRaises(ValueError):
            update(b"<ResponseStatus/>", "white")

    async def test_digest_update_and_readback(self):
        body = BODY
        writes = []

        async def handler(req):
            nonlocal body
            if req.path.endswith("/capabilities"):
                return web.Response(body=CAPS)
            self.assertEqual(req.path, "/ISAPI/Image/channels/3/supplementLight")
            if req.method == "PUT":
                body = await req.read()
                writes.append(body)
                return web.Response(
                    body=b"<ResponseStatus><statusCode>1</statusCode></ResponseStatus>"
                )
            return web.Response(body=body)

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        async with TestServer(app) as server:
            client = Isapi(
                NS(
                    host="127.0.0.1",
                    port=server.port,
                    https=False,
                    user="admin",
                    password="dummy",
                    channel=3,
                )
            )
            self.assertEqual(await isapi_light(client, "light_state"), "smart")
            for mode in ("infrared", "white", "off", "smart"):
                self.assertEqual(await isapi_light(client, "light_" + mode), mode)
            with self.assertRaises(ValueError):
                await isapi_light(client, "light_auto")
        self.assertEqual(len(writes), 4)
        self.assertEqual(writes[-1], BODY)

    async def test_isapi_low_privilege_is_not_an_unsupported_mode(self):
        reason = "lowPrivilege"

        async def handler(req):
            if req.method == "PUT":
                return web.Response(
                    status=403,
                    body=(
                        f'<ResponseStatus xmlns="urn:test"><statusCode>4</statusCode>'
                        f"<subStatusCode>{reason}</subStatusCode></ResponseStatus>"
                    ).encode(),
                )
            return web.Response(
                body=CAPS if req.path.endswith("/capabilities") else BODY
            )

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        async with TestServer(app) as server:
            lights = self.make(
                f"{{mode: model, source: hikvision, host: 127.0.0.1, port: {server.port}, password: dummy}}"
            )
            lamp = lights.lamps["door"]
            lamp.online = True
            lamp.options = options(CAPS)
            lamp.mode = "smart"
            for reason, expected in (
                ("lowPrivilege", "permission"),
                ("notSupport", "failed"),
            ):
                await lights.change("door", "white")
                result = json.loads(lights.dispatcher.publish.call_args.args[1])
                self.assertEqual(result["error"], expected)
                self.assertTrue(result["failed"])
                self.assertTrue(result["available"])
                self.assertEqual(result["mode"], "smart")
                self.assertIsNone(result["pending"])
                self.assertEqual(result["options"], options(CAPS))

    async def test_sdk_permission_crosses_worker_and_clears_on_success(self):
        sdk = Mock()

        def exchange(session, request, response):
            inp, out = request._obj, response._obj
            if inp.url.startswith(b"PUT "):
                return 0
            data = CAPS if inp.url.endswith(b"/capabilities") else BODY
            ct.memmove(out.buffer, data, len(data))
            out.written = len(data)
            return 1

        sdk.NET_DVR_STDXMLConfig.side_effect = exchange
        sdk.NET_DVR_GetLastError.return_value = 13
        notify = Mock()
        actions = Actions(sdk, 9, "ffmpeg", notify)
        actions.channel = 1
        actions.respond(1, "light_white")
        notify.assert_called_once_with("ptz_reply", 1, {"error": "permission"})
        lights = self.make(
            "{mode: model, source: hcnetsdk, host: cam, password: dummy}"
        )
        lamp = lights.lamps["door"]
        lamp.online = True
        lamp.mode = "smart"
        lamp.options = options(CAPS)
        lamp.client.request = AsyncMock(
            side_effect=[notify.call_args.args[2], TimeoutError(), "white"]
        )
        await lights.change("door", "white")
        self.assertEqual(lamp.error, "permission")
        self.assertEqual(lamp.mode, "smart")
        await lights.change("door", "white")
        self.assertEqual(lamp.error, "timeout")
        await lights.change("door", "white")
        self.assertFalse(lamp.failed)
        self.assertIsNone(lamp.error)
        self.assertEqual(lamp.mode, "white")

    def test_sdk_existing_session_and_watchdog(self):
        body = BODY
        sdk = Mock()

        def exchange(session, request, response):
            nonlocal body
            self.assertEqual(session, 9)
            inp, out = request._obj, response._obj
            if inp.url.startswith(b"PUT "):
                body = ct.string_at(inp.data, inp.data_size)
                return 1
            data = CAPS if inp.url.endswith(b"/capabilities") else body
            ct.memmove(out.buffer, data, len(data))
            out.written = len(data)
            return 1

        sdk.NET_DVR_STDXMLConfig.side_effect = exchange
        notify = Mock()
        actions = Actions(sdk, 9, "ffmpeg", notify)
        actions.channel = 1
        actions.respond(12, "light_white")
        notify.assert_called_with("ptz_reply", 12, "white")
        self.assertEqual(body, update(BODY, "white"))
        actions.direction = 21
        actions.respond(13, "light_off")
        notify.assert_called_with("ptz_reply", 13, None)
        self.assertEqual(current(body), "white")
        sdk.NET_DVR_PTZControl_Other.assert_not_called()

    async def test_onvif_auxiliary_only(self):
        self.assertEqual(
            advertised(
                parse_xml(b"<Options><IrCutFilterModes>ON</IrCutFilterModes></Options>")
            ),
            {},
        )
        settings = NS(
            host="127.0.0.1", port=80, user="admin", password="dummy", https=False
        )
        point = LampService(settings, None)
        point.call = AsyncMock(
            side_effect=[
                parse_xml(b"<Capabilities/>"),
                parse_xml(
                    b"<Capabilities><PTZ><XAddr>/ptz</XAddr></PTZ><Media><XAddr>/media</XAddr></Media></Capabilities>"
                ),
                parse_xml(
                    b'<Nodes><PTZNode token="node"><AuxiliaryCommands>tt:IRLamp|Off</AuxiliaryCommands></PTZNode></Nodes>'
                ),
                parse_xml(
                    b'<ProfilesResponse><Profiles token="p1"><PTZConfiguration><NodeToken>node</NodeToken></PTZConfiguration></Profiles></ProfilesResponse>'
                ),
            ]
        )
        _, token, commands = await point.discover()
        self.assertEqual(token, "p1")
        self.assertEqual(commands, {"off": "tt:IRLamp|Off"})

    async def test_onvif_never_fabricates_state(self):
        commands = []

        async def handler(req):
            body = parse_xml(await req.read()).find("{*}Body")[0]
            if body.tag.endswith("SendAuxiliaryCommand"):
                commands.append(body.findtext("{*}AuxiliaryCommand"))
            return web.Response(
                body=b'<Envelope><Capabilities AuxiliaryCommands="tt:IRLamp|On tt:IRLamp|Off tt:IRLamp|Auto"/></Envelope>'
            )

        app = web.Application()
        app.router.add_post("/onvif/device_service", handler)
        async with TestServer(app) as server:
            settings = NS(
                host="127.0.0.1",
                port=server.port,
                user="admin",
                password="dummy",
                https=False,
            )
            self.assertEqual(await onvif_light(settings), ["infrared", "off"])
            self.assertIsNone(await onvif_light(settings, "infrared"))
            with self.assertRaises(ValueError):
                await onvif_light(settings, "white")
        self.assertEqual(commands, ["tt:IRLamp|On"])

    async def test_yi_model_mode_subscription_and_confirmed_state(self):
        lights = self.make("{mode: model, source: yi_mqtt, topic_prefix: yi/camera}")
        broker = BrokerInputs(lights.dispatcher.config)
        broker.lights = lights
        client = Mock()
        lights.mqtt = NS(connected=True, client=client)
        client.publish.return_value.rc = 0
        broker.connect(client)
        self.assertIn(("yi/camera/ir/state", 1), client.subscribe.call_args.args[0])

        def feed(suffix, value):
            broker._receive(
                client, None, NS(topic="yi/camera/" + suffix, payload=value)
            )

        feed("ir/state", b"AUTO")
        feed("availability", b"online")
        feed("capabilities/state", b'{"protocol":1,"controls":["ir"]}')
        await asyncio.sleep(0)
        lamp = lights.lamps["door"]
        self.assertEqual(lamp.options, ["infrared", "off"])
        self.assertEqual(lamp.mode, "auto")
        await lights.change("door", "smart")
        client.publish.assert_not_called()
        task = asyncio.create_task(lights.change("door", "infrared"))
        await asyncio.sleep(0)
        client.publish.assert_called_once_with(
            "yi/camera/ir/set", "ON", qos=0, retain=False
        )
        await lights.change("door", "off")
        feed("control/result", b"confirmed_config")
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertEqual(lamp.mode, "auto")
        feed("ir/state", b"ON")
        await task
        self.assertEqual(lamp.mode, "infrared")
        self.assertIsNone(lamp.pending)
        broker.disconnect()
        await asyncio.sleep(0)
        self.assertFalse(lamp.online)
        self.assertFalse(lamp.options)
        self.assertTrue(broker.reports.empty())

    async def test_no_optimistic_state_or_unadvertised_write(self):
        lights = self.make(
            "{mode: model, source: hcnetsdk, host: cam, password: dummy}"
        )
        self.assertTrue(
            lights.dispatcher.config.cameras["door"].camera_events.sdk_enabled
        )
        lamp = lights.lamps["door"]
        lamp.online = True
        lamp.options = ["infrared", "off"]
        lamp.mode = "infrared"
        lamp.client.request = AsyncMock(return_value=None)
        await lights.change("door", "white")
        lamp.client.request.assert_not_awaited()
        await lights.change("door", "off")
        self.assertTrue(lamp.failed)
        self.assertEqual(lamp.mode, "infrared")
        self.assertEqual(
            json.loads(lights.dispatcher.publish.call_args.args[1])["mode"], "infrared"
        )
        lights.dispatcher.config.cameras["door"].enabled = False
        await lights.change("door", "off")
        lamp.client.request.assert_awaited_once()

    def test_only_admin_and_no_retained_replay(self):
        for role in ("admin", "viewer", "custom"):
            self.assertEqual(
                _check_ws_authorization(
                    "door/light/set", role, ",", {"custom": ["door"]}, {"door"}
                ),
                role == "admin",
            )
        mqtt = Mock()
        MqttClient._on_message(
            mqtt,
            None,
            None,
            NS(topic="frigate/door/light/set", retain=True, payload=b"white"),
        )
        mqtt._callback_queue.put.assert_not_called()
