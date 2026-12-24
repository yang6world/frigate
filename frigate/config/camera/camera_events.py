"""Per-camera source selection and runtime configuration."""

from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, TypeAdapter, model_validator

from frigate.camera_events.metadata import valid_key
from frigate.config.base import FrigateBaseModel
from frigate.config.env import EnvString

from .record import RetainModeEnum

if TYPE_CHECKING:
    from frigate.config import CameraConfig, FrigateConfig


class EventBinding(FrigateBaseModel):
    """Map one discovered device event to one Frigate label."""

    event: str = Field(min_length=1, max_length=240)
    label: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_ -]{0,63}$")

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if not valid_key(self.event) or self.label in ("all", "active"):
            raise ValueError("Invalid event or object label")
        return self


class CameraEventsConfig(FrigateBaseModel):
    """Choose a video detection strategy and camera event provider."""

    mode: Literal["model", "camera", "hybrid", "off"] = Field(
        default_factory=lambda: "model", title="Detection mode"
    )
    hybrid: Literal["precision", "assist"] = Field(
        default="precision", title="Hybrid strategy"
    )
    inference_interval: float = Field(
        default=1.0, ge=0.2, le=60, title="Minimum seconds between motion scans"
    )
    bindings: list[EventBinding] = Field(
        default_factory=list, max_length=128, title="Event mappings"
    )
    onvif_source: str = Field(
        default="", max_length=128, title="ONVIF video source token"
    )
    source: Literal["frigate", "hikvision", "ezviz", "yi_mqtt", "onvif"] = Field(
        default="frigate",
        title="Event source",
        description="Select the camera event provider. Restart after saving.",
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
    max_on_seconds: int = Field(
        default=300, ge=1, le=86400, title="Maximum continuous Yi alarm (seconds)"
    )
    timeout: int = Field(
        default=10,
        ge=1,
        le=3600,
        title="Alarm timeout",
        description="Seconds after the last Hikvision or EZVIZ report if no end arrives. Also the Yi disconnect grace period.",
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_source(cls, value):
        """Read existing source-only YAML without enabling new alarm types."""
        if (
            not isinstance(value, dict)
            or "mode" in value
            or value.get("source", "frigate") == "frigate"
        ):
            return value
        result = {**value, "mode": "camera"}
        if "bindings" in result:
            return result
        source = value["source"]
        boolean = TypeAdapter(bool)
        motion = boolean.validate_python(value.get("motion", True))
        person = boolean.validate_python(value.get("person", False))
        convert = boolean.validate_python(value.get("motion_as_person", False))
        if not motion and not person:
            raise ValueError("Select at least one alarm type")
        if person and source == "yi_mqtt":
            raise ValueError("Yi only reports motion")
        if convert and (source not in ("ezviz", "yi_mqtt") or not motion or person):
            raise ValueError(
                "Motion conversion requires EZVIZ or Yi motion without explicit person alarms"
            )
        result["bindings"] = [
            {"event": event, "label": label}
            for event, label, enabled in (
                ("motion", "motion", motion),
                ("person", "person", person),
                ("motion", "person", convert),
            )
            if enabled
        ]
        return result

    @property
    def external(self) -> bool:
        """Reserve local switches for the native model mode."""
        return self.mode != "model"

    @property
    def receives(self) -> bool:
        return self.mode in ("camera", "hybrid")

    @property
    def precision(self) -> bool:
        return self.mode == "hybrid" and self.hybrid == "precision"

    @property
    def sdk_enabled(self) -> bool:
        return (
            (self.receives and self.source == "ezviz")
            or self.ezviz_ptz
            or self.ezviz_talk
        )

    @property
    def labels(self) -> list[str]:
        return sorted({b.label for b in self.bindings if b.label != "motion"})

    @property
    def reports_person(self) -> bool:
        return "person" in self.labels

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if self.sdk_enabled and self.source not in ("ezviz", "frigate"):
            raise ValueError("EZVIZ controls require EZVIZ or Frigate detection")
        if not self.receives and not self.sdk_enabled:
            return self
        if self.receives and self.source == "frigate":
            raise ValueError("Select a camera event provider")
        if self.source == "yi_mqtt":
            if any(b.event != "motion" for b in self.bindings):
                raise ValueError("Yi only reports motion")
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


def include_labels(camera: "CameraConfig") -> None:
    settings = camera.camera_events
    if settings.receives:
        camera.objects.track = list(
            dict.fromkeys([*camera.objects.track, *settings.labels])
        )


def configure_camera(camera: "CameraConfig") -> None:
    """Apply camera-only settings to the merged runtime copy, leaving YAML intact."""
    settings = camera.camera_events
    if not settings.external:
        return
    camera.detect.enabled = False
    camera.motion.enabled = settings.precision
    if not settings.receives:
        return
    include_labels(camera)
    # Camera alarms have no local motion boxes. Preserve overlapping review
    # segments, including their buffers, under the configured retention days.
    for category in (camera.record.alerts, camera.record.detections):
        category.retain.mode = RetainModeEnum.all


def validate_broker(config: "FrigateConfig") -> None:
    """Prevent disabled MQTT and ambiguous Yi device routing."""
    prefixes = set()
    for camera in config.cameras.values():
        settings = camera.camera_events
        if not settings.receives or settings.source != "yi_mqtt":
            continue
        if not config.mqtt.enabled:
            raise ValueError("Yi camera events require MQTT to be enabled")
        if settings.topic_prefix in prefixes:
            raise ValueError("Each Yi camera needs a unique topic_prefix")
        prefixes.add(settings.topic_prefix)
