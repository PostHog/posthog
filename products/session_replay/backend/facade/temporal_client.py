import json
import uuid

from django.conf import settings

from temporalio.common import RetryPolicy, SearchAttributePair, TypedSearchAttributes, WorkflowIDReusePolicy

from posthog.settings.temporal import TEMPORAL_WORKFLOW_MAX_ATTEMPTS
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.search_attributes import POSTHOG_SESSION_RECORDING_ID_KEY, POSTHOG_TEAM_ID_KEY

from products.exports.backend.facade.contracts import AssetRenderRequest
from products.session_replay.backend.facade.contracts import (
    RASTERIZE_WORKFLOW_TIMEOUT,
    DeletionRequest,
    DeletionRun,
    RasterizeRecordingInputs,
    RecordingFilters,
)
from products.session_replay.backend.temporal.delete_recordings.staff import RecordingDeletions

__all__ = [
    "recent_recording_deletions",
    "recording_deletion_certificate",
    "recording_deletion_workflow_id",
    "render_exported_recording",
    "start_exported_recording_render",
    "start_recording_deletion_for_filters",
    "start_recording_deletion_for_person",
    "start_recording_deletion_for_session_ids",
    "start_recording_deletion_for_team",
]

_RASTERIZE_WORKFLOW_NAME = "rasterize-recording"


def _recording_search_attributes(team_id: int, session_id: str) -> TypedSearchAttributes:
    return TypedSearchAttributes(
        search_attributes=[
            SearchAttributePair(key=POSTHOG_TEAM_ID_KEY, value=team_id),
            SearchAttributePair(key=POSTHOG_SESSION_RECORDING_ID_KEY, value=session_id),
        ]
    )


async def start_exported_recording_render(request: AssetRenderRequest) -> None:
    """Start rendering an exported asset's recording to video and return without waiting for it."""
    client = await async_connect()
    await client.start_workflow(
        _RASTERIZE_WORKFLOW_NAME,
        RasterizeRecordingInputs(exported_asset_id=request.asset_id),
        id=request.workflow_id,
        task_queue=settings.SESSION_REPLAY_TASK_QUEUE,
        retry_policy=RetryPolicy(maximum_attempts=int(TEMPORAL_WORKFLOW_MAX_ATTEMPTS)),
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        execution_timeout=RASTERIZE_WORKFLOW_TIMEOUT,
        search_attributes=_recording_search_attributes(
            request.team_id, str(request.export_context.get("session_recording_id") or "")
        ),
    )


async def render_exported_recording(*, exported_asset_id: int, team_id: int, session_id: str, workflow_id: str) -> None:
    """Render an exported asset's recording to video and wait until the asset holds it."""
    client = await async_connect()
    await client.execute_workflow(
        _RASTERIZE_WORKFLOW_NAME,
        RasterizeRecordingInputs(exported_asset_id=exported_asset_id),
        id=workflow_id,
        task_queue=settings.SESSION_REPLAY_TASK_QUEUE,
        retry_policy=RetryPolicy(maximum_attempts=int(TEMPORAL_WORKFLOW_MAX_ATTEMPTS)),
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        execution_timeout=RASTERIZE_WORKFLOW_TIMEOUT,
        search_attributes=_recording_search_attributes(team_id, session_id),
    )


def recording_deletion_workflow_id(team_id: int, form_nonce: uuid.UUID, kind: str, dry_run: bool, scope: str) -> str:
    return RecordingDeletions.workflow_id(team_id, form_nonce, kind, dry_run, scope)


def recent_recording_deletions(team_id: int) -> list[DeletionRun] | None:
    return RecordingDeletions.recent(team_id)


def recording_deletion_certificate(team_id: int, workflow_id: str) -> str | None:
    """The certificate as downloadable JSON, in the run's own shape so certificates from older runs still read."""
    certificate, _error = RecordingDeletions.certificate(team_id, workflow_id)
    return json.dumps(certificate, indent=2, default=str) if certificate is not None else None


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
