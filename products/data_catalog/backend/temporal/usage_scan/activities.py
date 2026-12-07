import uuid

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.models import Team
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.sync import database_sync_to_async

from ...facade.contracts import SectionFailure
from ...logic.agent_sessions import stitch_sessions_into_snapshot
from ...logic.proposed_metrics_gate import ComputeListUnavailable, project_is_eligible
from ...logic.usage_adjusted import detect_adjusted_runs_into_snapshot
from ...logic.usage_judge import AIConsentMissing
from ...logic.usage_runs import collect_metric_runs_into_snapshot
from ...logic.usage_scan import ScanAlreadyRunning, create_usage_snapshot, finalize_usage_snapshot, teams_due_for_scan
from ...logic.usage_table_sources import collect_table_sources_into_snapshot
from ...logic.usage_topics import collect_topics_into_snapshot
from ...logic.usage_uncovered import find_uncovered_into_snapshot
from .types import CreateSnapshotInput, FinalizeSnapshotInput, ScanStepInput, SectionWritten

logger = structlog.get_logger(__name__)


@activity.defn(name="data-catalog-usage-collect-metric-runs")
async def collect_metric_runs(input: ScanStepInput) -> SectionWritten:
    rows = await database_sync_to_async(collect_metric_runs_into_snapshot, thread_sensitive=False)(
        team_id=input.team_id, snapshot_id=input.snapshot_id, telemetry_team_id=input.telemetry_team_id
    )
    return SectionWritten(rows=rows)


@activity.defn(name="data-catalog-usage-stitch-sessions")
async def stitch_sessions(input: ScanStepInput) -> SectionWritten:
    rows = await stitch_sessions_into_snapshot(
        team_id=input.team_id,
        snapshot_id=input.snapshot_id,
        telemetry_team_id=input.telemetry_team_id,
        heartbeat=activity.heartbeat,
    )
    return SectionWritten(rows=rows)


@activity.defn(name="data-catalog-usage-detect-adjusted-runs")
async def detect_adjusted_runs(input: ScanStepInput) -> SectionWritten:
    rows = await detect_adjusted_runs_into_snapshot(
        team_id=input.team_id,
        snapshot_id=input.snapshot_id,
        telemetry_team_id=input.telemetry_team_id,
        heartbeat=activity.heartbeat,
    )
    return SectionWritten(rows=rows)


@activity.defn(name="data-catalog-usage-collect-topics")
async def collect_topics(input: ScanStepInput) -> SectionWritten:
    rows = await collect_topics_into_snapshot(
        team_id=input.team_id,
        snapshot_id=input.snapshot_id,
        telemetry_team_id=input.telemetry_team_id,
        heartbeat=activity.heartbeat,
    )
    return SectionWritten(rows=rows)


@activity.defn(name="data-catalog-usage-collect-table-sources")
async def collect_table_sources(input: ScanStepInput) -> SectionWritten:
    rows = await collect_table_sources_into_snapshot(
        team_id=input.team_id, snapshot_id=input.snapshot_id, telemetry_team_id=input.telemetry_team_id
    )
    return SectionWritten(rows=rows)


def _served_by_proposed_metrics(team_id: int) -> bool:
    try:
        return project_is_eligible(resolve_effective_team_id(team_id))
    except ComputeListUnavailable:
        # The project may be on the list, and the scan's drafts do not redact credentials, so the step skips it.
        logger.warning("data_catalog_usage_uncovered_compute_list_unavailable", team_id=team_id, exc_info=True)
        return True


@activity.defn(name="data-catalog-usage-find-uncovered")
async def find_uncovered(input: ScanStepInput) -> SectionWritten:
    # The weekly proposed metrics run drafts the measures of the projects that it serves, so the scan leaves them out.
    # The check is in the activity and not in the workflow, so that a running workflow replays the same commands.
    if await database_sync_to_async(_served_by_proposed_metrics, thread_sensitive=False)(input.team_id):
        logger.info("data_catalog_usage_uncovered_skipped_for_proposed_metrics", team_id=input.team_id)
        return SectionWritten(rows=0)
    rows = await find_uncovered_into_snapshot(
        team_id=input.team_id,
        snapshot_id=input.snapshot_id,
        telemetry_team_id=input.telemetry_team_id,
        heartbeat=activity.heartbeat,
    )
    return SectionWritten(rows=rows)


@activity.defn(name="data-catalog-usage-list-teams")
async def list_teams_due() -> list[int]:
    return await database_sync_to_async(teams_due_for_scan, thread_sensitive=False)()


@activity.defn(name="data-catalog-usage-create-snapshot")
async def create_snapshot(input: CreateSnapshotInput) -> uuid.UUID:
    try:
        snapshot = await database_sync_to_async(create_usage_snapshot, thread_sensitive=False)(
            input.team_id, input.lookback_days, snapshot_id=input.snapshot_id
        )
    except ScanAlreadyRunning:
        raise ApplicationError("A usage scan is already running for this team.", non_retryable=True)
    except AIConsentMissing:
        raise ApplicationError("This organization has not approved AI data processing.", non_retryable=True)
    except Team.DoesNotExist:
        raise ApplicationError("The team no longer exists.", non_retryable=True)
    return snapshot.id


@activity.defn(name="data-catalog-usage-finalize-snapshot")
async def finalize_snapshot(input: FinalizeSnapshotInput) -> None:
    failures = [SectionFailure(section=step.section, reason=step.reason) for step in input.failed_sections]
    await database_sync_to_async(finalize_usage_snapshot, thread_sensitive=False)(
        input.team_id, input.snapshot_id, error=input.error, failed_sections=failures
    )
