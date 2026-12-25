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
from .ezviz import decode_alarm, sdk_path
from .isapi import alerts
from .sdk_actions import Actions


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

    def alarm(self, value: int | bytes | str) -> None:
        if not self.closed and self.device.arm:
            if self.loop.time() < self.capture_until:
                body = (
                    value
                    if isinstance(value, bytes)
                    else json.dumps({"alarm": value}).encode()
                )
                if len(body) > 32768:
                    body = b'{"alarm":"oversized payload"}'
                self.emit(self.name, "raw", base64.b64encode(body).decode())
            if isinstance(value, bytes):
                for item in alerts(value, self.device.channel):
                    self.emit(self.name, "alarm", *item)
                return
            event = decode_alarm(value)
            if event:
                self.emit(self.name, "alarm", *event)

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

    def alarm(self, session: int, value: int | bytes | str) -> None:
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

        devices = {
            name: Device(**settings)
            for name, settings in json.loads(sys.stdin.buffer.readline()).items()
        }
        library = sdk_path(platform.machine())
        # AudioIntercom opens its supporting libraries relative to the CWD.
        os.chdir(library.parent)
        try:
            Worker(ct.CDLL(str(library)), emit).run(devices, sys.stdin.buffer)
        except sdk.SDKError as error:
            emit(None, "error", error.code)
            return 1
        except (OSError, AttributeError):
            emit(None, "error", 0)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
