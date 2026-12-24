"""Per-camera source selection and runtime configuration."""

from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, model_validator

from frigate.config.base import FrigateBaseModel
from frigate.config.env import EnvString

from .record import RetainModeEnum

if TYPE_CHECKING:
    from frigate.config import CameraConfig, FrigateConfig


class CameraEventsConfig(FrigateBaseModel):
    """Use one producer for video events on a camera."""

    source: Literal["frigate", "hikvision", "ezviz", "yi_mqtt"] = Field(
        default="frigate",
        title="Event source",
        description="Camera reporting replaces local motion and object detection after restart.",
    )
    motion: bool = Field(
        default=True, title="Motion", description="Accept camera motion alarms."
    )
    person: bool = Field(
        default=False,
        title="Person",
        description="Accept explicit human alarms from Hikvision ISAPI or compatible EZVIZ firmware.",
    )
    motion_as_person: bool = Field(
        default=False,
        title="Also report motion as person",
        description="For EZVIZ or Yi without human detection. Keep the motion event and create a separate person event for any motion. Disable explicit person alarms first.",
    )
    ezviz_ptz: bool = Field(
        default=False,
        title="EZVIZ PTZ",
        description="Control pan and tilt directly through the SDK, including with Frigate detection.",
    )
    ezviz_talk: bool = Field(
        default=False,
        title="EZVIZ two-way talk",
        description="Send live microphone audio to the SDK speaker. Requires HTTPS and AAC or G.711.",
    )
    ezviz_local: bool = Field(
        default=False,
        title="EZVIZ local login",
        description="Use the device verification code in the password field for EZ_LOCAL_USER login. Leave off for direct SDK credentials.",
    )
    host: EnvString = Field(
        default="",
        title="Camera host",
        description="Hikvision or EZVIZ IP address or hostname without a port.",
    )
    port: int = Field(
        default=0,
        ge=0,
        le=65535,
        title="Port",
        description="Use 0 for automatic selection (HTTP 80, HTTPS 443, SDK 8000).",
    )
    user: EnvString = Field(default="admin", title="Username")
    password: EnvString = Field(
        default="",
        repr=False,
        title="Password",
        description="Camera password or a Frigate environment variable reference.",
    )
    https: bool = Field(
        default=False,
        title="Use HTTPS",
        description="Verify the Hikvision server certificate.",
    )
    channel: int = Field(
        default=1,
        ge=1,
        title="ISAPI channel",
        description="Hikvision video input channel number.",
    )
    topic_prefix: str = Field(
        default="",
        title="Yi MQTT topic prefix",
        description="Unique camera prefix on the Frigate broker, such as yi12cn/camera.",
    )
    timeout: int = Field(
        default=10,
        ge=1,
        le=3600,
        title="Alarm timeout",
        description="Seconds after the last Hikvision or EZVIZ report if no end arrives. Also the Yi disconnect grace period.",
    )

    @property
    def external(self) -> bool:
        """Return whether the camera owns video events."""
        return self.source != "frigate"

    @property
    def sdk_enabled(self) -> bool:
        """Keep controls independent of the event producer."""
        return self.source == "ezviz" or self.ezviz_ptz or self.ezviz_talk

    @property
    def reports_person(self) -> bool:
        """Include motion-derived occupancy on cameras without human alarms."""
        return self.person or self.motion_as_person

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        """Require settings only for the selected provider."""
        if self.sdk_enabled and self.source not in ("ezviz", "frigate"):
            raise ValueError("EZVIZ controls require EZVIZ or Frigate detection")
        if not self.external and not self.sdk_enabled:
            return self
        if self.external and not (self.motion or self.person):
            raise ValueError("Select at least one alarm type")
        if self.person and self.source == "yi_mqtt":
            raise ValueError("Yi only reports motion")
        if (
            self.external
            and self.motion_as_person
            and (
                self.source not in ("ezviz", "yi_mqtt")
                or not self.motion
                or self.person
            )
        ):
            raise ValueError(
                "Motion conversion requires EZVIZ or Yi motion without explicit person alarms"
            )
        if self.source == "yi_mqtt":
            prefix = self.topic_prefix
            if (
                not prefix.strip()
                or prefix != prefix.strip(" /")
                or any(char in prefix for char in "+#\0")
            ):
                raise ValueError("Provide a unique Yi MQTT prefix without wildcards")
        else:
            if not self.host or any(c in self.host for c in "/@?#\\ \r\n\0"):
                raise ValueError("Provide the camera hostname or IP address")
            if not self.user or not self.password:
                raise ValueError("Camera credentials are required")
        return self


def configure_camera(camera: "CameraConfig") -> None:
    """Apply camera-only settings to the merged runtime copy, leaving YAML intact."""
    settings = camera.camera_events
    if not settings.external:
        return
    camera.detect.enabled = False
    camera.motion.enabled = False
    if settings.reports_person and "person" not in camera.objects.track:
        camera.objects.track = [*camera.objects.track, "person"]
    # Camera alarms have no local motion boxes. Preserve overlapping review
    # segments, including their buffers, under the configured retention days.
    for category in (camera.record.alerts, camera.record.detections):
        category.retain.mode = RetainModeEnum.all


def validate_broker(config: "FrigateConfig") -> None:
    """Prevent disabled MQTT and ambiguous Yi device routing."""
    prefixes = set()
    for camera in config.cameras.values():
        settings = camera.camera_events
        if settings.source != "yi_mqtt":
            continue
        if not config.mqtt.enabled:
            raise ValueError("Yi camera events require MQTT to be enabled")
        if settings.topic_prefix in prefixes:
            raise ValueError("Each Yi camera needs a unique topic_prefix")
        prefixes.add(settings.topic_prefix)
