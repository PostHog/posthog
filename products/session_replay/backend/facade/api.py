from products.session_replay.backend.facade.contracts import BumpStuckCounterInput
from products.session_replay.backend.recording_deletion_form import (
    RECENT_RUNS,
    describe_query,
    normalize_date_filter,
    session_ids_from_csv,
)
from products.session_replay.backend.temporal.rasterize_recording.activities import stuck_counter
from products.session_replay.backend.temporal.rasterize_recording.render_input import rasterization_input_from_context
from products.session_replay.backend.temporal.rasterize_recording.storage_keys import content_location_from_s3_uri
from products.session_replay.backend.temporal.rasterize_recording.types import (
    compute_params_fingerprint,
    navigation_from_export_context,
)

__all__ = [
    "RECENT_RUNS",
    "bump_stuck_counter",
    "compute_params_fingerprint",
    "content_location_from_s3_uri",
    "describe_query",
    "navigation_from_export_context",
    "normalize_date_filter",
    "rasterization_input_from_context",
    "read_stuck_session_ids",
    "session_ids_from_csv",
]


async def bump_stuck_counter(inputs: BumpStuckCounterInput) -> None:
    """Count one more failed render envelope against a session, so repeat offenders are quarantined."""
    await stuck_counter.bump_stuck_counter(inputs)


def read_stuck_session_ids(team_id: int, session_ids: list[str]) -> set[str]:
    """The sessions among `session_ids` that the rasterizer has quarantined."""
    return stuck_counter.read_stuck_session_ids(team_id, session_ids)
