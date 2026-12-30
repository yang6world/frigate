"""Serialize per-camera light changes on the existing camera control loop."""

import asyncio
import json
import logging
from dataclasses import dataclass, field

import aiohttp

from frigate.ptz.isapi import Isapi

from .light import HIK_MODES, isapi_light
from .onvif_light import legacy_settings, onvif_light

logger = logging.getLogger(__name__)
YI_MODES = {"infrared": "ON", "off": "OFF"}
YI_TOPICS = ("availability", "capabilities/state", "ir/state", "control/result")


@dataclass
class Lamp:
    settings: object
    client: object = None
    options: list[str] = field(default_factory=list)
    mode: str | None = None
    online: bool = False
    error: str | None = None
    pending: str | None = None
    confirmation: asyncio.Future | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def failed(self) -> bool:
        return self.error is not None

    async def request(self, action):
        if self.settings.source == "hcnetsdk":
            result = await self.client.request(action)
            if result == {"error": "permission"}:
                raise PermissionError("Camera configuration permission denied")
            return result
        if self.settings.source == "onvif":
            target = None if action == "light_info" else action.removeprefix("light_")
            return await onvif_light(self.settings, target)
        return await isapi_light(self.client, action)


class CameraLights:
    def __init__(self, dispatcher):
        self.dispatcher = dispatcher
        self.loop = dispatcher.onvif.loop
        self.lamps = {}
        self.tasks = set()
        self.mqtt = None
        self.closed = False
        for name, camera in dispatcher.config.cameras.items():
            if not camera.enabled_in_config:
                continue
            settings = camera.camera_events
            if settings.source == "frigate":
                settings = legacy_settings(camera)
                if not settings:
                    continue
            elif settings.light_configured is not True:
                continue
            lamp = Lamp(settings)
            if settings.source == "hikvision":
                lamp.client = Isapi(settings)
            elif settings.source == "hcnetsdk":
                lamp.client = dispatcher.sdk_controls[name]
            self.lamps[name] = lamp

    def enabled(self, name):
        camera = self.dispatcher.config.cameras.get(name)
        return bool(camera and camera.enabled)

    def schedule(self, func, *args):
        if not self.closed:
            self.loop.call_soon_threadsafe(func, *args)

    def spawn(self, func, *args):
        if not self.closed:
            task = asyncio.create_task(func(*args))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    def start(self):
        for name, lamp in self.lamps.items():
            if lamp.settings.source != "yi_mqtt":
                self.schedule(self.spawn, self.monitor, name)

    async def close(self):
        self.closed = True
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def publish(self, name):
        lamp = self.lamps[name]
        payload = {
            "options": lamp.options,
            "mode": lamp.mode,
            "available": lamp.online and bool(lamp.options) and self.enabled(name),
            "pending": lamp.pending,
            "failed": lamp.failed,
            "error": lamp.error,
        }
        self.dispatcher.publish(f"{name}/light/state", json.dumps(payload), retain=True)

    def replay(self):
        for name in self.lamps:
            self.schedule(self.publish, name)

    async def monitor(self, name):
        lamp = self.lamps[name]
        while True:
            delay = 10
            async with lamp.lock:
                before = (lamp.options, lamp.online, lamp.mode)
                if not self.enabled(name):
                    lamp.online = False
                elif lamp.settings.source == "hcnetsdk" and lamp.client.route is None:
                    lamp.online = False
                    delay = 2
                else:
                    try:
                        async with asyncio.timeout(15):
                            if not lamp.online or lamp.settings.source == "onvif":
                                modes = await lamp.request("light_info")
                                if modes is None:
                                    raise OSError("Light query unavailable")
                                lamp.options = [v for v in modes if v in HIK_MODES]
                            if not lamp.options or lamp.settings.source == "onvif":
                                delay = 300
                            else:
                                lamp.mode = await lamp.request("light_state")
                                if lamp.mode is None:
                                    raise OSError("Unknown light state")
                                delay = 30
                            lamp.online = bool(lamp.options)
                    except (OSError, ValueError, aiohttp.ClientError) as error:
                        lamp.online = False
                        if getattr(error, "status", None) == 401 or getattr(
                            lamp.client, "rejected", False
                        ):
                            self.publish(name)
                            return
                if before != (lamp.options, lamp.online, lamp.mode):
                    self.publish(name)
            await asyncio.sleep(delay)

    def command(self, name, value):
        if name in self.lamps and isinstance(value, str) and value in HIK_MODES:
            self.schedule(self.spawn, self.change, name, value)

    async def change(self, name, mode):
        lamp = self.lamps[name]
        if lamp.pending:
            return
        async with lamp.lock:
            if not self.enabled(name) or not lamp.online or mode not in lamp.options:
                return
            lamp.error = None
            lamp.pending = mode
            self.publish(name)
            try:
                async with asyncio.timeout(15):
                    if lamp.settings.source == "yi_mqtt":
                        await self.change_yi(lamp, mode)
                    else:
                        actual = await lamp.request("light_" + mode)
                        if lamp.settings.source != "onvif":
                            if actual != mode:
                                raise ValueError("Light change not confirmed")
                            lamp.mode = actual
            except PermissionError:
                lamp.error = "permission"
            except TimeoutError:
                lamp.error = "timeout"
            except (OSError, ValueError, aiohttp.ClientError):
                lamp.error = "failed"
            finally:
                if lamp.failed:
                    logger.warning("Light change for %s failed (%s)", name, lamp.error)
                lamp.pending = None
                lamp.confirmation = None
                self.publish(name)

    async def change_yi(self, lamp, mode):
        if not self.mqtt or not self.mqtt.connected:
            raise OSError("MQTT unavailable")
        if lamp.mode == mode:
            return
        lamp.confirmation = asyncio.get_running_loop().create_future()
        sent = self.mqtt.client.publish(
            f"{lamp.settings.topic_prefix}/ir/set", YI_MODES[mode], qos=0, retain=False
        )
        try:
            if sent.rc or not await asyncio.wait_for(lamp.confirmation, 8):
                raise OSError("Yi light command not confirmed")
        except TimeoutError:
            lamp.mode = None
            raise

    def yi_update(self, name, suffix, payload):
        lamp = self.lamps.get(name)
        if not lamp or lamp.settings.source != "yi_mqtt":
            return
        failed = False
        if suffix == "availability":
            lamp.online = payload == b"online"
            if not lamp.online:
                failed = True
                lamp.mode = None
                lamp.options = []
        elif suffix == "capabilities/state":
            try:
                data = json.loads(payload)
            except (ValueError, RecursionError):
                data = None
            supported = (
                isinstance(data, dict)
                and type(data.get("protocol")) is int
                and data["protocol"] == 1
                and isinstance(data.get("controls"), list)
                and "ir" in data["controls"]
            )
            lamp.options = list(YI_MODES) if supported else []
            failed = not supported
        elif suffix == "ir/state":
            lamp.mode = {b"ON": "infrared", b"OFF": "off", b"AUTO": "auto"}.get(payload)
        elif suffix == "control/result":
            failed = payload in (
                b"rejected",
                b"state_unavailable",
                b"ipc_failed",
                b"not_confirmed",
                b"persist_failed",
            )
        if (
            lamp.confirmation
            and not lamp.confirmation.done()
            and (failed or (suffix == "ir/state" and lamp.mode == lamp.pending))
        ):
            lamp.confirmation.set_result(not failed)
        self.publish(name)
