from collections.abc import Callable

from products.exports.backend.temporal.recording_render.activities import (
    build_rasterization_input,
    finalize_rasterization,
)
from products.exports.backend.temporal.recording_render.failure import record_rasterization_failure

# The steps of session replay's rasterize workflow that read or write the ExportedAsset.
RECORDING_RENDER_ACTIVITIES: list[Callable[..., object]] = [
    build_rasterization_input,
    finalize_rasterization,
    record_rasterization_failure,
]
