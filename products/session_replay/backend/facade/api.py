import json
import uuid

from products.session_replay.backend.facade.contracts import (
    DeletionRequest,
    DeletionRun,
    RecordingDeletionCertificate,
    RecordingFilters,
)
from products.session_replay.backend.temporal.delete_recordings.staff import (
    RECENT_RUNS,
    RecordingDeletions,
    describe_query,
    normalize_date_filter,
    session_ids_from_csv,
)
from products.session_replay.backend.temporal.rasterize_recording.activities.rasterize import (
    rasterization_input_from_context,
)
from products.session_replay.backend.temporal.rasterize_recording.activities.stuck_counter import (
    bump_stuck_counter,
    read_stuck_session_ids,
)
from products.session_replay.backend.temporal.rasterize_recording.storage_keys import content_location_from_s3_uri
from products.session_replay.backend.temporal.rasterize_recording.types import navigation_from_export_context

__all__ = [
    "RECENT_RUNS",
    "bump_stuck_counter",
    "content_location_from_s3_uri",
    "describe_query",
    "navigation_from_export_context",
    "normalize_date_filter",
    "rasterization_input_from_context",
    "read_stuck_session_ids",
    "recent_recording_deletions",
    "recording_deletion_certificate",
    "recording_deletion_workflow_id",
    "session_ids_from_csv",
    "start_recording_deletion_for_filters",
    "start_recording_deletion_for_person",
    "start_recording_deletion_for_session_ids",
    "start_recording_deletion_for_team",
]


def recording_deletion_workflow_id(team_id: int, form_nonce: uuid.UUID, kind: str, dry_run: bool, scope: str) -> str:
    return RecordingDeletions.workflow_id(team_id, form_nonce, kind, dry_run, scope)


def recent_recording_deletions(team_id: int) -> list[DeletionRun] | None:
    return RecordingDeletions.recent(team_id)


def recording_deletion_certificate(team_id: int, workflow_id: str) -> RecordingDeletionCertificate:
    """The JSON keeps the run's own shape, so certificates from older runs still read."""
    certificate, error = RecordingDeletions.certificate(team_id, workflow_id)
    return RecordingDeletionCertificate(
        certificate_json=json.dumps(certificate, default=str) if certificate is not None else None, error=error
    )


def start_recording_deletion_for_person(request: DeletionRequest, distinct_ids: list[str]) -> None:
    RecordingDeletions.start_for_person(request, distinct_ids)


def start_recording_deletion_for_team(request: DeletionRequest) -> None:
    RecordingDeletions.start_for_team(request)


def start_recording_deletion_for_filters(request: DeletionRequest, filters: RecordingFilters) -> None:
    RecordingDeletions.start_for_filters(request, filters)


def start_recording_deletion_for_session_ids(
    request: DeletionRequest, session_ids: list[str], source_filename: str
) -> None:
    RecordingDeletions.start_for_session_ids(request, session_ids, source_filename)
