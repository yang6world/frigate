"""Use the alarm frame for Review even before the next RTSP frame arrives."""

import logging
from pathlib import Path
from shutil import copyfile

from frigate.const import THUMB_DIR

logger = logging.getLogger(__name__)


def copy_review_thumbnail(camera: str, event_id: str, destination: str) -> bool:
    """Keep the review image independent of event cleanup and retention."""
    source = Path(THUMB_DIR, camera, f"{event_id}.webp")
    try:
        if not source.is_file():
            return False
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        copyfile(source, destination)
        return True
    except OSError:
        logger.warning("Unable to copy alarm thumbnail for %s", camera)
        return False
