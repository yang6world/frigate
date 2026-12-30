"""An isolated HCNetSDK process with one independent session per camera."""

import asyncio
import base64
import ctypes as ct
import itertools
import json
import os
import platform
import sys
import threading
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass

from . import hcnetsdk as sdk
from .isapi import MOTION, alerts
from .sdk_actions import Actions
from .sdk_alarms import Alarm
from .sdk_manager import sdk_path


@dataclass(frozen=True, repr=False)
class Device:
    """Private configuration received over stdin."""

    host: str
    port: int
    user: str
    password: str
    local: bool
    arm: bool
    person: bool
    ffmpeg: str
    channel: int = 1
    speed: int = 0


class Channel:
    """Deliver callbacks and controls only to the current login's event loop."""

    def __init__(self, name: str, device: Device, emit: Callable) -> None:
        self.name = name
        self.device = device
        self.emit = emit
        self.loop = asyncio.get_running_loop()
        self.commands: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = False
        self.capture_until = 0.0
        # Track binary targets for explicit VMD clears. The event runtime
        # handles silent cameras using the configured timeout.
        self.motion: set[str] = set()

    def _motion_end(self, label: str) -> None:
        if label in self.motion:
            self.motion.remove(label)
            self.emit(self.name, "alarm", f"sdk_{label}", label, False)

    def alarm(self, value: Alarm) -> None:
        """Route copied notifications to the configured input and optional capture."""
        if self.closed or not self.device.arm:
            return
        if value.channels and self.device.channel not in value.channels:
            return
        if self.loop.time() < self.capture_until:
            body = (
                value.body
                or json.dumps(
                    {
                        "command": f"0x{value.command:04X}",
                        "length": value.length,
                        "alarm": value.kind,
                        "channelID": value.channels,
                        "eventType": value.rule,
                        "target": value.label,
                        "active": value.active if value.rule else None,
                    }
                ).encode()
            )
            if len(body) > 32768:
                body = b'{"alarm":"oversized payload"}'
            self.emit(self.name, "raw", base64.b64encode(body).decode())
        if value.body:
            for item in alerts(value.body, self.device.channel, sdk=True):
                rule, label, active = item[:3]
                self.emit(self.name, "alarm", *item)
                if not active and rule in MOTION:
                    for target in [label] if label else list(self.motion):
                        self._motion_end(target)
        elif value.rule:
            if value.kind == 3 and value.rule.startswith("sdk_"):
                self.motion.add(value.label)
            self.emit(self.name, "alarm", value.rule, value.label, value.active)

    def command(self, data: bytes) -> None:
        if self.closed or (data.startswith(b"pcm ") and self.commands.qsize() >= 10):
            return
        if data.startswith(b"capture ") and data[8:].isdigit():
            self.capture_until = self.loop.time() + min(600, int(data[8:]))
            return
        self.commands.put_nowait(data)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.motion.clear()
        while not self.commands.empty():
            self.commands.get_nowait()
        self.commands.put_nowait(None)


