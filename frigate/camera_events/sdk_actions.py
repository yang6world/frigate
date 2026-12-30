"""HCNetSDK PTZ and speaker actions, executed only inside the device worker."""

import asyncio
import base64
import ctypes as ct
import os
from collections.abc import Callable

from frigate.camera_events.light import LIGHT_ACTIONS, sdk_light
from frigate.ptz.hikvision import DIRECTIONS, READS
from frigate.ptz.sdk import position, read_ptz

from .hcnetsdk import SDKError

_Voice = ct.CFUNCTYPE(
    None, ct.c_int32, ct.c_void_p, ct.c_uint32, ct.c_ubyte, ct.c_void_p
)


async def encoded_frame(reader: asyncio.StreamReader, aac: bool) -> bytes:
    """Read one G.711 packet or one complete AAC frame including its ADTS header."""
    if not aac:
        return await reader.readexactly(160)
    header = await reader.readexactly(7)
    size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
    if header[0] != 255 or header[1] & 0xF6 != 0xF0 or size < 7:
        raise ValueError("Invalid AAC header")
    return header + await reader.readexactly(size - 7)


def encoder_options(codec: int, rate: int) -> list[str]:
    """Map NET_DVR_COMPRESSION_AUDIO to a mono FFmpeg output format."""
    if codec in (1, 2) and rate in (0, 5):
        return ["-ar", "8000", "-f", "mulaw" if codec == 1 else "alaw"]
    if codec in (7, 12) and rate in (1, 5):
        return [
            "-ar",
            "16000" if rate == 1 else "8000",
            "-c:a",
            "aac",
            "-b:a",
            "32k",
            "-f",
            "adts",
        ]
    raise ValueError("Unsupported speaker format")


