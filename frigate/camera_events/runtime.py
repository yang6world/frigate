"""Reconcile camera alarms on Frigate's existing object processing thread."""

import asyncio
import json
import logging
import queue
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import cv2
import numpy as np

from . import isapi, onvif
from .debug import Diagnostics
from .discovery import Catalog, keys
from .hybrid import HybridScans, Scan
from .inputs import NetworkInputs, Report
from .metadata import Box, normalize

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
        self.providers = {
            name: camera.camera_events
            for name, camera in processor.config.cameras.items()
        }
        self.cameras = {
            name: camera.camera_events
            for name, camera in processor.config.cameras.items()
            if camera.enabled_in_config and camera.camera_events.receives
        }
        self.active: dict[tuple[str, str], ActiveAlarm] = {}
        broker = next(
            (
                comm.camera_inputs
                for comm in processor.dispatcher.comms
                if hasattr(comm, "camera_inputs")
            ),
            None,
        )
        self.reports = broker.reports if broker else queue.SimpleQueue()
        self.catalog = broker.catalog if broker else Catalog()
        self.debug = broker.debug if broker else Diagnostics()
        self.scans = HybridScans(processor)
        self.network = NetworkInputs(
            processor.config,
            self.reports,
            getattr(processor.dispatcher, "sdk_controls", {}),
            self.catalog,
            self.debug,
        )
        self.yi_state: dict[str, bool] = {}
        self.yi_limit: dict[str, float] = {}
        self.yi_stale: set[str] = set()
        self.disabled: set[str] = set()
        self.switch_times: dict[str, float] = {}
        self.latest: dict[tuple[str, str], str] = {}

    async def capabilities(self, camera: str) -> dict:
        settings = self.cameras[camera]
        # Operate on the running config only. The browser never sends credentials or URLs.
        provider = {"hikvision": isapi, "onvif": onvif}.get(settings.source)
        if provider:
            try:
                declared = await asyncio.wait_for(provider.discover(settings), 15)
                self.catalog.add(camera, declared)
            except (ValueError, OSError, aiohttp.ClientError):
                pass
        config = self.processor.config
        model = config.model_for_camera(camera)
        labels = set(model.merged_labelmap.values()) - set(model.all_attributes)
        labels.update(("person", "car", "motion"))
        return {
            "source": settings.source,
            "labels": sorted(
                label
                for label in labels
                if label
                and label not in ("unknown", "background", "???", "all", "active")
            ),
            **self.catalog.read(camera),
        }

    def start(self) -> None:
        """Start transports for external alarms or SDK controls."""
        if self.cameras or self.network.controls:
            self.network.start()

    def stop(self) -> None:
        """Stop transports and clear outstanding occupancy on shutdown."""
        self.network.closing.set()
        self.scans.stop()
        for key in list(self.active):
            self._end(key, time.time())
        if self.network.is_alive():
            self.network.join(timeout=5)

    def activity(self, camera: str) -> dict[str, Any]:
        """Expose binary occupancy without inventing locations or confidence."""
        return {
            "motion": (camera, "motion") in self.active,
            "objects": [
                alarm.data
                for (name, label), alarm in self.active.items()
                if name == camera and label != "motion"
            ],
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
            "before": (
                {**data, "snapshot": None, "has_snapshot": False, "has_clip": False}
                if end is None
                else data
            ),
            "after": data
            if end is None
            else {**data, "end_time": end, "frame_time": end},
        }
        dispatcher.publish("events", json.dumps(message), retain=False)
        state = self.processor.camera_states.get(camera)
        if state:
            for callback in state.callbacks["camera_activity"]:
                callback(camera, self.activity(camera))

    def publish_api_snapshot(self, camera: str, event_id: str) -> None:
        from frigate.const import CLIPS_DIR

        try:
            path = Path(CLIPS_DIR) / f"{camera}-{event_id}-clean.webp"
            self.publish_snapshot(camera, "person", path)
        except Exception:
            logger.exception("Failed to publish API person snapshot %s", event_id)

    def publish_snapshot(
        self,
        camera: str,
        label: str,
        frame: np.ndarray | Path,
        box: Box | None = None,
    ) -> None:
        """Keep the clean image separate from optional MQTT annotations."""
        config = self.processor.config
        mqtt = config.cameras[camera].mqtt
        if not config.mqtt.enabled or not mqtt.enabled or mqtt.required_zones:
            return

        try:
            # Manual API events use their saved image independently of detect/set.
            if isinstance(frame, Path):
                if not frame.is_file():
                    return
                frame = cv2.imread(str(frame))
                if frame is None:
                    return
            elif not config.cameras[camera].detect.enabled:
                return
            if mqtt.height > 0:
                width = max(1, int(frame.shape[1] * mqtt.height / frame.shape[0]))
                frame = cv2.resize(
                    frame, (width, mqtt.height), interpolation=cv2.INTER_AREA
                )
            if box and mqtt.bounding_box:
                height, width = frame.shape[:2]
                x1, y1, x2, y2 = box
                frame = frame.copy()
                cv2.rectangle(
                    frame,
                    (int(x1 * width), int(y1 * height)),
                    (
                        min(width - 1, int(x2 * width)),
                        min(height - 1, int(y2 * height)),
                    ),
                    (0, 220, 70),
                    2,
                )
            success, jpeg = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, mqtt.quality]
            )
            if not success:
                logger.warning("Unable to encode %s snapshot for %s", label, camera)
                return
            self.processor.dispatcher.publish(
                f"{camera}/{label}/snapshot", jpeg.tobytes(), retain=True
            )
        except (cv2.error, OSError, ValueError, RuntimeError):
            logger.exception("Unable to publish %s snapshot for %s", label, camera)

    def scan_motion(self, camera: str) -> None:
        """Local motion requests a scan without creating a second motion event."""
        if (
            camera not in self.cameras
            or camera in self.disabled
            or not self.processor.config.cameras[camera].detect.enabled
            or time.monotonic() < self.scans.next_motion.get(camera, 0)
        ):
            return
        state = self.processor.camera_states[camera]
        if state.current_frame_time:
            try:
                frame = state.get_current_frame()
            except (OSError, cv2.error):
                logger.warning("Unable to read motion frame for %s", camera)
                return
            self.scans.request(camera, frame, state.current_frame_time, motion=True)

    def _complete(self, scan: Scan) -> None:
        camera = scan.camera
        for label, event_id in scan.snapshots.items():
            if self.latest.get((camera, label)) == event_id:
                self.publish_snapshot(
                    camera, label, scan.frame, scan.results.get(label)
                )
        if self.cameras[camera].precision:
            for label, event_id in scan.claims.items():
                alarm = self.active.get((camera, label))
                if alarm and alarm.data["id"] == event_id:
                    alarm.deadlines.pop("__scan", None)
            for label, box in scan.results.items():
                self._apply(
                    Report(
                        camera, "__model", label, True, box=box, clock=time.monotonic()
                    ),
                    model_scan=scan,
                )

    def _begin(
        self,
        report: Report,
        label: str,
        frame: np.ndarray | None,
        frame_time: float,
        scan: Scan | None,
    ) -> ActiveAlarm:
        camera, now = report.camera, report.received
        event_id = f"{now:.6f}-{secrets.token_hex(3)}"
        source = "frigate" if report.rule == "__model" else self.cameras[camera].source
        state = self.processor.camera_states[camera]
        has_snapshot = frame is not None
        box = normalize(report.box) if report.box and label != "motion" else None
        draw = {}
        if box:
            x1, y1, x2, y2 = box
            draw = {"boxes": [{"label": label, "box": [x1, y1, x2 - x1, y2 - y1]}]}
        if frame is not None:
            try:
                has_snapshot = state.save_manual_event_image(
                    frame, event_id, label, draw
                )
            except (OSError, cv2.error):
                logger.exception("Unable to save camera alarm image for %s", camera)
                has_snapshot = False
            else:
                if has_snapshot and label != "motion":
                    self.latest[camera, label] = event_id
                    if scan and not box:
                        scan.snapshots[label] = event_id
                    else:
                        self.publish_snapshot(camera, label, frame, box)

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
                draw,
                0,
                None,  # Camera alarms do not carry a tracked path.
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
            "snapshot": {"frame_time": frame_time} if has_snapshot else None,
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

    def _sync(self, only: str | None = None) -> None:
        # Reassert state on reconnect without duplicate event notifications.
        publish = self.processor.dispatcher.publish
        for camera, settings in self.cameras.items():
            if only and only != camera:
                continue
            motion = "ON" if (camera, "motion") in self.active else "OFF"
            publish(f"{camera}/motion", motion, retain=False)
            labels = set(settings.labels)
            if settings.precision:
                labels.update(self.processor.config.cameras[camera].objects.track)
            if labels:
                for label in sorted(labels | {"all"}):
                    count = (
                        len(self.activity(camera)["objects"])
                        if label == "all"
                        else int((camera, label) in self.active)
                    )
                    publish(f"{camera}/{label}", count, retain=False)
                    publish(f"{camera}/{label}/active", count, retain=False)

    def _sdk_clear_rule(self, camera: str, rule: str) -> str:
        """Resolve an OFF whose firmware omitted the sole active rule ID."""
        if rule not in isapi.SMART:
            return rule
        matches = set()
        for (name, _), alarm in self.active.items():
            if name != camera:
                continue
            for item in alarm.deadlines:
                key = item.partition("|")[0]
                base, _, number = key.rpartition("-")
                if key == rule or (base == rule and number.isdecimal()):
                    matches.add(key)
        return matches.pop() if len(matches) == 1 else rule

    def _apply(self, report: Report, model_scan: Scan | None = None) -> None:
        name, label, rule = report.camera, report.label, report.rule
        if name not in self.cameras:
            return
        settings = self.cameras[name]
        config = self.processor.config.cameras.get(name)
        if (
            not config
            or not config.detect.enabled
            or report.clock < settings._detect_changed
        ):
            return
        if rule == "__lost":
            for (camera, _), alarm in self.active.items():
                if camera == name:
                    for key, limit in alarm.deadlines.items():
                        if not key.startswith("__"):
                            alarm.deadlines[key] = min(
                                limit, report.clock + settings.timeout
                            )
            return
        yi = rule == "yi" and settings.source == "yi_mqtt"
        if yi:
            if report.active is True:
                if report.retained and name in self.yi_stale:
                    return
                self.yi_stale.discard(name)
                self.yi_limit.setdefault(name, report.clock + settings.max_on_seconds)
            elif report.active is False:
                self.yi_limit.pop(name, None)
                self.yi_stale.discard(name)
            self.yi_state[name] = report.active is True
        if name in self.disabled:
            return
        # A rule can report both people and vehicles. A generic OFF closes
        # every target on that rule, while a classified OFF closes just one.
        if report.active is False and settings.source == "hcnetsdk":
            rule = self._sdk_clear_rule(name, rule)
        holder = rule + "|" + label
        if report.active is False:
            for key, alarm in list(self.active.items()):
                if key[0] != name:
                    continue
                for item in list(alarm.deadlines):
                    if item == holder or (not label and item.startswith(rule + "|")):
                        del alarm.deadlines[item]
                if not alarm.deadlines:
                    self._end(key, report.received)
            return
        model = model_scan is not None
        if model:
            outputs = [label]
        else:
            available = keys(rule, label)
            outputs = list(
                dict.fromkeys(
                    b.label for b in settings.bindings if b.event in available
                )
            )
        deadline = report.clock + settings.timeout
        if yi:
            limit = self.yi_limit.get(name, deadline)
            deadline = limit if report.active else min(limit, deadline)
        started = []
        frame = model_scan.frame if model_scan else None
        frame_time = model_scan.frame_time if model_scan else 0.0
        scan = None
        new = [o for o in outputs if (name, o) not in self.active]
        if not model and report.active and (new or settings.precision):
            state = self.processor.camera_states[name]
            need_scan = settings.precision or (
                settings.mode == "hybrid"
                and not (report.box and normalize(report.box))
                and any(item != "motion" for item in new)
            )
            if state.current_frame_time and (
                new
                or (
                    need_scan
                    and time.monotonic() >= self.scans.next_motion.get(name, 0)
                )
            ):
                try:
                    frame_time = state.current_frame_time
                    frame = state.get_current_frame()
                except (OSError, cv2.error):
                    logger.exception("Unable to read camera alarm frame for %s", name)
                if need_scan and frame is not None:
                    scan = self.scans.request(name, frame, frame_time, motion=not new)
        for output in outputs:
            alarm = self.active.get((name, output))
            if alarm is None:
                if report.active is None:
                    continue
                alarm = self._begin(report, output, frame, frame_time, scan)
                started.append((output, alarm))
            alarm.deadlines[holder] = deadline
            if scan and settings.precision and output != "motion" and output in new:
                # An OFF may arrive before the model returns for the very same frame.
                scan.claims[output] = alarm.data["id"]
                alarm.deadlines["__scan"] = report.clock + 1
        for output, alarm in started:
            self._notify(name, output, alarm.data, None)

    def poll(self) -> None:
        """Drain queued reports, honoring disable/removal even when RTSP is down."""
        if not self.cameras:
            return
        self.debug.expire()
        for name in self.cameras:
            config = self.processor.config.cameras.get(name)
            changed = self.cameras[name]._detect_changed
            if changed != self.switch_times.get(name, 0) or (
                config and not config.detect.enabled and name not in self.disabled
            ):
                self.switch_times[name] = changed
                self.yi_state.pop(name, None)
                self.yi_limit.pop(name, None)
                self.yi_stale.add(name)
                self.scans.cancel(name)
                for key in list(self.active):
                    if key[0] == name:
                        self._end(key, time.time())
            if (
                not config
                or not config.enabled
                or not config.detect.enabled
                or name not in self.processor.camera_states
            ):
                self.disabled.add(name)
            elif name in self.disabled:
                self.disabled.remove(name)
                if self.yi_state.get(name):
                    self._apply(Report(name, "yi", "motion", True))
        for scan in self.scans.ready(self.disabled):
            self._complete(scan)
        reconnects = set()
        for _ in range(256):
            try:
                report = self.reports.get_nowait()
            except queue.Empty:
                break
            if report.rule == "__restore" or (
                not report.camera and report.rule == "sync"
            ):
                reconnects.add(report.camera)
            else:
                self._apply(report)
        clock = time.monotonic()
        for name, limit in list(self.yi_limit.items()):
            if clock >= limit:
                del self.yi_limit[name]
                self.yi_state[name] = False
                self.yi_stale.add(name)
        for key, alarm in list(self.active.items()):
            for rule, deadline in list(alarm.deadlines.items()):
                if deadline <= clock:
                    del alarm.deadlines[rule]
            if key[0] in self.disabled or not alarm.deadlines:
                self._end(key, time.time())
        # Publish the reconciled state only after pending OFFs and expiry.
        if "" in reconnects:
            self._sync()
        else:
            for name in reconnects:
                self._sync(name)