class Worker:
    """Keep native login IDs separate from non-reusable control routes."""

    def __init__(self, native: ct.CDLL, emit: Callable) -> None:
        self.native = native
        self.emit = emit
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.sessions: dict[int, Channel] = {}
        self.routes: dict[int, Channel] = {}
        self.ids = itertools.count(1)

    def alarm(self, session: int, value: Alarm) -> None:
        with self.lock:
            if channel := self.sessions.get(session):
                channel.loop.call_soon_threadsafe(channel.alarm, value)

    def exception(self, session: int, kind: int) -> None:
        with self.lock:
            channel = self.sessions.get(session)
            if not channel:
                return
            if kind == sdk.EXCEPTION_AUDIOEXCHANGE:
                channel.loop.call_soon_threadsafe(channel.command, b"voice_error")
            elif kind in (
                sdk.EXCEPTION_EXCHANGE,
                sdk.EXCEPTION_ALARM,
                sdk.EXCEPTION_RELOGIN_FAILED,
                sdk.EXCEPTION_ALARM_RECONNECT_CLOSED,
            ):
                channel.loop.call_soon_threadsafe(channel.close)

    def dispatch(self, line: bytes) -> None:
        token, _, command = line.rstrip().partition(b" ")
        if not token.isdigit() or not command:
            return
        with self.lock:
            if channel := self.routes.get(int(token)):
                channel.loop.call_soon_threadsafe(channel.command, command)

    async def connected(self, name: str, device: Device, session: int) -> None:
        channel = Channel(name, device, self.emit)
        with self.lock:
            if self.stopping.is_set():
                return
            route = next(self.ids)
            self.sessions[session] = channel

        try:
            arm = (
                sdk.arm_device(self.native, session, device.person)
                if device.arm
                else nullcontext()
            )
            with arm:
                if device.arm:
                    declared = sdk.capabilities(self.native, session, device.channel)
                    if declared:
                        self.emit(name, "capabilities", sorted(declared)[:128])
                actions = Actions(
                    self.native,
                    session,
                    device.ffmpeg,
                    lambda event, *args: self.emit(name, event, *args),
                )
                actions.channel = device.channel
                actions.speed = device.speed
                with self.lock:
                    if self.stopping.is_set():
                        return
                    self.routes[route] = channel
                self.emit(name, "ready", route)
                try:
                    await actions.run(channel.commands)
                finally:
                    self.emit(name, "offline")
        finally:
            channel.close()
            with self.lock:
                self.routes.pop(route, None)
                self.sessions.pop(session, None)

    def camera(self, name: str, device: Device) -> None:
        # Native login, PTZ and voice calls can block. Each camera owns its
        # event loop so a slow device cannot stall another camera's STOP.
        delay = 2
        while not self.stopping.is_set():
            try:
                with sdk.login_device(
                    self.native,
                    device.host,
                    device.port,
                    device.user,
                    device.password,
                    local=device.local,
                ) as session:
                    asyncio.run(self.connected(name, device, session))
                    delay = 2
            except sdk.SDKError as error:
                if error.code in (1, 153):
                    self.emit(name, "rejected", error.code)
                    return
                self.emit(name, "error", error.code)
            except ValueError:
                self.emit(name, "rejected", 17)
                return
            except (OSError, RuntimeError):
                self.emit(name, "error", 0)
            if self.stopping.wait(delay):
                return
            delay = min(delay * 2, 60)

    def run(self, devices: dict[str, Device], commands: Iterable[bytes]) -> None:
        """Shut down all native users before releasing process-wide resources."""
        threads = []
        with sdk.initialize(self.native, self.alarm, self.exception):
            self.emit(None, "initialized")
            try:
                for name, device in devices.items():
                    thread = threading.Thread(target=self.camera, args=(name, device))
                    thread.start()
                    threads.append(thread)
                for line in commands:
                    self.dispatch(line)
            finally:
                self.stopping.set()
                with self.lock:
                    for channel in self.sessions.values():
                        channel.loop.call_soon_threadsafe(channel.close)
                for thread in threads:
                    thread.join()


def main() -> int:
    """Reserve a private pipe for JSON messages before loading native code."""
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        output_lock = threading.Lock()

        def emit(*message: object) -> None:
            with output_lock:
                print(json.dumps(message), file=output, flush=True)

        config = json.loads(sys.stdin.buffer.readline())
        library = sdk_path(platform.machine())
        # AudioIntercom opens its supporting libraries relative to the CWD.
        os.chdir(library.parent)
        try:
            native = ct.CDLL(str(library))
            if sys.argv[1:] == ["--probe"]:
                from frigate.ptz.probe import probe_sdk

                with sdk.initialize(native, lambda *_: None, lambda *_: None):
                    with sdk.login_device(native, **config.pop("login")) as session:
                        emit(probe_sdk(native, session, **config))
                return 0
            devices = {name: Device(**settings) for name, settings in config.items()}
            Worker(native, emit).run(devices, sys.stdin.buffer)
        except sdk.SDKError as error:
            emit(None, "error", error.code)
            return 1
        except (OSError, AttributeError):
            emit(None, "error", 0)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
