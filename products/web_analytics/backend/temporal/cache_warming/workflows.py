import asyncio
from collections import Counter
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from posthog.temporal.common.base import PostHogWorkflow

with workflow.unsafe.imports_passed_through():
    from products.web_analytics.backend.temporal.cache_warming.activities import (
        INVALID_INPUTS_ERROR,
        delete_run_queries_activity,
        invalid_inputs_reason,
        publish_volume_floor_activity,
        run_key_for,
        select_warmable_queries_activity,
        warm_shard_activity,
    )
    from products.web_analytics.backend.temporal.cache_warming.types import (
        EXECUTION_TIMEOUT,
        WORKFLOW_NAME,
        CacheWarmingInputs,
        CacheWarmingResult,
        SelectionInputs,
        ShardInputs,
    )

SHORT_ACTIVITY_RETRY = RetryPolicy(initial_interval=timedelta(seconds=10), maximum_attempts=3)
SHARD_TIMEOUT = timedelta(hours=3, minutes=15)
SHARD_HEARTBEAT_TIMEOUT = timedelta(minutes=5)
SHARD_RETRY = RetryPolicy(initial_interval=timedelta(seconds=30), maximum_attempts=3)


@workflow.defn(name=WORKFLOW_NAME)
class WebAnalyticsCacheWarmingWorkflow(PostHogWorkflow):
    inputs_cls = CacheWarmingInputs
    inputs_optional = True

    @workflow.run
    async def run(self, inputs: CacheWarmingInputs) -> CacheWarmingResult:
        invalid = invalid_inputs_reason(inputs)
        if invalid is not None:
            raise ApplicationError(invalid, type=INVALID_INPUTS_ERROR, non_retryable=True)
        started_at = workflow.now()
        run_key = run_key_for(started_at, workflow.info().run_id)
        deadline = started_at + EXECUTION_TIMEOUT
        scoped = bool(inputs.team_ids) or inputs.limit > 0
        if not inputs.dry_run and not scoped:
            await workflow.execute_activity(
                publish_volume_floor_activity,
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=SHORT_ACTIVITY_RETRY,
            )
        try:
            selection = await workflow.execute_activity(
                select_warmable_queries_activity,
                SelectionInputs(run_key=run_key, request=inputs),
                start_to_close_timeout=timedelta(minutes=20),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=SHORT_ACTIVITY_RETRY,
            )
            if inputs.dry_run:
                return CacheWarmingResult(
                    shape_count=selection.shape_count, team_count=selection.team_count, outcomes={}
                )
            shard_budget = deadline - workflow.now()
            results = await asyncio.gather(
                *(
                    workflow.execute_activity(
                        warm_shard_activity,
                        ShardInputs(
                            run_key=run_key,
                            shard_index=shard_index,
                            mode=inputs.mode,
                            release_window_seconds=inputs.release_window_seconds,
                        ),
                        schedule_to_close_timeout=shard_budget,
                        start_to_close_timeout=SHARD_TIMEOUT,
                        heartbeat_timeout=SHARD_HEARTBEAT_TIMEOUT,
                        retry_policy=SHARD_RETRY,
                    )
                    for shard_index in range(selection.shard_count)
                ),
                return_exceptions=True,
            )
        finally:
            await workflow.execute_activity(
                delete_run_queries_activity,
                run_key,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=SHORT_ACTIVITY_RETRY,
            )

        outcomes: Counter[str] = Counter()
        failures: list[BaseException] = []
        for result in results:
            if isinstance(result, BaseException):
                failures.append(result)
            else:
                outcomes.update(result.outcomes)
        workflow.logger.info(
            "Web analytics cache warming finished",
            extra={
                "shape_count": selection.shape_count,
                "team_count": selection.team_count,
                "shards_failed": len(failures),
                **outcomes,
            },
        )
        if failures:
            raise ApplicationError(
                f"{len(failures)} of {selection.shard_count} warming shards failed", non_retryable=True
            ) from failures[0]
        return CacheWarmingResult(
            shape_count=selection.shape_count,
            team_count=selection.team_count,
            outcomes=dict(outcomes),
        )