class Actions:
    """Own device handles and stop movement and speech on timeout or EOF."""

    def __init__(
        self, sdk: ct.CDLL, session: int, ffmpeg: str, notify: Callable[[str], None]
    ) -> None:
        self.sdk = sdk
        self.session = session
        self.channel = 1
        self.speed = 0
        self.ffmpeg = ffmpeg
        self.notify = notify
        self.direction: int | None = None
        self.stop_timer: asyncio.TimerHandle | None = None
        self.voice: int | None = None
        self.encoder: asyncio.subprocess.Process | None = None
        self.sender: asyncio.Task | None = None
        self.idle: asyncio.TimerHandle | None = None
        # Device audio is already available through the live stream.
        self.discard = _Voice(lambda *_: None)

    def respond(self, token, action):
        try:
            if action in LIGHT_ACTIONS:
                # Never hold up the motor stop timer or an active talk session.
                if self.direction is not None or self.voice is not None:
                    result = None
                else:
                    result = sdk_light(self.sdk, self.session, self.channel, action)
            elif action in READS:
                # Never block the motor watchdog on a slow SDK query.
                if self.direction is not None:
                    self.notify(
                        "ptz_reply", token, True if action == "status" else None
                    )
                    return
                result = read_ptz(self.sdk, self.session, self.channel, action)
            else:
                self.move("stop")
                result = self.direction is None and bool(
                    position(self.sdk, self.session, self.channel, action)
                )
        except PermissionError:
            result = {"error": "permission"} if action in LIGHT_ACTIONS else None
        except (ValueError, AttributeError, OSError):
            result = None
        self.notify("ptz_reply", token, result)

    def move(self, command: str) -> None:
        """Stop the previous direction before changing it. Limit lost STOPs."""
        if self.stop_timer:
            self.stop_timer.cancel()
        if self.direction is not None:
            if not self.sdk.NET_DVR_PTZControl_Other(
                self.session, self.channel, self.direction, 1
            ):
                self.notify("ptz_error")
                self.stop_timer = asyncio.get_running_loop().call_later(
                    0.5, self.move, "stop"
                )
                return
            self.direction = None
        if command in DIRECTIONS:
            direction = DIRECTIONS[command]
            if self.speed:
                ok = self.sdk.NET_DVR_PTZControlWithSpeed_Other(
                    self.session, self.channel, direction, 0, self.speed
                )
            else:
                ok = self.sdk.NET_DVR_PTZControl_Other(
                    self.session, self.channel, direction, 0
                )
            if ok:
                self.direction = direction
                self.stop_timer = asyncio.get_running_loop().call_later(
                    2, self.move, "stop"
                )
            else:
                self.notify("ptz_error")

    async def talk(self) -> None:
        """Open voice channel one, accepting PCM only while its encoder runs."""
        await self.hangup()
        info = (ct.c_ubyte * 8)()
        if not self.sdk.NET_DVR_GetCurrentAudioCompress(self.session, ct.byref(info)):
            raise SDKError("Voice format", self.sdk.NET_DVR_GetLastError())
        options = encoder_options(info[0], info[1])
        handle = self.sdk.NET_DVR_StartVoiceCom_MR_V30(
            self.session, 1, self.discard, None
        )
        if handle < 0:
            raise SDKError("StartVoiceCom", self.sdk.NET_DVR_GetLastError())
        self.voice = handle
        # Keep the SDK's private OpenSSL and other libraries out of FFmpeg.
        env = dict(os.environ)
        env.pop("LD_LIBRARY_PATH", None)
        self.encoder = await asyncio.create_subprocess_exec(
            self.ffmpeg,
            "-nostdin",
            "-loglevel",
            "error",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-i",
            "pipe:0",
            *options,
            "-flush_packets",
            "1",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        assert self.encoder.stdout
        self.sender = asyncio.create_task(
            self._forward(self.encoder.stdout, info[0] in (7, 12))
        )
        self._reset_timer()

    def _reset_timer(self) -> None:
        if self.idle:
            self.idle.cancel()
        self.idle = asyncio.get_running_loop().call_later(3, self._fail)

    def _fail(self) -> None:
        self.notify("talk_error")
        asyncio.create_task(self.hangup())

    async def _forward(self, reader: asyncio.StreamReader, aac: bool) -> None:
        try:
            while self.voice is not None:
                frame = await encoded_frame(reader, aac)
                if not self.sdk.NET_DVR_VoiceComSendData(self.voice, frame, len(frame)):
                    self._fail()
                    return
        except (OSError, ValueError, asyncio.IncompleteReadError):
            self._fail()

    def feed(self, pcm: bytes) -> None:
        """Drop stale audio instead of accumulating a delayed conversation."""
        if self.encoder and self.encoder.stdin and len(pcm) == 640:
            self._reset_timer()
            writer = self.encoder.stdin
            if (
                not writer.is_closing()
                and writer.transport.get_write_buffer_size() < 3200
            ):
                writer.write(pcm)

    async def hangup(self) -> None:
        """Release the native handle before reaping the encoder."""
        if self.idle:
            self.idle.cancel()
        if self.voice is not None:
            self.sdk.NET_DVR_StopVoiceCom(self.voice)
            self.voice = None
        sender, self.sender = self.sender, None
        encoder, self.encoder = self.encoder, None
        if sender:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        if encoder:
            if encoder.returncode is None:
                try:
                    encoder.kill()
                except ProcessLookupError:
                    pass
            # Drain stdout and close the pipe transports even after a forced stop.
            await encoder.communicate()

    async def run(self, commands: asyncio.Queue[bytes | None]) -> None:
        """Consume this login's commands until disconnect or worker shutdown."""
        try:
            while line := await commands.get():
                command, _, data = line.rstrip().partition(b" ")
                action = command.decode("ascii")
                if action in DIRECTIONS or action == "stop":
                    self.move(action)
                elif action == "ptz":
                    token, _, operation = data.partition(b" ")
                    if token.isdigit():
                        self.respond(int(token), operation.decode("ascii"))
                elif action == "talk":
                    try:
                        await self.talk()
                    except (SDKError, ValueError, OSError):
                        await self.hangup()
                        self.notify("talk_error")
                elif action == "pcm":
                    self.feed(base64.b64decode(data, validate=True))
                elif action == "voice_error":
                    self.notify("talk_error")
                    await self.hangup()
                elif action == "hangup":
                    await self.hangup()
        finally:
            self.move("stop")
            if self.stop_timer:
                self.stop_timer.cancel()
            await self.hangup()
