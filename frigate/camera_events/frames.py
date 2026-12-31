"""Forward camera-only frames without a local tracking process."""

from multiprocessing import Queue

from frigate.camera import CameraMetrics, PTZMetrics
from frigate.util.builtin import EventsPerSecond


class CameraFrameQueue:
    """Adapt capture slots to the tracked frame queue without copying pixels."""

    def __init__(
        self, name: str, output: Queue, metrics: CameraMetrics, ptz: PTZMetrics
    ) -> None:
        self.name = name
        self.output = output
        self.metrics = metrics
        self.ptz = ptz
        self.rate = EventsPerSecond()

    def put(self, item: tuple[str, float], block: bool = True) -> None:
        """Preserve capture backpressure and the frame timestamps used by the watchdog."""
        slot, timestamp = item
        self.output.put((self.name, slot, timestamp, {}, [], []), block)
        self.metrics.detection_frame.value = timestamp
        self.ptz.frame_time.value = timestamp
        self.rate.update()
        self.metrics.process_fps.value = self.rate.eps()
