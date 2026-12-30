"""Per-camera controller on Frigate's PTZ event loop."""

import asyncio
import logging
import time

import aiohttp

from .hikvision import DIRECTIONS, validate
from .isapi import Isapi

logger = logging.getLogger(__name__)


class NativePTZ:
    def __init__(self, camera, sdk=None):
        self.camera = camera
        self.settings = camera.camera_events
        self.sdk = sdk
        if self.settings.control_provider == "hcnetsdk" and sdk is None:
            raise ValueError("Missing shared SDK control")
        self.transport = sdk if sdk is not None else Isapi(self.settings)
        self.features = ["pt"]
        self.names = {}
        self.expires = 0
        self.lock = asyncio.Lock()
        self.discovery = asyncio.Lock()
        self.timer = None
        self.current = None
        self.route = None
        self.sequence = 0

    async def request(self, operation):
        try:
            return await self.transport.request(operation)
        except (aiohttp.ClientError, OSError, ValueError):
            logger.warning("PTZ request failed for %s", self.camera.name)
            return None

    async def info(self):
        async with self.discovery:
            route = self.sdk.route if self.sdk else None
            if self.expires <= time.monotonic() or self.route != route:
                reported = await self.request("capabilities")
                features = {"pt"} if reported is None else set(reported)
                if self.settings.ptz_zoom and reported != []:
                    features.add("zoom")
                if self.settings.ptz_focus and reported != []:
                    features.add("focus")
                self.names = (
                    (await self.request("presets") or {}) if reported != [] else {}
                )
                self.features = sorted(features)
                self.route = route
                self.expires = time.monotonic() + 30
            return {
                "name": self.camera.name,
                "features": self.features,
                "presets": list(self.names),
                "profiles": [],
            }

    async def _stop(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.sdk:
            return self.sdk.ptz("stop")
        if not self.current:
            return True
        if not await self.request(
            "focus_stop" if self.current.startswith("focus_") else "stop"
        ):
            return False
        self.current = None
        return True

    def schedule_stop(self, delay):
        if self.timer:
            self.timer.cancel()
        self.timer = asyncio.get_running_loop().call_later(
            delay, lambda: asyncio.create_task(self.command("stop"))
        )

    async def command(self, command, *, tracking_zoom=False):
        self.sequence += 1
        seq = self.sequence
        if command != "stop":
            if not self.camera.enabled:
                return False
            if self.expires <= time.monotonic() or (
                self.sdk and self.route != self.sdk.route
            ):
                await self.info()
            if tracking_zoom:
                if "pt-r-fov" not in self.features or not {
                    "zoom",
                    "zoom-a",
                }.intersection(self.features):
                    return False
            else:
                command = validate(command, self.features, self.names)
            if not command or seq != self.sequence:
                return False
        async with self.lock:
            if command == "stop":
                for _ in range(3):
                    if await self._stop():
                        return True
                logger.error("PTZ STOP failed for %s", self.camera.name)
                return False
            if seq != self.sequence or not self.camera.enabled:
                return False
            if self.sdk:
                if command in DIRECTIONS:
                    return self.sdk.ptz(command)
                return bool(await self.request(command))
            if not await self._stop():
                self.schedule_stop(0.2)
                return False
            if seq != self.sequence:
                return False
            if command in DIRECTIONS:
                self.current = command
                self.schedule_stop(2)
            ok = await self.request(command)
            if not ok and self.current:
                self.schedule_stop(0)
            return bool(ok)

    async def dispatch(self, command):
        if command == "init":
            await self.info()
            return
        if not await self.command(command):
            logger.warning("PTZ command unavailable for %s", self.camera.name)


def native_controllers(config, controls):
    return {
        name: NativePTZ(camera, controls.get(name))
        for name, camera in config.cameras.items()
        if camera.enabled_in_config
        and camera.camera_events.control_provider in ("isapi", "hcnetsdk")
    }
