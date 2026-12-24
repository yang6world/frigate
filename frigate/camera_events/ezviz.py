"""Run the Linux HCNetSDK in a private Frigate child process per device."""

import asyncio
import ctypes
import json
import logging
import os
import platform
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

from .controls import Controls
from .hcnetsdk import SDKError, listen
from .isapi import parse_alert
from .sdk_actions import Actions

if TYPE_CHECKING:
    from frigate.config.camera.camera_events import CameraEventsConfig

LIB = Path(__file__).resolve().parent / "sdk" / "libhcnetsdk.so"


def decode_alarm(alarm: int | bytes | str) -> tuple[str, str, bool] | None:
    """Keep explicit human alarms independent of plain motion."""
    if alarm == 3:
        return "sdk_motion", "motion", True
    if alarm == "person":
        return "sdk_person", "person", True
    if isinstance(alarm, bytes):
        return parse_alert(alarm, 1)
    return None


def _worker() -> int:
    def notify(message: str) -> None:
        print(message, flush=True)

    def receive(alarm: int | bytes | str) -> None:
        parsed = decode_alarm(alarm)
        if parsed:
            notify("alarm " + json.dumps(parsed))

    if sys.platform != "linux" or platform.machine() != "x86_64":
        return 2
    try:
        sdk = ctypes.CDLL(str(LIB))
        credentials, arm, local, person, ffmpeg = json.loads(
            sys.stdin.buffer.readline()
        )
        with listen(
            sdk, *credentials, receive if arm else None, local=local, person=person
        ) as session:
            notify("ready")
            asyncio.run(Actions(sdk, session, ffmpeg, notify).run())
    except SDKError as error:
        print(f"error {error.code}", flush=True)
        return 3 if error.code in (1, 153) else 1
    except (OSError, AttributeError, ValueError):
        return 2
    return 0


async def stream(
    settings: "CameraEventsConfig",
    controls: Controls,
) -> AsyncIterator[tuple[str, str, bool]]:
    """Exchange alarms and controls on private pipes, including login data."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        __name__,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "LD_LIBRARY_PATH": str(LIB.parent)},
    )
    assert process.stdin and process.stdout
    try:
        credentials = [
            settings.host,
            settings.port or 8000,
            settings.user,
            settings.password,
        ]
        options = [
            credentials,
            settings.source == "ezviz",
            settings.ezviz_local,
            settings.person,
            controls.config.ffmpeg.ffmpeg_path,
        ]
        process.stdin.write(json.dumps(options).encode() + b"\n")
        await process.stdin.drain()
        ready = False
        while True:
            line = await asyncio.wait_for(
                process.stdout.readline(), None if ready else 30
            )
            if not line:
                code = await process.wait()
                if code == 2:
                    raise RuntimeError("Check Linux amd64 SDK files and credentials")
                break
            if line == b"ready\n":
                ready = True
                controls.attach(process.stdin)
            elif line.startswith(b"alarm "):
                rule, label, active = json.loads(line[6:])
                yield rule, label, active
            elif line == b"talk_error\n":
                controls.failed()
                logging.getLogger(__name__).warning(
                    "SDK talk failed for %s", controls.config.name
                )
            elif line == b"ptz_error\n":
                logging.getLogger(__name__).warning(
                    "SDK PTZ failed for %s", controls.config.name
                )
            elif line.startswith(b"error "):
                raise SDKError("EZVIZ alarm setup", int(line.split()[1]))
    finally:
        controls.detach()
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            process.kill()
            await process.wait()


if __name__ == "__main__":
    sys.exit(_worker())
