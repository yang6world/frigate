from typing import TYPE_CHECKING, Literal

from pydantic import Field, field_validator

from frigate.util.live_streams import DEFAULT_TRANSCODE_QUALITIES

from ..base import FrigateBaseModel

if TYPE_CHECKING:
    from .camera import CameraConfig

__all__ = [
    "CameraLiveConfig",
    "CameraPlaybackConfig",
    "LiveTranscodeConfig",
    "LiveTranscodeQualityConfig",
]


class LiveTranscodeQualityConfig(FrigateBaseModel):
    height: int = Field(
        ge=144,
        le=2160,
        title="Height",
        description="Output height in pixels; width follows the source aspect ratio.",
    )
    bitrate: int = Field(
        ge=64,
        title="Bitrate",
        description="Target and maximum video bitrate in kbps.",
    )


class LiveTranscodeConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Enable transcoded streams",
        description="Add lower-quality live streams that go2rtc transcodes in real time while someone is watching.",
    )
    source: str | None = Field(
        default=None,
        title="Source stream",
        description="go2rtc stream to transcode. Defaults to the first live stream.",
    )
    qualities: list[LiveTranscodeQualityConfig] = Field(
        default_factory=lambda: [
            LiveTranscodeQualityConfig(**quality)
            for quality in DEFAULT_TRANSCODE_QUALITIES
        ],
        title="Qualities",
        description="One transcoded stream is added per quality.",
    )

    @field_validator("qualities")
    @classmethod
    def validate_unique_heights(
        cls, qualities: list[LiveTranscodeQualityConfig]
    ) -> list[LiveTranscodeQualityConfig]:
        heights = [quality.height for quality in qualities]

        if len(heights) != len(set(heights)):
            raise ValueError("Transcoded stream heights must be unique.")

        return qualities


class CameraLiveConfig(FrigateBaseModel):
    streams: dict[str, str] = Field(
        default_factory=dict,
        title="Live stream names",
        description="Mapping of configured stream names to restream/go2rtc names used for live playback.",
    )
    transcode: LiveTranscodeConfig = Field(
        default_factory=LiveTranscodeConfig,
        title="Transcoded streams",
        description="Lower-quality live streams transcoded on demand by go2rtc.",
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


def configure_on_demand(camera: "CameraConfig") -> None:
    """Apply live-only constraints to the merged runtime copy, preserving YAML."""
    from .camera_events import CameraEventsConfig
    from .onvif import OnvifConfig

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
