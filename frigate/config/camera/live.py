from typing import TYPE_CHECKING, Literal

from pydantic import Field

from ..base import FrigateBaseModel

if TYPE_CHECKING:
    from .camera import CameraConfig

__all__ = ["CameraLiveConfig", "CameraPlaybackConfig"]


class CameraLiveConfig(FrigateBaseModel):
    streams: dict[str, str] = Field(
        default_factory=dict,
        title="Live stream names",
        description="Mapping of configured stream names to restream/go2rtc names used for live playback.",
    )
    height: int = Field(
        default=720,
        title="Live height",
        description="Height (pixels) to render the jsmpeg live stream in the Web UI; must be <= detect stream height.",
    )
    quality: int = Field(
        default=8,
        ge=1,
        le=31,
        title="Live quality",
        description="Encoding quality for the jsmpeg stream (1 highest, 31 lowest).",
    )


class CameraPlaybackConfig(CameraLiveConfig):
    """Only a per-camera setting may suspend capture and recording."""

    mode: Literal["continuous", "on_demand"] = Field(
        default="continuous",
        title="Stream mode",
        description="On demand uses go2rtc for live viewing and speaker playback. Recording, detection and background previews are disabled.",
    )

    @property
    def on_demand(self) -> bool:
        """Whether the camera is served exclusively by go2rtc."""
        return self.mode == "on_demand"


def configure_on_demand(camera: "CameraConfig", streams: dict) -> None:
    """Apply live-only constraints to the merged runtime copy, preserving YAML."""
    from .camera_events import CameraEventsConfig
    from .onvif import OnvifConfig

    if not camera.live.streams:
        camera.live.streams = {camera.name: camera.name}
    for stream in camera.live.streams.values():
        if not streams.get(stream):
            raise ValueError(
                f"On-demand camera {camera.name} requires go2rtc stream {stream}"
            )
    # Supply layout dimensions without probing a sleeping camera.
    camera.detect.width = camera.detect.width or 1280
    camera.detect.height = camera.detect.height or 720
    camera.camera_events = CameraEventsConfig(mode="off")
    camera.onvif = OnvifConfig()
    camera.detect.enabled = False
    camera.record.enabled = False
    camera.audio.enabled = False
    camera.audio_transcription.enabled = False
    camera.snapshots.enabled = False
    camera.birdseye.enabled = False
    camera.face_recognition.enabled = False
    camera.lpr.enabled = False
