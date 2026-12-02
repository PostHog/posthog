from collections.abc import Callable

from products.session_replay.backend.temporal.rasterize_recording.activities import (
    bump_stuck_counter_activity,
    clear_stuck_counter_activity,
)
from products.session_replay.backend.temporal.rasterize_recording.workflow import RasterizeRecordingWorkflow

RASTERIZE_RECORDING_WORKFLOWS = [RasterizeRecordingWorkflow]
RASTERIZE_RECORDING_ACTIVITIES: list[Callable[..., object]] = [
    bump_stuck_counter_activity,
    clear_stuck_counter_activity,
]
