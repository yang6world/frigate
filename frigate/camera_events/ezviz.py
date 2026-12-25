"""Run the Linux HCNetSDK in one shared Frigate child process."""

import asyncio
import base64
import json
import logging
import os
import platform
import sys
from collections.abc import Callable
from pathlib import Path

from .controls import Controls
from .isapi import parse_alert

logger = logging.getLogger(__name__)
AlarmHandler = Callable[..., None]
STARTUP_TIMEOUT = 60

SDK_ROOT = Path(__file__).resolve().parents[2] / "docker" / "hcnetsdk"


def sdk_path(machine: str) -> Path:
    """Match Linux machine names to the Docker target architecture."""
    if machine in ("x86_64", "amd64"):
        arch = "amd64"
    elif machine in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        raise RuntimeError(f"Unsupported HCNetSDK architecture: {machine}")
    return SDK_ROOT / arch / "libhcnetsdk.so"


def decode_alarm(alarm: int | bytes | str) -> tuple | None:
    """Keep explicit human alarms independent of plain motion."""
    if alarm == 3:
        return "sdk_motion", "motion", True
    if alarm in ("person", "car", "animal"):
        return f"sdk_{alarm}", str(alarm), True
    if isinstance(alarm, bytes):
        return parse_alert(alarm, 1)
    return None


def _settings(controls: Controls) -> dict:
    config = controls.config
    settings = config.camera_events
    return {
        "host": settings.host,
        "port": settings.port or 8000,
        "user": settings.user,
        "password": settings.password,
        "arm": settings.source in ("ezviz", "hcnetsdk")
        and getattr(settings, "receives", True),
        "speed": getattr(settings, "ptz_speed", 4)
        if getattr(settings, "ptz", False) and settings.source != "ezviz"
        else 0,
        "channel": getattr(settings, "channel", 1),
        "local": settings.ezviz_local,
        "person": True,
        "ffmpeg": config.ffmpeg.ffmpeg_path,
    }


async def _run_worker(
    controls: dict[str, Controls], report: AlarmHandler, directory: Path
) -> bool:
    """Run one generation. Remove rejected logins from future restarts."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "frigate.camera_events.sdk_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={
            **os.environ,
            "LD_LIBRARY_PATH": f"{directory}:{directory}/HCNetSDKCom",
        },
    )
    assert process.stdin and process.stdout
    try:
        config = {name: _settings(control) for name, control in controls.items()}
        process.stdin.write(json.dumps(config).encode() + b"\n")
        await process.stdin.drain()
        line = await asyncio.wait_for(process.stdout.readline(), STARTUP_TIMEOUT)
        if not line:
            return False
        first = json.loads(line)
        if first != [None, "initialized"]:
            logger.error("HCNetSDK initialization failed (code %s)", first[-1])
            return False

        while controls:
            line = await process.stdout.readline()
            if not line:
                break
            name, event, *data = json.loads(line)
            control = controls.get(name)
            if control is None:
                continue
            if event == "ready":
                control.attach(process.stdin, data[0])
            elif event == "offline":
                control.detach()
            elif event == "raw" and control.debug:
                control.debug.record(
                    name, "HCNetSDK", base64.b64decode(data[0], validate=True)
                )
            elif event == "capabilities":
                for key in data[0]:
                    report(name, "__capability", key, True)
            elif event == "alarm":
                report(name, *data)
            elif event == "talk_error":
                control.failed()
                logger.warning("SDK talk failed for %s", name)
            elif event == "ptz_reply":
                control.reply(*data)
            elif event == "ptz_error":
                logger.warning("SDK PTZ failed for %s", name)
            elif event == "rejected":
                controls.pop(name).detach()
                control.on_status("rejected")
                logger.error(
                    "Check credentials for %s and restart Frigate (SDK error %s)",
                    name,
                    data[0],
                )
            elif event == "error":
                control.on_status("offline")
                logger.warning("Camera %s SDK connection error %s", name, data[0])
        return True
    finally:
        for control in controls.values():
            control.detach()
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()


async def run(controls: dict[str, Controls], report: AlarmHandler) -> None:
    """Restart the shared process after an unexpected exit or init timeout."""
    if not controls:
        return
    try:
        if sys.platform != "linux" or sys.byteorder != "little" or sys.maxsize <= 2**32:
            raise RuntimeError("HCNetSDK requires 64-bit Linux (amd64 or arm64)")
        directory = sdk_path(platform.machine()).parent
    except RuntimeError as error:
        logger.error("%s", error)
        return

    pending = controls.copy()
    delay = 2
    while pending:
        try:
            if await _run_worker(pending, report, directory):
                delay = 2
        except TimeoutError:
            logger.warning("Timed out waiting for HCNetSDK initialization")
        except (
            OSError,
            ValueError,
            TypeError,
            IndexError,
            asyncio.IncompleteReadError,
        ) as error:
            logger.warning("HCNetSDK worker failed (%s)", type(error).__name__)
        if pending:
            logger.warning("Restarting HCNetSDK worker in %s seconds", delay)
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)
