"""Adapt native camera positioning to Frigate's tracked-object movement loop."""

import asyncio
import logging
import time
from collections import ChainMap

logger = logging.getLogger(__name__)


class TrackingControl:
    def __init__(self, onvif, native, metrics):
        self.original = onvif
        self.native = native
        self.metrics = metrics
        self.loop = onvif.loop
        self.cams = ChainMap({name: {"init": False} for name in native}, onvif.cams)
        self.deadlines = {}
        self.positions = {}
        self.stable = {}
        self.await_change = set()

    async def moving(self, name):
        status = await self.native[name].request("status")
        if not isinstance(status, list):
            return status
        previous = self.positions.get(name)
        self.positions[name] = status
        if previous != status:
            self.await_change.discard(name)
            self.stable[name] = 0
            return True
        if name in self.await_change:
            return True
        self.stable[name] += 1
        return self.stable[name] < 2

    async def _init_onvif(self, name):
        if name not in self.native:
            return await self.original._init_onvif(name)
        control = self.native[name]
        if control.sdk:
            # The SDK supervisor starts after the tracker constructor returns.
            for _ in range(300):
                if control.sdk.route is not None:
                    break
                await asyncio.sleep(0.25)
            else:
                return False
        info = await control.info()
        preset = control.settings.autotracking.return_preset.lower()
        if (
            preset
            and preset not in control.names
            and preset not in {str(i) for i in control.names.values()}
        ):
            logger.warning("Unknown tracking return preset for %s", name)
            return False
        if "pt-r-fov" not in info["features"] or await self.moving(name) is None:
            logger.warning(
                "Native tracking needs 3D positioning and motion feedback for %s", name
            )
            return False
        self.cams[name].update(info, init=True)
        return True

    async def get_service_capabilities(self, name):
        if name not in self.native:
            return await self.original.get_service_capabilities(name)
        return self.cams[name]["init"]

    def disable(self, name):
        camera = self.native[name].camera
        camera.onvif.autotracking.enabled = False
        metrics = self.metrics[name]
        metrics.autotracker_enabled.value = False
        metrics.stop_time.value = metrics.frame_time.value
        metrics.motor_stopped.set()
        metrics.tracking_active.clear()
        self.cams[name]["init"] = False
        logger.warning("Disabling native autotracking after lost feedback for %s", name)

    async def get_camera_status(self, name):
        if name not in self.native:
            return await self.original.get_camera_status(name)
        metrics = self.metrics[name]
        await asyncio.sleep(0.1)
        moving = await self.moving(name)
        if moving is None or (
            moving
            and time.monotonic()
            > self.deadlines.setdefault(name, time.monotonic() + 12)
        ):
            self.disable(name)
        elif moving:
            if metrics.motor_stopped.is_set():
                metrics.start_time.value = metrics.frame_time.value
                metrics.stop_time.value = 0
                metrics.motor_stopped.clear()
        else:
            self.deadlines.pop(name, None)
            if not metrics.motor_stopped.is_set():
                metrics.stop_time.value = metrics.frame_time.value
                metrics.motor_stopped.set()

    async def move(self, name, command):
        control = self.native[name]
        if not control.camera.onvif.autotracking.enabled or not self.cams[name]["init"]:
            return
        state = await self.moving(name)
        if state is True:
            await self.get_camera_status(name)
            return
        if state is None or not await control.command(command):
            self.disable(name)
            return
        if name in self.positions and not command.startswith("preset_"):
            self.await_change.add(name)
        self.stable[name] = 0
        self.deadlines[name] = time.monotonic() + 12
        metrics = self.metrics[name]
        metrics.start_time.value = metrics.frame_time.value
        metrics.stop_time.value = 0
        metrics.motor_stopped.clear()

    async def _move_relative(self, name, pan, tilt, zoom, speed):
        if name not in self.native:
            return await self.original._move_relative(name, pan, tilt, zoom, speed)
        if pan or tilt:
            await self.move(name, f"move_relative_{pan}_{tilt}")

    async def _move_to_preset(self, name, preset):
        if name not in self.native:
            return await self.original._move_to_preset(name, preset)
        if preset:
            await self.move(name, "preset_" + preset)

    async def _zoom_absolute(self, name, zoom, speed):
        if name not in self.native:
            return await self.original._zoom_absolute(name, zoom, speed)
