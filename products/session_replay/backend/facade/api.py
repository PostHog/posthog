from collections.abc import Collection, Iterable, Mapping

from posthog.schema import RecordingsQuery

from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.authorization.backend.facade.contracts import Subject
from products.session_replay.backend.facade.contracts import BumpStuckCounterInput, RecordingBlock
from products.session_replay.backend.logic import recordings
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
    "collection_session_ids",
    "compute_params_fingerprint",
    "content_location_from_s3_uri",
    "create_default_playlists",
    "describe_query",
    "list_recording_blocks",
    "navigation_from_export_context",
    "normalize_date_filter",
    "rasterization_input_from_context",
    "read_stuck_session_ids",
    "recording_access_ref",
    "recording_viewer_access",
    "saved_filter_recordings_query",
    "session_ids_from_csv",
    "store_pinned_recording_metadata",
]


async def bump_stuck_counter(inputs: BumpStuckCounterInput) -> None:
    """Count one more failed render envelope against a session, so repeat offenders are quarantined."""
    await stuck_counter.bump_stuck_counter(inputs)


def read_stuck_session_ids(team_id: int, session_ids: list[str]) -> set[str]:
    """The sessions among `session_ids` that the rasterizer has quarantined."""
    return stuck_counter.read_stuck_session_ids(team_id, session_ids)


def recording_viewer_access(team_id: int, session_ids: Collection[str], subject: Subject | None) -> dict[str, bool]:
    """Object-level viewer access per session with a recording row. Sessions without one are left out.

    `subject=None` means the principal of the current request.
    """
    return recordings.recording_viewer_access(team_id, session_ids, subject)


def recording_access_ref(team_id: int, session_id: str) -> ObjectAccessRef | None:
    return recordings.recording_access_ref(team_id, session_id)


async def list_recording_blocks(team_id: int, session_id: str) -> list[RecordingBlock]:
    """The recording's blocks; listing keys off the session and team only, so no row is needed."""
    return await recordings.list_recording_blocks(team_id, session_id)


def create_default_playlists(team_id: int, playlists: Iterable[Mapping[str, object]]) -> None:
    recordings.create_default_playlists(team_id, playlists)


def store_pinned_recording_metadata(team: Team, session_ids: list[str]) -> None:
    """Store start_time and retention on pinned recordings so collection counts drop them once they expire."""
    recordings.store_pinned_recording_metadata(team, session_ids)


def saved_filter_recordings_query(team: Team, short_id: str, user: User | None) -> RecordingsQuery | None:
    """The recordings query a saved filter holds, or None when the user can't view it."""
    return recordings.saved_filter_recordings_query(team, short_id, user)


def collection_session_ids(team: Team, short_id: str, user: User | None, *, limit: int) -> list[str] | None:
    """The newest pinned session ids of a collection, or None when the user can't view it."""
    return recordings.collection_session_ids(team, short_id, user, limit=limit)
