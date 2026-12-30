"""Adapt native camera positioning to Frigate's tracked-object movement loop."""

import asyncio
import logging
import time
from collections import ChainMap

logger = logging.getLogger(__name__)


class TrackingControl:
    def __init__(self, onvif, native, metrics, tracker=None):
        self.tracker = tracker
        self.pending: dict[str, asyncio.Task] = {}
        self.original = onvif
        self.native = native
        self.metrics = metrics
        self.loop = onvif.loop
        self.cams = ChainMap({name: {"init": False} for name in native}, onvif.cams)
        self.deadlines = {}
        self.positions = {}
        self.stable = {}
        self.await_change = set()

    def set_enabled(self, name, enabled, startup=False):
        """Serialize native startup and MQTT toggles on the PTZ loop."""
        if not enabled:
            self.disable(name)
            return
        if name in self.pending:
            return
        if self.cams[name]["init"] and self.tracker.autotracker_init.get(name):
            self.tracker.dispatcher.publish_autotracker_state(name, "ON")
            return
        self.pending[name] = asyncio.create_task(self._setup(name, startup))

    async def _setup(self, name, startup):
        camera = self.native[name].camera
        try:
            # A previous failure may have cached an empty capability response.
            self.native[name].expires = 0
            # Calibration writes comma-separated weights back to the live config.
            tracking = camera.onvif.autotracking
            if isinstance(tracking.movement_weights, str):
                tracking.movement_weights = tracking.validate_weights(
                    tracking.movement_weights
                )
            await self.tracker._autotracker_setup(camera, name, startup=startup)
            if not self.cams[name]["init"] or not self.tracker.autotracker_init[name]:
                if name in self.pending:
                    self.disable(name)
                return
            camera.onvif.autotracking.enabled = True
            camera.camera_events._tracking_ready = True
            self.metrics[name].autotracker_enabled.value = True
            self.tracker.dispatcher.publish_autotracker_state(name, "ON")
        except Exception:
            logger.exception("Failed to initialize native tracking for %s", name)
            self.disable(name)
        finally:
            if self.pending.get(name) is asyncio.current_task():
                self.pending.pop(name)

    async def moving(self, name):
        session = self.cams[name]
        lens = session.get("lens")
        status = await self.native[name].request("zoom_status" if lens else "status")
        if session is not self.cams[name]:
            return None
        if lens:
            if not isinstance(status, list) or len(status) != 3:
                return None
            low, high = lens
            if not low <= status[2] <= high:
                return None
            self.metrics[name].zoom_level.value = (status[2] - low) / (high - low)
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
        mode = control.settings.autotracking.zooming
        if mode != "disabled":
            lens = await control.request("zoom_range")
            if (
                not {"zoom", "zoom-a"}.intersection(info["features"])
                or (mode == "relative" and "zoom-r" not in info["features"])
                or not lens
            ):
                logger.warning("No verified native %s zoom range for %s", mode, name)
                return False
            info = dict(
                info, lens=lens, absolute_zoom_range={"XRange": {"Min": 0, "Max": 1}}
            )
            self.cams[name].update(info)
            if await self.moving(name) is None:
                logger.warning("No native zoom feedback for %s", name)
                return False
            # Frigate computes the absolute step from these limits before
            # calibration. Saved movement weights can override them at setup.
            self.metrics[name].min_zoom.value = 0
            self.metrics[name].max_zoom.value = 1
            # Seed the first comparison before calibration or a tracking move.
            self.stable[name] = 1
        self.cams[name].update(info, init=True)
        return True

    async def get_service_capabilities(self, name):
        if name not in self.native:
            return await self.original.get_service_capabilities(name)
        return self.cams[name]["init"]

    def disable(self, name):
        task = self.pending.pop(name, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        self.deadlines.pop(name, None)
        self.positions.pop(name, None)
        self.stable.pop(name, None)
        self.await_change.discard(name)
        self.cams[name] = {"init": False}
        camera = self.native[name].camera
        camera.camera_events._tracking_ready = False
        camera.onvif.autotracking.enabled = False
        metrics = self.metrics[name]
        metrics.autotracker_enabled.value = False
        metrics.start_time.value = 0
        metrics.stop_time.value = metrics.frame_time.value
        metrics.motor_stopped.set()
        metrics.tracking_active.clear()
        if self.tracker is not None:
            self.tracker.autotracker_init[name] = False
            self.tracker.calibrating[name] = False
            if worker := self.tracker.move_threads.pop(name, None):
                worker.cancel()
            self.tracker.dispatcher.publish(
                f"{name}/ptz_autotracker/active", "OFF", retain=False
            )
            self.tracker.dispatcher.publish_autotracker_state(name, "OFF")

    async def get_camera_status(self, name):
        if name not in self.native:
            return await self.original.get_camera_status(name)
        metrics = self.metrics[name]
        session = self.cams[name]
        await asyncio.sleep(0.1)
        if session is not self.cams[name]:
            return
        moving = await self.moving(name)
        if session is not self.cams[name]:
            return
        if moving is None or (
            moving
            and time.monotonic()
            > self.deadlines.setdefault(name, time.monotonic() + 12)
        ):
            logger.warning("Lost native tracking feedback for %s", name)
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
        session = self.cams[name]
        if not control.camera.onvif.autotracking.enabled or not session["init"]:
            return
        state = await self.moving(name)
        # OFF or a restart may have invalidated an in-flight status request.
        if session is not self.cams[name]:
            return
        if state is True:
            await self.get_camera_status(name)
            return
        absolute = command.startswith("absolute_")
        if (
            absolute
            and state is not None
            and self.positions[name][2] == int(command[9:])
        ):
            return
        moved = state is not None and await control.command(
            command, tracking_zoom=absolute
        )
        if session is not self.cams[name]:
            return
        if not moved:
            logger.warning("Native tracking move failed for %s", name)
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
        if zoom and self.cams[name].get("lens"):
            await self.move(name, f"move_relative_{pan}_{tilt}_{zoom}")
        elif pan or tilt:
            await self.move(name, f"move_relative_{pan}_{tilt}")

    async def _move_to_preset(self, name, preset):
        if name not in self.native:
            return await self.original._move_to_preset(name, preset)
        if preset:
            await self.move(name, "preset_" + preset)

    async def _zoom_absolute(self, name, zoom, speed):
        if name not in self.native:
            return await self.original._zoom_absolute(name, zoom, speed)
        if (lens := self.cams[name].get("lens")) and 0 <= zoom <= 1:
            low, high = lens
            await self.move(name, f"absolute_{round(low + zoom * (high - low))}")
