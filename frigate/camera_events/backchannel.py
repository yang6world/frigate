"""Route go2rtc microphone audio to an existing HCNetSDK login."""

import asyncio
import hashlib
import logging
import os
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .controls import Controls

logger = logging.getLogger(__name__)


def socket_path(camera: str) -> str:
    """Never interpolate a user-provided name into an exec source."""
    suffix = hashlib.sha256(camera.encode()).hexdigest()[:32]
    return f"/dev/shm/frigate-talk-{suffix}.sock"


def add_backchannels(config: dict, ffmpeg: str) -> None:
    """Add a trusted audio-only producer after user sources have been filtered."""
    streams = config.get("go2rtc", {}).get("streams") or {}
    owners: dict[str, set[str]] = {}
    selected = {}
    for name, camera in (config.get("cameras") or {}).items():
        if not isinstance(camera, dict):
            continue
        live = (camera.get("live") or {}).get("streams") or {}
        names = list(live.values()) if isinstance(live, dict) else []
        for stream in [name, *names]:
            owners.setdefault(stream, set()).add(name)
        if (camera.get("live") or {}).get("mode") == "on_demand":
            continue
        events = camera.get("camera_events") or {}
        if events.get("source") != "hcnetsdk" or events.get("talk") is not True:
            continue
        # Match the stream selected by the HA camera entity.
        stream = name if name in names or not names else names[0]
        selected[name] = stream if stream in streams else name

    for name, stream in selected.items():
        if len(owners[stream]) != 1:
            logger.warning("Skipping shared SDK talk stream for %s", name)
            continue
        sources = streams.get(stream)
        if isinstance(sources, str):
            sources = [sources]
        if not isinstance(sources, list) or not sources:
            continue
        # go2rtc selects the first compatible microphone. The camera still
        # provides the video and listening tracks. No user exec permission needed.
        source = (
            f"exec:{ffmpeg} -nostdin -loglevel error -probesize 32 -analyzeduration 0 "
            "-f alaw -ar 8000 -ac 1 -i pipe:0 -ar 16000 -ac 1 -f s16le "
            f"-flush_packets 1 unix:{socket_path(name)}#backchannel=1#audio=pcma/8000"
        )
        if source not in sources:
            streams[stream] = [source, *sources]


class Speaker:
    """Use the same exclusive speaker lease as the Frigate web microphone."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer

    def close(self, code: int, reason: str) -> None:
        """Close the FFmpeg pipe when the worker reports an error."""
        self.writer.close()


async def receive(
    control: "Controls", reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Ignore probes and acquire the speaker only on the first real PCM frame."""
    speaker = Speaker(writer)
    try:
        async with asyncio.timeout(10):
            frame = await reader.readexactly(640)
        if not control.start(speaker):
            return
        while not writer.is_closing() and control.speaker is speaker:
            control.audio(speaker, frame)
            async with asyncio.timeout(3):
                frame = await reader.readexactly(640)
    except (asyncio.IncompleteReadError, OSError):
        pass
    finally:
        control.stop(speaker)
        writer.close()


async def serve(name: str, control: "Controls") -> None:
    """Listen only inside the Frigate container, without publishing a TCP port."""
    path = socket_path(name)
    try:
        server = await asyncio.start_unix_server(partial(receive, control), path)
        async with server:
            os.chmod(path, 0o600)
            await server.serve_forever()
    except OSError:
        logger.exception("Cannot serve SDK backchannel for %s", name)
