"""Read the effective motion alarm from yi_mqtt v0.4 (protocol 1)."""

import json
from dataclasses import dataclass

TOPICS = ("availability", "capabilities/state", "motion_alert/state")


@dataclass
class YiState:
    """Collect the device snapshot in any MQTT delivery order."""

    online: bool = False
    supported: bool = False
    alarm: bool | None = None
    retained: bool = False

    @property
    def motion(self) -> bool | None:
        """Return the effective alarm, or None while its state is unknown."""
        return self.alarm if self.online and self.supported else None

    def receive(self, suffix: str, payload: bytes) -> None:
        """Consume one state update, ignoring raw motion, edges and commands."""
        if suffix == "availability":
            self.online = payload == b"online"
            if not self.online:
                # The next device connection publishes a new snapshot before online.
                self.supported = False
                self.alarm = None
        elif suffix == "capabilities/state":
            try:
                caps = json.loads(payload)
            except (ValueError, RecursionError):
                caps = None
            self.supported = (
                isinstance(caps, dict)
                and type(caps.get("protocol")) is int
                and caps["protocol"] == 1
                and "motion_events_write" in caps
            )
        elif suffix == "motion_alert/state":
            self.alarm = {b"ON": True, b"OFF": False}.get(payload)
