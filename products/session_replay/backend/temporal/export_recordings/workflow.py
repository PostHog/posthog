import asyncio
import collections
import dataclasses
from datetime import timedelta

from temporalio import common, workflow
from temporalio.exceptions import ActivityError, ApplicationError

from posthog.temporal.common.base import PostHogWorkflow

from products.session_replay.backend.temporal.export_recordings.activities import (
    EXPORT_POOL_WAIT_SECONDS,
    check_destination,
    export_shard,
    load_day_viewports,
    wait_for_export_pool,
    write_summary,
)
from products.session_replay.backend.temporal.export_recordings.types import (
    CheckDestinationInput,
    DayViewportsInput,
    ExportPoolInput,
    ExportRecordingsInput,
    ExportShardInput,
    ExportTotals,
    WriteSummaryInput,
    day_range,
)

# Keeps each run's history well under Temporal's event limit; longer exports continue as new.
MAX_SHARDS_PER_RUN = 2000


def shard_name(day: str, shard: int) -> str:
    return f"{day}:{shard}"


def shard_plan(input: ExportRecordingsInput) -> list[tuple[str, int]]:
    """Every (day, shard) pair to run, oldest day first, so the sessions closest to expiry go first."""
    days = [day.isoformat() for day in day_range(input.date_from, input.date_to)]
    plan = [(day, shard) for day in days for shard in range(input.shards_per_day)]
    if input.only_shards is not None:
        plan = [(day, shard) for day, shard in plan if shard_name(day, shard) in input.only_shards]
    return plan


@workflow.defn(name="export-recordings")
class ExportRecordingsWorkflow(PostHogWorkflow):
    """Exports a team's recordings to the customer's S3 bucket, one file per session."""

    inputs_cls = ExportRecordingsInput

    @workflow.run
    async def run(self, input: ExportRecordingsInput) -> ExportTotals:
        started_at = input.started_at or workflow.now().isoformat()
        if input.next_shard == 0:
            await workflow.execute_activity(
                check_destination,
                CheckDestinationInput(team_id=input.team_id, destination=input.destination, run_id=input.run_id),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=common.RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=10)),
            )
        plan = shard_plan(input)
        batch = plan[input.next_shard : input.next_shard + MAX_SHARDS_PER_RUN]
        semaphore = asyncio.Semaphore(input.max_parallel_shards)
        day_shards = collections.Counter(day for day, _ in batch)
        # A day's shards share one viewport read, which the day's first shard to start begins.
        day_viewports: dict[str, asyncio.Task[None]] = {}
        # A viewport read can outlast the pool's scale-down window, so each day waits for the pool after its read.
        day_pools: dict[str, asyncio.Task[None]] = {}

        async def run_shard(day: str, shard: int) -> ExportTotals | None:
            async with semaphore:
                try:
                    if day not in day_viewports:
                        day_viewports[day] = asyncio.create_task(self._load_day_viewports(input, day))
                    await day_viewports[day]
                    if day not in day_pools:
                        # Days wait together, so a day counts only its own shards in the pool's scaling metric.
                        pool_shards = min(input.max_parallel_shards, day_shards[day])
                        day_pools[day] = asyncio.create_task(self._wait_for_export_pool(input, pool_shards))
                    await day_pools[day]
                    return await self._export_shard(input, day, shard)
                except ActivityError:
                    # One shard out of retries must not throw away the others' work. The summary lists it.
                    workflow.logger.warning("Export shard failed", extra={"day": day, "shard": shard})
                    return None

        totals = input.totals
        failed_shards = list(input.failed_shards)
        results = await asyncio.gather(*(run_shard(day, shard) for day, shard in batch))
        for (day, shard), result in zip(batch, results):
            if result is None:
                failed_shards.append(shard_name(day, shard))
            else:
                totals = totals.add(result)

        next_shard = input.next_shard + len(batch)
        if next_shard < len(plan):
            workflow.continue_as_new(
                dataclasses.replace(
                    input,
                    next_shard=next_shard,
                    totals=totals,
                    failed_shards=tuple(failed_shards),
                    started_at=started_at,
                )
            )

        await workflow.execute_activity(
            write_summary,
            WriteSummaryInput(
                team_id=input.team_id,
                destination=input.destination,
                quote_id=input.quote_id,
                run_id=input.run_id,
                shards_per_day=input.shards_per_day,
                started_at=started_at,
                totals=totals,
                failed_shards=tuple(failed_shards),
                complete=not failed_shards and input.only_shards is None,
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=common.RetryPolicy(maximum_attempts=5),
        )
        if failed_shards:
            raise ApplicationError(
                f"{len(failed_shards)} shards failed: {','.join(failed_shards)}. Rerun them with --shards.",
                non_retryable=True,
            )
        return totals

    @staticmethod
    async def _load_day_viewports(input: ExportRecordingsInput, day: str) -> None:
        await workflow.execute_activity(
            load_day_viewports,
            DayViewportsInput(
                team_id=input.team_id,
                run_id=input.run_id,
                day=day,
                shards_per_day=input.shards_per_day,
                session_ids_prefix=input.session_ids_prefix,
            ),
            start_to_close_timeout=timedelta(hours=3),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=common.RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=30)),
        )

    @staticmethod
    async def _wait_for_export_pool(input: ExportRecordingsInput, shards: int) -> None:
        try:
            await workflow.execute_activity(
                wait_for_export_pool,
                ExportPoolInput(run_id=input.run_id, shards=shards),
                start_to_close_timeout=timedelta(seconds=EXPORT_POOL_WAIT_SECONDS + 120),
                heartbeat_timeout=timedelta(minutes=1),
                retry_policy=common.RetryPolicy(maximum_attempts=2),
            )
        except ActivityError:
            # The wait only spares the first shards a cold pool, so its failure must not stop the export.
            workflow.logger.warning("Export pool wait failed")

    @staticmethod
    async def _export_shard(input: ExportRecordingsInput, day: str, shard: int) -> ExportTotals:
        return await workflow.execute_activity(
            export_shard,
            ExportShardInput(
                team_id=input.team_id,
                destination=input.destination,
                run_id=input.run_id,
                day=day,
                shard=shard,
                session_ids_prefix=input.session_ids_prefix,
            ),
            start_to_close_timeout=timedelta(hours=12),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=common.RetryPolicy(
                maximum_attempts=10,
                initial_interval=timedelta(seconds=30),
                maximum_interval=timedelta(minutes=10),
            ),
        )
