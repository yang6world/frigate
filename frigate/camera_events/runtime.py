"""Reconcile camera alarms on Frigate's existing object processing thread."""

import json
import logging
import queue
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import cv2

from .inputs import NetworkInputs, Report

if TYPE_CHECKING:
    from frigate.track.object_processing import TrackedObjectProcessor

logger = logging.getLogger(__name__)


@dataclass
class ActiveAlarm:
    """One event per camera and label, possibly held by multiple ISAPI rules."""

    data: dict[str, Any]
    deadlines: dict[str, float] = field(default_factory=dict)


class CameraEvents:
    """Serialize all event, activity, and snapshot updates with camera frames."""

    def __init__(self, processor: "TrackedObjectProcessor") -> None:
        self.processor = processor
        self.cameras = {
            name: camera.camera_events
            for name, camera in processor.config.cameras.items()
            if camera.enabled_in_config and camera.camera_events.external
        }
        self.active: dict[tuple[str, str], ActiveAlarm] = {}
        self.reports = next(
            (
                comm.camera_inputs.reports
                for comm in processor.dispatcher.comms
                if hasattr(comm, "camera_inputs")
            ),
            queue.SimpleQueue(),
        )
        self.network = NetworkInputs(
            processor.config,
            self.reports,
            getattr(processor.dispatcher, "sdk_controls", {}),
        )
        self.yi_state: dict[str, bool] = {}
        self.disabled: set[str] = set()

    def start(self) -> None:
        """Start transports for external alarms or SDK controls."""
        if self.cameras or self.network.controls:
            self.network.start()

    def stop(self) -> None:
        """Stop transports and clear outstanding occupancy on shutdown."""
        self.network.closing.set()
        for key in list(self.active):
            self._end(key, time.time())
        if self.network.is_alive():
            self.network.join(timeout=5)

    def activity(self, camera: str) -> dict[str, Any]:
        """Expose binary occupancy without inventing locations or confidence."""
        person = self.active.get((camera, "person"))
        return {
            "motion": (camera, "motion") in self.active,
            "objects": [person.data] if person else [],
        }

    def _notify(
        self, camera: str, label: str, data: dict[str, Any], end: float | None
    ) -> None:
        dispatcher = self.processor.dispatcher
        if label == "motion":
            dispatcher.publish(
                f"{camera}/motion", "ON" if end is None else "OFF", retain=False
            )
        message = {
            "type": "new" if end is None else "end",
            "before": data,
            "after": data
            if end is None
            else {**data, "end_time": end, "frame_time": end},
        }
        dispatcher.publish("events", json.dumps(message), retain=False)
        state = self.processor.camera_states.get(camera)
        if state:
            for callback in state.callbacks["camera_activity"]:
                callback(camera, self.activity(camera))

    def _begin(self, report: Report, label: str) -> ActiveAlarm:
        camera, now = report.camera, report.received
        event_id = f"{now:.6f}-{secrets.token_hex(3)}"
        source = self.cameras[camera].source
        state = self.processor.camera_states[camera]
        has_snapshot = bool(state.current_frame_time)
        if has_snapshot:
            try:
                state.save_manual_event_image(None, event_id, label, {})
            except (OSError, cv2.error):
                logger.exception("Unable to save camera alarm image for %s", camera)
                has_snapshot = False

        self.processor.create_manual_event(
            (
                now,
                camera,
                label,
                event_id,
                True,
                None,
                None,
                None,
                f"camera:{source}",
                {},
                0,
            ),
            saved_snapshot=has_snapshot,
        )
        data = {
            "id": event_id,
            "camera": camera,
            "label": label,
            "source": source,
            "start_time": now,
            "frame_time": now,
            "end_time": None,
            "stationary": False,
            "false_positive": False,
            "entered_zones": [],
            "current_zones": [],
            "sub_label": None,
            "score": None,
            "top_score": None,
            "has_snapshot": has_snapshot,
            "has_clip": self.processor.config.cameras[camera].record.enabled,
        }
        alarm = ActiveAlarm(data)
        self.active[camera, label] = alarm
        return alarm

    def _end(self, key: tuple[str, str], now: float) -> None:
        alarm = self.active[key]
        self.processor.end_manual_event((alarm.data["id"], now))
        del self.active[key]
        self._notify(*key, alarm.data, now)

    def _sync(self) -> None:
        # Reassert state on reconnect without duplicate event notifications.
        publish = self.processor.dispatcher.publish
        for camera, settings in self.cameras.items():
            motion = "ON" if (camera, "motion") in self.active else "OFF"
            publish(f"{camera}/motion", motion, retain=False)
            if settings.reports_person:
                count = int((camera, "person") in self.active)
                for suffix in ("person", "person/active", "all", "all/active"):
                    publish(f"{camera}/{suffix}", count, retain=False)

    def _apply(self, report: Report) -> None:
        name, label, rule = report.camera, report.label, report.rule
        if rule == "sync":
            self._sync()
            return
        if name not in self.cameras:
            return
        settings = self.cameras[name]
        if rule == "yi":
            self.yi_state[name] = report.active is True
        if name in self.disabled:
            return
        if report.active is False:
            for key, alarm in list(self.active.items()):
                if key[0] == name and rule in alarm.deadlines:
                    del alarm.deadlines[rule]
                    if not alarm.deadlines:
                        self._end(key, report.received)
            return
        if not (
            (label == "motion" and settings.motion)
            or (label == "person" and settings.person)
        ):
            return
        deadline = (
            float("inf")
            if rule == "yi" and report.active
            else report.clock + settings.timeout
        )
        labels = ("motion", "person") if settings.motion_as_person else (label,)
        started = []
        for output in labels:
            alarm = self.active.get((name, output))
            if alarm is None:
                if report.active is None:
                    continue
                alarm = self._begin(report, output)
                started.append((output, alarm))
            alarm.deadlines[rule] = deadline
        # Publish the final occupancy for this edge, even for paired events.
        for output, alarm in started:
            self._notify(name, output, alarm.data, None)

    def poll(self) -> None:
        """Drain queued reports, honoring disable/removal even when RTSP is down."""
        if not self.cameras:
            return
        for name in self.cameras:
            config = self.processor.config.cameras.get(name)
            if (
                not config
                or not config.enabled
                or name not in self.processor.camera_states
            ):
                self.disabled.add(name)
            elif name in self.disabled:
                self.disabled.remove(name)
                if self.yi_state.get(name):
                    self._apply(Report(name, "yi", "motion", True))
        for _ in range(256):
            try:
                report = self.reports.get_nowait()
            except queue.Empty:
                break
            self._apply(report)
        clock = time.monotonic()
        for key, alarm in list(self.active.items()):
            for rule, deadline in list(alarm.deadlines.items()):
                if deadline <= clock:
                    del alarm.deadlines[rule]
            if key[0] in self.disabled or not alarm.deadlines:
                self._end(key, time.time())
