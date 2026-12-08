import sys
import math
import logging
import multiprocessing
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import suppress
from datetime import datetime, timedelta
from functools import wraps
from typing import Optional, Protocol, Union

import django
from django.conf import settings as django_settings

import dagster

from posthog.clickhouse import query_tagging
from posthog.clickhouse.client.execute import KillSwitchLevel, get_kill_switch_level
from posthog.clickhouse.query_tagging import DagsterTags
from posthog.dataclasses import frozen
from posthog.settings import TEST

# What a Dagster schedule function may return.
ScheduleResult = Union[dagster.SkipReason, dagster.RunRequest, list[dagster.RunRequest], None]


def dagster_tags(
    context: dagster.OpExecutionContext | dagster.AssetCheckExecutionContext | dagster.AssetExecutionContext,
) -> DagsterTags:
    tags = DagsterTags()
    with suppress(Exception):
        r = context.run
        tags = DagsterTags(
            job_name=r.job_name,
            run_id=r.run_id,
            tags=r.tags,
            root_run_id=r.root_run_id,
            parent_run_id=r.parent_run_id,
            job_snapshot_id=r.job_snapshot_id,
            execution_plan_snapshot_id=r.execution_plan_snapshot_id,
        )

    with suppress(Exception):
        if isinstance(context, dagster.AssetCheckExecutionContext):
            op = context.op_execution_context
            if op and op.op:
                tags.op_name = op.op.name
        elif isinstance(context, dagster.OpExecutionContext):
            if context.op:
                tags.op_name = context.op.name
        elif isinstance(context, dagster.AssetExecutionContext):
            if context.asset_key:
                tags.asset_key = context.asset_key.to_user_string()

    return tags


def settings_with_log_comment(
    context: dagster.OpExecutionContext | dagster.AssetExecutionContext | dagster.AssetCheckExecutionContext,
) -> dict[str, str]:
    qt = query_tagging.get_query_tags()
    qt.with_dagster(dagster_tags(context))
    return {"log_comment": qt.to_json()}


# Statuses under which a run's work may still land on the cluster. STARTING and STARTED runs
# execute. A CANCELING run's last ClickHouse mutation keeps applying on the server.
EXECUTING_RUN_STATUSES = (
    dagster.DagsterRunStatus.STARTING,
    dagster.DagsterRunStatus.STARTED,
    dagster.DagsterRunStatus.CANCELING,
)

ACTIVE_RUN_STATUSES = (
    dagster.DagsterRunStatus.QUEUED,
    dagster.DagsterRunStatus.NOT_STARTED,
    *EXECUTING_RUN_STATUSES,
)


def describe_runs(
    instance: dagster.DagsterInstance,
    job_names: Iterable[str],
    *,
    exclude_run_id: str,
    statuses: Sequence[dagster.DagsterRunStatus] = ACTIVE_RUN_STATUSES,
    created_after: datetime | None = None,
) -> list[str]:
    """Describe each run of these jobs that matches the statuses and creation time, except the excluded run."""
    blockers: list[str] = []
    for job_name in job_names:
        records = instance.get_run_records(
            dagster.RunsFilter(job_name=job_name, statuses=list(statuses), created_after=created_after)
        )
        blockers.extend(
            f"{job_name} run {record.dagster_run.run_id}"
            for record in records
            if record.dagster_run.run_id != exclude_run_id
        )
    return blockers


def check_for_concurrent_runs(
    context: dagster.ScheduleEvaluationContext, tags: dict[str, str]
) -> Optional[dagster.SkipReason]:
    # Get the schedule name from the context
    schedule_name = context._schedule_name
    if schedule_name is None:
        context.log.info("Skipping concurrent runs check because schedule name is not available")
        return None

    # Get the schedule definition from the repository to find the associated job
    schedule_def = context.repository_def.get_schedule_def(schedule_name)
    job_name = schedule_def.job_name

    run_records = context.instance.get_run_records(
        dagster.RunsFilter(
            job_name=job_name,
            tags=tags,
            statuses=[
                dagster.DagsterRunStatus.QUEUED,
                dagster.DagsterRunStatus.NOT_STARTED,
                dagster.DagsterRunStatus.STARTING,
                dagster.DagsterRunStatus.STARTED,
            ],
        )
    )

    if len(run_records) > 0:
        context.log.info(f"Skipping {job_name} due to {len(run_records)} active run(s)")
        return dagster.SkipReason(f"Skipping {job_name} run because another run of the same job is already active")

    return None


