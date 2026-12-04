from collections.abc import Callable

from products.session_replay.backend.temporal.rasterize_recording.activities import (
    build_rasterization_input,
    bump_stuck_counter_activity,
    clear_stuck_counter_activity,
    finalize_rasterization,
    record_rasterization_failure,
)
from products.session_replay.backend.temporal.rasterize_recording.workflow import RasterizeRecordingWorkflow

RASTERIZE_RECORDING_WORKFLOWS = [RasterizeRecordingWorkflow]
RASTERIZE_RECORDING_ACTIVITIES: list[Callable[..., object]] = [
    build_rasterization_input,
    finalize_rasterization,
    record_rasterization_failure,
    bump_stuck_counter_activity,
    clear_stuck_counter_activity,
]
