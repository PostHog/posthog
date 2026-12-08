from collections import Counter

from django.db.models import QuerySet

from temporalio import activity

from posthog.models.team import Team
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.logger import get_logger

from ...facade.enums import CheckRunStatus, CheckSeverity
from ...logic.runner import (
    STAGED_FILES_UNREADABLE,
    SUBJECT_NAME_TAKEN,
    CheckOutcome,
    record_unrunnable_check,
    run_check,
    staged_subject_is_reachable,
    staged_subject_name_is_taken,
)
from ...logic.staged_audit import StagedSubjectOverride
from ...models import DataQualityCheck, DataQualityCheckRun, DataQualitySuiteRun
from ..contracts import BatchOutcome, RunCheckBatchInputs

LOGGER = get_logger(__name__)


@activity.defn
async def run_check_batch_activity(inputs: RunCheckBatchInputs) -> BatchOutcome:
    async with Heartbeater():
        return await database_sync_to_async_pool(_run_batch)(inputs)


def _record_unaudited_batch(
    checks: "QuerySet[DataQualityCheck]",
    suite_run: DataQualitySuiteRun,
    team: Team,
    staged: StagedSubjectOverride,
) -> BatchOutcome:
    """Error every check in the batch; only a taken view name counts error-severity checks as blocking."""
    reason = SUBJECT_NAME_TAKEN if staged_subject_name_is_taken(team, staged) else STAGED_FILES_UNREADABLE
    errored = 0
    failed_blocking = 0
    for check in checks:
        result = record_unrunnable_check(check, suite_run, team, reason, audited_staged_refresh=True)
        errored += 1
        if check.severity == CheckSeverity.ERROR and _blocks_the_publish(result, staged):
            failed_blocking += 1
    LOGGER.warning("Could not audit staged files", suite_run_id=str(suite_run.id), checks=errored)
    return BatchOutcome(errored=errored, failed_blocking=failed_blocking)


def _blocks_the_publish(result: CheckOutcome, staged: StagedSubjectOverride | None) -> bool:
    if result.status is CheckRunStatus.FAILED:
        return True
    return staged is not None and result.error == SUBJECT_NAME_TAKEN


def _run_batch(inputs: RunCheckBatchInputs) -> BatchOutcome:
    team = Team.objects.get(id=inputs.team_id)
    suite_run = DataQualitySuiteRun.objects.for_team(inputs.team_id).get(id=inputs.suite_run_id)
    checks = (
        DataQualityCheck.objects.for_team(inputs.team_id)
        .filter(id__in=inputs.check_ids, enabled=True, deleted=False)
        .select_related("created_by", "definition_author")
    )

    DataQualityCheckRun.objects.for_team(inputs.team_id).filter(
        suite_run=suite_run, quality_check_id__in=inputs.check_ids
    ).delete()

    staged = None
    database_cache: dict = {}
    if inputs.staged_queryable_folder and inputs.staged_saved_query_id:
        staged = StagedSubjectOverride(
            saved_query_id=inputs.staged_saved_query_id,
            queryable_folder=inputs.staged_queryable_folder,
        )
        if not staged_subject_is_reachable(team, staged, database_cache):
            return _record_unaudited_batch(checks, suite_run, team, staged)

    counts: Counter[str] = Counter()
    failed_blocking = 0
    for check in checks:
        # run_check records a compile or query failure as an errored run rather than raising: one
        # broken check must not fail the activity and take its whole batch down with it.
        result = run_check(check, suite_run, team, staged=staged, database_cache=database_cache)
        counts[result.status] += 1
        if check.severity == CheckSeverity.ERROR and _blocks_the_publish(result, staged):
            failed_blocking += 1

    LOGGER.info("Ran check batch", suite_run_id=inputs.suite_run_id, checks=len(inputs.check_ids))
    return BatchOutcome(
        passed=counts[CheckRunStatus.PASSED],
        failed=counts[CheckRunStatus.FAILED],
        errored=counts[CheckRunStatus.ERRORED],
        skipped=counts[CheckRunStatus.SKIPPED],
        failed_blocking=failed_blocking,
    )
