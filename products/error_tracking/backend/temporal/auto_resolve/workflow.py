import asyncio
from datetime import timedelta

from temporalio import common, workflow
from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.temporal.common.base import PostHogWorkflow

with workflow.unsafe.imports_passed_through():
    from products.error_tracking.backend.logic.auto_resolve import SweepProgress
    from products.error_tracking.backend.temporal.auto_resolve.activities import (
        list_auto_resolve_teams,
        resolve_quiet_issues,
    )

WORKFLOW_NAME = "error-tracking-auto-resolve"
TEAM_CONCURRENCY = 4
RETRY = common.RetryPolicy(maximum_attempts=3)


@frozen
class AutoResolveInputs:
    dry_run: bool = False


@workflow.defn(name=WORKFLOW_NAME)
class ErrorTrackingAutoResolveWorkflow(PostHogWorkflow):
    inputs_cls = AutoResolveInputs
    inputs_optional = True

    @workflow.run
    async def run(self, inputs: AutoResolveInputs | None = None) -> None:
        inputs = inputs or AutoResolveInputs()
        team_ids = await workflow.execute_activity(
            list_auto_resolve_teams,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RETRY,
        )

        async def process_team(team_id: int) -> None:
            as_of = workflow.now()
            progress = SweepProgress()
            while True:
                progress = await workflow.execute_activity(
                    resolve_quiet_issues,
                    args=[team_id, inputs.dry_run, as_of, progress],
                    start_to_close_timeout=timedelta(minutes=10),
                    retry_policy=RETRY,
                )
                if progress.after_id is None:
                    return

        failed = 0
        for start in range(0, len(team_ids), TEAM_CONCURRENCY):
            batch = team_ids[start : start + TEAM_CONCURRENCY]
            results = await asyncio.gather(*(process_team(team_id) for team_id in batch), return_exceptions=True)
            for team_id, result in zip(batch, results, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    failed += 1
                    workflow.logger.error("error_tracking.auto_resolve.team_failed", extra={"team_id": team_id})
        if failed:
            raise ApplicationError(f"Auto-resolve failed for {failed} projects", non_retryable=True)
