"""On-demand scans using Frigate's existing detector pool and camera buffers."""

import logging
import queue
import threading
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

from .metadata import Box, normalize

logger = logging.getLogger(__name__)


@dataclass
class Scan:
    camera: str
    frame: np.ndarray
    frame_time: float
    expires: float = field(default_factory=lambda: time.monotonic() + 1)
    snapshots: dict[str, str] = field(default_factory=dict)
    claims: dict[str, str] = field(default_factory=dict)
    results: dict[str, Box] = field(default_factory=dict)
    done: threading.Event = field(default_factory=threading.Event)


def infer(frame, camera, model, detector) -> dict[str, Box]:
    """Use the normal tensor conversion and configured filters on one square region."""
    from frigate.video.detect import detect

    height, width = frame.shape[:2]
    side = (max(height, width) + 3) // 4 * 4
    yuv = cv2.cvtColor(frame, cv2.COLOR_BGR2YUV_I420)
    predictions = detect(
        camera.detect,
        detector,
        yuv,
        model,
        (0, 0, side, side),
        camera.objects.track,
        camera.objects.filters,
    )
    results = {}
    for label, score, coords, *_ in sorted(
        predictions, key=lambda item: item[1], reverse=True
    ):
        if label in results or label in model.all_attributes:
            continue
        filters = camera.objects.filters.get(label)
        if score < (filters.threshold if filters else 0.7):
            continue
        x, y, x2, y2 = coords
        box = normalize((x / width, y / height, x2 / width, y2 / height))
        if box:
            results[label] = box
    return results


class Scanner(threading.Thread):
    """One owner of this camera's detector mailbox. Never block the frame thread."""

    def __init__(self, processor, camera: str):
        super().__init__(daemon=True, name=f"camera_scan:{camera}")
        self.camera = camera
        self.processor = processor
        self.requests: queue.Queue[Scan | None] = queue.Queue(maxsize=1)

    def run(self):
        from frigate.object_detection.base import RemoteObjectDetector

        processor = self.processor
        model = None
        detector = None
        try:
            while not processor.stop_event.is_set():
                request = self.requests.get()
                if request is None:
                    break
                try:
                    if request.expires <= time.monotonic():
                        continue
                    camera = processor.config.cameras.get(self.camera)
                    if not camera or not camera.enabled or not camera.detect.enabled:
                        continue
                    current_model = processor.config.model_for_camera(self.camera)
                    if detector is not None and model is not current_model:
                        detector.detector_subscriber.stop()
                        detector.shm.close()
                        detector.out_shm.close()
                        detector = None
                    if detector is None:
                        model = current_model
                        detector = RemoteObjectDetector(
                            self.camera,
                            model.merged_labelmap,
                            processor.detection_queues[model.scene],
                            model,
                            processor.stop_event,
                        )
                    boxes = infer(request.frame, camera, model, detector)
                    if time.monotonic() <= request.expires:
                        request.results = boxes
                except Exception:
                    logger.exception("Hybrid scan failed for %s", self.camera)
                finally:
                    request.done.set()
        finally:
            if detector:
                # The app owns the shared buffers. Do not unlink them here.
                detector.detector_subscriber.stop()
                detector.shm.close()
                detector.out_shm.close()


class HybridScans:
    def __init__(self, processor):
        self.processor = processor
        self.workers: dict[str, Scanner] = {}
        self.pending: list[Scan] = []
        self.next_motion: dict[str, float] = {}
        self.last_frame: dict[str, float] = {}

    def request(
        self, camera: str, frame, frame_time: float, *, motion=False
    ) -> Scan | None:
        for scan in self.pending:
            if scan.camera == camera and scan.frame_time == frame_time:
                return scan
        now = time.monotonic()
        if motion and now < self.next_motion.get(camera, 0):
            return None
        # Do not re-run inference on a frozen frame for periodic alarm pulses.
        if motion and self.last_frame.get(camera) == frame_time:
            return None
        if camera not in self.workers or not self.workers[camera].is_alive():
            worker = Scanner(self.processor, camera)
            worker.start()
            self.workers[camera] = worker
        scan = Scan(camera, frame, frame_time)
        try:
            self.workers[camera].requests.put_nowait(scan)
        except queue.Full:
            return None
        self.last_frame[camera] = frame_time
        self.pending.append(scan)
        self.next_motion[camera] = (
            now + self.processor.config.cameras[camera].camera_events.inference_interval
        )
        return scan

    def cancel(self, camera: str) -> None:
        self.pending = [scan for scan in self.pending if scan.camera != camera]
        self.next_motion.pop(camera, None)
        self.last_frame.pop(camera, None)
        worker = self.workers.get(camera)
        if worker:
            try:
                worker.requests.get_nowait()
            except queue.Empty:
                pass

    def ready(self, disabled):
        now = time.monotonic()
        for scan in self.pending.copy():
            if scan.camera in disabled:
                self.pending.remove(scan)
            elif scan.done.is_set() or scan.expires <= now:
                self.pending.remove(scan)
                yield scan

    def stop(self):
        for worker in self.workers.values():
            try:
                worker.requests.get_nowait()
            except queue.Empty:
                pass
            worker.requests.put_nowait(None)
        for worker in self.workers.values():
            worker.join(timeout=1)
