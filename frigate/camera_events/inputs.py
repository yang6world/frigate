"""Collect alarm reports without blocking the video or MQTT threads."""

import asyncio
import logging
import queue
import threading
from dataclasses import dataclass, field
from time import monotonic, time
from typing import TYPE_CHECKING

import aiohttp

from . import ezviz, isapi
from .controls import Controls
from .hcnetsdk import SDKError
from .yi_mqtt import TOPICS, YiState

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


class BrokerInputs:
    """Use Frigate's existing paho connection and reconnect lifecycle."""

    def __init__(self, config: "FrigateConfig") -> None:
        self.enabled = any(
            camera.enabled_in_config and camera.camera_events.external
            for camera in config.cameras.values()
        )
        self.routes = {
            camera.camera_events.topic_prefix: name
            for name, camera in config.cameras.items()
            if camera.enabled_in_config and camera.camera_events.source == "yi_mqtt"
        }
        self.states: dict[str, YiState] = {}
        self.reports: queue.SimpleQueue[Report] = queue.SimpleQueue()

    def connect(self, client: "Client") -> None:
        """Subscribe to exact read-only topics after each broker connection."""
        if self.enabled:
            self.reports.put(Report("", "sync", "", None))
        for prefix, name in self.routes.items():
            self.states[name] = YiState()
            topics = [(f"{prefix}/{suffix}", 1) for suffix in TOPICS]
            for topic, _ in topics:
                client.message_callback_add(topic, self._receive)
            client.subscribe(topics)

    def disconnect(self) -> None:
        """Invalidate snapshots while allowing a short reconnect grace period."""
        for camera in self.states:
            self.reports.put(Report(camera, "yi", "motion", None))
        self.states.clear()

    def _receive(
        self, client: "Client", userdata: object, message: "MQTTMessage"
    ) -> None:
        for suffix in TOPICS:
            if message.topic.endswith("/" + suffix):
                camera = self.routes.get(message.topic[: -len(suffix) - 1])
                if camera is None or camera not in self.states:
                    return
                state = self.states[camera]
                before = state.motion
                state.receive(suffix, message.payload)
                if before != state.motion:
                    self.reports.put(Report(camera, "yi", "motion", state.motion))
                return


class NetworkInputs(threading.Thread):
    """Run asynchronous ISAPI streams and isolated SDK workers."""

    def __init__(
        self,
        config: "FrigateConfig",
        reports: queue.SimpleQueue[Report],
        controls: dict[str, Controls],
    ):
        super().__init__(name="camera_events", daemon=True)
        self.config = config
        self.controls = controls
        self.reports = reports
        self.closing = threading.Event()

    def run(self) -> None:
        """Run all camera transports on one event loop."""
        asyncio.run(self._run())

    async def _run(self) -> None:
        tasks = {
            name: asyncio.create_task(self._listen(name, camera.camera_events))
            for name, camera in list(self.config.cameras.items())
            if camera.enabled_in_config
            and (camera.camera_events.source == "hikvision" or name in self.controls)
        }
        if not tasks:
            return
        while not self.closing.is_set():
            await asyncio.sleep(0.25)
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def _listen(self, name: str, settings: "CameraEventsConfig") -> None:
        delay = 2
        while not self.closing.is_set():
            try:
                stream = (
                    isapi.stream(settings)
                    if settings.source == "hikvision"
                    else ezviz.stream(settings, self.controls[name])
                )
                async for rule, label, active in stream:
                    delay = 2
                    self.reports.put(Report(name, rule, label, active))
            except (aiohttp.ClientResponseError, SDKError) as error:
                code = (
                    error.status
                    if isinstance(error, aiohttp.ClientResponseError)
                    else error.code
                )
                logger.warning("Camera %s alarm connection error %s", name, code)
                if code in (1, 153, 401, 403):
                    logger.error("Check credentials for %s and restart Frigate", name)
                    return
            except RuntimeError:
                logger.error("Check alarm runtime and SDK installation for %s", name)
                return
            except (
                aiohttp.ClientError,
                asyncio.IncompleteReadError,
                OSError,
                ValueError,
            ) as error:
                logger.warning(
                    "Alarm stream interrupted for %s (%s)", name, type(error).__name__
                )
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)
