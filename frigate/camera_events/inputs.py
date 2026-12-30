"""Collect alarm reports without blocking the video or MQTT threads."""

import asyncio
import logging
import queue
import threading
from dataclasses import dataclass, field
from time import monotonic, time
from typing import TYPE_CHECKING

import aiohttp

from . import backchannel, isapi, onvif, sdk_manager
from .controls import Controls
from .debug import Diagnostics
from .discovery import Catalog, keys
from .lighting import YI_TOPICS
from .metadata import Box
from .yi_mqtt import TOPICS, YiState

BROKER_TOPICS = set(TOPICS).union(YI_TOPICS)

if TYPE_CHECKING:
    from paho.mqtt.client import Client, MQTTMessage

    from frigate.config import FrigateConfig
    from frigate.config.camera.camera_events import CameraEventsConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Report:
    """An input edge. None means connectivity was lost, not an OFF event."""

    camera: str
    rule: str
    label: str
    active: bool | None
    received: float = field(default_factory=time)
    clock: float = field(default_factory=monotonic)
    box: Box | None = None
    retained: bool = False


class BrokerInputs:
    """Use Frigate's existing paho connection and reconnect lifecycle."""

    def __init__(self, config: "FrigateConfig") -> None:
        self.enabled = any(
            camera.enabled_in_config and camera.camera_events.receives
            for camera in config.cameras.values()
        )
        self.routes = {
            camera.camera_events.topic_prefix: name
            for name, camera in config.cameras.items()
            if camera.enabled_in_config
            and camera.camera_events.source == "yi_mqtt"
            and (camera.camera_events.receives or camera.camera_events.light_configured)
        }
        self.alarm_routes = {
            n for n in self.routes.values() if config.cameras[n].camera_events.receives
        }
        self.lights = None
        self.catalog = Catalog()
        self.debug = Diagnostics()
        self.states: dict[str, YiState] = {}
        self.reports: queue.SimpleQueue[Report] = queue.SimpleQueue()

    def connect(self, client: "Client") -> None:
        """Subscribe to exact read-only topics after each broker connection."""
        if self.enabled:
            self.reports.put(Report("", "sync", "", None))
        for prefix, name in self.routes.items():
            self.debug.connection(name, "connecting")
            self.states[name] = YiState()
            suffixes = set(TOPICS) if name in self.alarm_routes else set()
            if self.lights:
                suffixes.update(YI_TOPICS)
            topics = [(f"{prefix}/{suffix}", 1) for suffix in sorted(suffixes)]
            if not topics:
                continue
            for topic, _ in topics:
                client.message_callback_add(topic, self._receive)
            client.subscribe(topics)

    def disconnect(self) -> None:
        """Invalidate snapshots while allowing a short reconnect grace period."""
        for camera in self.states:
            self.debug.connection(camera, "offline")
            if self.lights:
                self.lights.schedule(
                    self.lights.yi_update, camera, "availability", b"offline"
                )
            if camera in self.alarm_routes:
                self.reports.put(Report(camera, "yi", "motion", None))
        self.states.clear()

    def _receive(
        self, client: "Client", userdata: object, message: "MQTTMessage"
    ) -> None:
        for suffix in BROKER_TOPICS:
            if message.topic.endswith("/" + suffix):
                camera = self.routes.get(message.topic[: -len(suffix) - 1])
                if camera is None or camera not in self.states:
                    return
                if self.lights and suffix in YI_TOPICS:
                    self.lights.schedule(
                        self.lights.yi_update, camera, suffix, message.payload
                    )
                if camera not in self.alarm_routes or suffix not in TOPICS:
                    return
                self.debug.record(camera, suffix, message.payload)
                state = self.states[camera]
                before = state.motion
                if suffix == "motion_alert/state":
                    state.retained = getattr(message, "retain", False) is True
                state.receive(suffix, message.payload)
                self.debug.connection(
                    camera,
                    "online"
                    if state.motion is not None
                    else ("connecting" if state.online else "offline"),
                )
                if suffix == "capabilities/state" and state.supported:
                    self.catalog.add(camera, {"motion"})
                if state.motion is True:
                    self.catalog.add(camera, {"motion"}, observed=True)
                fresh = (
                    suffix == "motion_alert/state"
                    and state.motion is True
                    and not state.retained
                )
                if before != state.motion or fresh:
                    self.reports.put(
                        Report(
                            camera,
                            "yi",
                            "motion",
                            state.motion,
                            retained=state.retained,
                        )
                    )
                return


class NetworkInputs(threading.Thread):
    """Run asynchronous ISAPI streams and supervise a single SDK process."""

    def __init__(
        self,
        config: "FrigateConfig",
        reports: queue.SimpleQueue[Report],
        controls: dict[str, Controls],
        catalog: Catalog | None = None,
        debug: Diagnostics | None = None,
    ):
        super().__init__(name="camera_events", daemon=True)
        self.config = config
        self.controls = controls
        self.catalog = catalog or Catalog()
        self.debug = debug or Diagnostics()
        for name, control in self.controls.items():
            control.debug = self.debug
            control.on_status = lambda status, n=name: self.connection(n, status)
        self.disconnected: set[str] = set()
        self.reports = reports
        self.closing = threading.Event()

    def run(self) -> None:
        """Run all camera transports on one event loop."""
        asyncio.run(self._run())

    async def _run(self) -> None:
        tasks = [
            asyncio.create_task(self._listen(name, camera.camera_events))
            for name, camera in list(self.config.cameras.items())
            if camera.enabled_in_config
            and camera.camera_events.source in ("hikvision", "onvif")
            and camera.camera_events.receives
        ]
        if self.controls:
            tasks.extend(
                asyncio.create_task(backchannel.serve(name, control))
                for name, control in self.controls.items()
                if control.config.camera_events.talk
            )
            tasks.append(
                asyncio.create_task(sdk_manager.run(self.controls, self._report))
            )
        if not tasks:
            return
        while not self.closing.is_set():
            await asyncio.sleep(0.25)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def connection(self, name, status):
        self.debug.connection(name, status)
        if status == "online":
            if name in self.disconnected:
                self.disconnected.remove(name)
                self.reports.put(Report(name, "__restore", "", None))
        elif status in ("offline", "rejected") and name not in self.disconnected:
            self.disconnected.add(name)
            self.reports.put(Report(name, "__lost", "", None))

    def _report(
        self, name: str, rule: str, label: str, active: bool, box: Box | None = None
    ) -> None:
        if rule == "__capability":
            self.catalog.add(name, [label])
            return
        if active:
            self.catalog.add(name, keys(rule, label), observed=True)
        self.reports.put(Report(name, rule, label, active, box=box))

    async def _listen(self, name: str, settings: "CameraEventsConfig") -> None:
        provider = onvif if settings.source == "onvif" else isapi
        delay = 2
        while not self.closing.is_set():
            try:
                async for item in provider.stream(
                    settings,
                    ready=lambda: self.connection(name, "online"),
                    capture=lambda kind, data: self.debug.record(name, kind, data),
                ):
                    delay = 2
                    self._report(name, *item)
            except aiohttp.ClientResponseError as error:
                code = error.status
                logger.warning("Camera %s alarm connection error %s", name, code)
                if code in (401, 403):
                    self.connection(name, "rejected")
                    logger.error("Check credentials for %s and restart Frigate", name)
                    return
            except Exception as error:  # noqa: BLE001
                # Unexpected device payloads must not terminate the subscription.
                logger.warning(
                    "Alarm stream interrupted for %s (%s)", name, type(error).__name__
                )
            self.connection(name, "offline")
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)