def skip_on_kill_switch(
    fn: Callable[[dagster.ScheduleEvaluationContext], ScheduleResult],
) -> Callable[[dagster.ScheduleEvaluationContext], ScheduleResult]:
    """Decorator that skips schedule execution while the ClickHouse kill switch is on."""

    @wraps(fn)
    def wrapper(context: dagster.ScheduleEvaluationContext) -> ScheduleResult:
        if not TEST:
            kill_switch_level = get_kill_switch_level()
            if kill_switch_level != KillSwitchLevel.OFF:
                context.log.info(f"Skipping due to ClickHouse kill switch: {kill_switch_level}")
                return dagster.SkipReason(f"ClickHouse kill switch is enabled ({kill_switch_level})")
        return fn(context)

    return wrapper


def skip_if_already_running(fn: Callable) -> Callable:
    """
    Decorator that skips schedule execution if a previous run is still active.

    Usage:
        @dagster.schedule(cron_schedule="0 0 * * *", job=my_job, execution_timezone="UTC")
        @skip_if_already_running
        def my_schedule(context: dagster.ScheduleEvaluationContext):
            return dagster.RunRequest()
    """

    @wraps(fn)
    def wrapper(context: dagster.ScheduleEvaluationContext):
        skip_reason = check_for_concurrent_runs(context, tags={})
        if skip_reason:
            return skip_reason
        return fn(context)

    return wrapper


def chunk_ranges(start: datetime, end: datetime, chunk_days: int) -> list[tuple[datetime, datetime]]:
    """Split [start, end) into <=chunk_days sub-windows, newest first.

    Newest-first so recent data (which carries the shortest TTL and is requested
    most) is refreshed before older history is backfilled.
    """
    chunks = []
    cur_end = end
    step = timedelta(days=max(chunk_days, 1))
    while cur_end > start:
        cur_start = max(start, cur_end - step)
        chunks.append((cur_start, cur_end))
        cur_end = cur_start
    return chunks


def bounded_batches[T](items: Sequence[T], *, max_batches: int, min_batch_size: int) -> list[list[T]]:
    """Split `items` into at most `max_batches` batches of at least `min_batch_size` items each.

    Dagster+ bills one credit per op execution. A job that maps one op over each batch
    therefore costs one credit per batch. A fixed batch count keeps that cost flat as the
    input grows. Fixed-size batches make the cost grow with the fleet instead.
    """
    if max_batches < 1 or min_batch_size < 1:
        raise ValueError(f"max_batches and min_batch_size must be >= 1, got {max_batches} and {min_batch_size}")
    batch_size = max(min_batch_size, math.ceil(len(items) / max_batches))
    return [list(items[index : index + batch_size]) for index in range(0, len(items), batch_size)]


class LogContext(Protocol):
    """The part of a Dagster op context that shard code uses, so a child process can stand in for it."""

    @property
    def log(self) -> logging.Logger: ...


@frozen
class ProcessLogContext:
    log: logging.Logger


def run_in_processes[T, R](fn: Callable[[T], R], items: Sequence[T]) -> list[R]:
    """Run `fn` on each item in its own spawned process and return the results in item order.

    Dagster+ bills one credit per op execution. A job that needs one process per CPU-bound shard
    runs the shards here, inside one op, instead of mapping one op over each shard. `fn` must be a
    module-level function, and items and results must pickle. Each process runs `django.setup()`
    before its item. Every item runs to the end even when another fails or exits, and the first
    failure is raised after all of them finish.

    Under tests the items run in this process, because a spawned process does not use the test
    database.
    """
    if django_settings.TEST or len(items) <= 1:
        return [fn(item) for item in items]

    # Dagster puts the code directory on sys.path only while it imports the code location. A spawned
    # process copies sys.path, so without this it cannot import posthog.
    if django_settings.BASE_DIR not in sys.path:
        sys.path.insert(0, django_settings.BASE_DIR)

    # One single-worker pool per item, because a process that exits abruptly breaks its whole pool.
    spawn = multiprocessing.get_context("spawn")
    pools = [ProcessPoolExecutor(max_workers=1, mp_context=spawn, initializer=django.setup) for _ in items]
    try:
        futures = [pool.submit(fn, item) for pool, item in zip(pools, items, strict=True)]
        pool_by_future = dict(zip(futures, pools, strict=True))
        pending = set(futures)
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            # A finished worker keeps all the memory its item used until its pool shuts down. Shut it
            # down now, so the items that are done do not hold memory while the slowest item runs.
            for future in done:
                pool_by_future[future].shutdown(wait=True)
    except BaseException:
        # Dagster cancels an op by interrupting this process only. Without this, shutdown would wait
        # for every child to finish its item.
        for pool in pools:
            pool.terminate_workers()
        raise
    finally:
        for pool in pools:
            pool.shutdown(wait=True)

    for future in futures:
        error = future.exception()
        if error is not None:
            raise error
    return [future.result() for future in futures]
