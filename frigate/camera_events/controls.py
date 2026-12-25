"""Route authorized controls to the SDK process without broadcasting audio."""

import asyncio
import base64
import itertools
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any

from frigate.ptz.hikvision import DIRECTIONS, rectangle

from .debug import Diagnostics

if TYPE_CHECKING:
    from frigate.config import CameraConfig


class Controls:
    """Bridge MQTT PTZ commands and one authorized microphone to one SDK login."""

    def __init__(self, config: "CameraConfig") -> None:
        self.config = config
        self.sequence = itertools.count()
        self.requests: dict[int, Future] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.route: int | None = None
        self.speaker: Any = None
        self.lock = threading.RLock()
        self.pending = threading.BoundedSemaphore(10)
        self.debug: Diagnostics | None = None
        self.on_status: Callable[[str], None] = lambda status: None

    def capture(self, seconds: int) -> None:
        self._send(f"capture {seconds}".encode())

    def attach(self, writer: asyncio.StreamWriter, route: int) -> None:
        """Accept commands only after a successful login."""
        with self.lock:
            self.loop = asyncio.get_running_loop()
            self.writer = writer
            self.route = route
        self.on_status("online")
        if self.debug and (remaining := self.debug.remaining(self.config.name)):
            self.capture(remaining)

    def detach(self) -> None:
        """Never replay microphone data or moves after reconnect."""
        with self.lock:
            self.writer = None
            self.route = None
            self.loop = None
            for request in self.requests.values():
                if not request.done():
                    request.set_result(None)
            self.requests.clear()
        self.failed()
        self.on_status("offline")

    def _send(self, command: bytes, audio: bool = False) -> bool:
        with self.lock:
            writer, route = self.writer, self.route
            if writer is None or route is None or self.loop is None:
                return False
            if audio and not self.pending.acquire(blocking=False):
                return False

            def write() -> None:
                try:
                    if (
                        writer is self.writer
                        and route == self.route
                        and not writer.is_closing()
                        and (
                            not audio or writer.transport.get_write_buffer_size() < 8192
                        )
                    ):
                        writer.write(str(route).encode() + b" " + command + b"\n")
                finally:
                    if audio:
                        self.pending.release()

            self.loop.call_soon_threadsafe(write)
            return True

    def reply(self, token, result):
        with self.lock:
            if (request := self.requests.pop(token, None)) and not request.done():
                request.set_result(result)

    async def request(self, action):
        if action not in ("status", "presets", "capabilities") and not (
            action.startswith("preset_")
            and action[7:].isascii()
            and action[7:].isdigit()
            or action.isascii()
            and not any(c.isspace() for c in action)
            and rectangle(action)
        ):
            return None
        token = next(self.sequence)
        pending = Future()
        with self.lock:
            if not self.config.enabled or not self._send(
                f"ptz {token} {action}".encode()
            ):
                return None
            self.requests[token] = pending
        try:
            return await asyncio.wait_for(asyncio.wrap_future(pending), 3)
        except TimeoutError:
            return None
        finally:
            with self.lock:
                self.requests.pop(token, None)

    def ptz(self, command: str) -> bool:
        """Forward only supported motor commands."""
        settings = self.config.camera_events
        if getattr(settings, "ptz", False):
            if settings.control_provider != "hcnetsdk" or command not in (
                *DIRECTIONS,
                "stop",
            ):
                return False
        elif not settings.ezviz_ptz or command not in (
            "move_left",
            "move_right",
            "move_up",
            "move_down",
            "stop",
        ):
            return False
        if command != "stop" and not self.config.enabled:
            return False
        return self._send(command.encode())

    def start(self, client: Any) -> bool:
        """Grant a single socket exclusive speaker access."""
        with self.lock:
            if not self.config.enabled or not self.config.camera_events.ezviz_talk:
                return False
            if self.speaker is not None or not self._send(b"talk"):
                return False
            self.speaker = client
            return True

    def audio(self, client: Any, data: bytes) -> None:
        """Accept exactly 20 ms of mono signed 16-bit PCM at 16 kHz."""
        with self.lock:
            if self.speaker is not client:
                return
            if not self.config.enabled or len(data) != 640:
                self.stop(client)
                return
            self._send(b"pcm " + base64.b64encode(data), audio=True)

    def stop(self, client: Any) -> None:
        """Release on disconnect, even if the microphone is silent."""
        with self.lock:
            if self.speaker is client:
                self.speaker = None
                self._send(b"hangup")

    def failed(self) -> None:
        """Report an SDK failure to the owner without publishing it to MQTT."""
        with self.lock:
            client, self.speaker = self.speaker, None
        if client is not None:
            try:
                client.close(1011, "SDK talk unavailable")
            except (OSError, ValueError):
                pass
