"""Database access for sinks and sink runs.

A sink is one place a schema's rows go. A sink run records what happened to one sink in one
sync run. The run's sinks are fixed when the run starts, and the job completes only when every
one of them has loaded its last batch.

Every row carries the job's own `team_id`, as the delivery records do, so the queries scope to
it with `canonical=True`.
"""

from __future__ import annotations

from typing import Literal

from django.db import transaction
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.facade.contracts import ExternalDataJobSinkRun
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    get_or_create_warehouse_destination,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_sink import ExternalDataSink, ExternalDataSinkRun
from products.warehouse_sources.backend.temporal.data_imports.metrics import LOCK_TAKEOVER_LATEST_ERROR

logger = structlog.get_logger(__name__)

SinkCompletion = Literal["no_sink_runs", "job_closed", "waiting", "all_done"]


@frozen
class RunSink:
    """One sink of a run, as the producer needs it to route a batch."""

    sink_id: str
    # None for the PostHog warehouse, which the loader writes through delta, not a destination writer.
    external_destination_id: str | None


@frozen
class WarehousePostLoadResult:
    queryable_folder: str | None
    table_size_written: bool


def create_sink_runs(*, job_id: str, team_id: int, schema_id: str, destination_ids: list[str]) -> None:
    """Create one `running` sink run per destination of the run.

    An empty list means the PostHog warehouse only, as everywhere else. Does nothing unless the
    job is still Running, so a run the workflow already closed never gets sinks.
    """
    with transaction.atomic():
        status = (
            ExternalDataJob.objects.select_for_update()
            .filter(id=job_id, team_id=team_id)
            .values_list("status", flat=True)
            .first()
        )
        if status != ExternalDataJob.Status.RUNNING:
            return

        if not ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id).exists():
            return
        if destination_ids:
            # Re-scoped so a sink never points at another team's destination. Not `canonical`: a
            # destination belongs to the project, and an environment's job carries the environment id.
            team_destination_ids = [
                str(destination_id)
                for destination_id in ExternalDataDestination.objects.for_team(team_id)
                .filter(id__in=destination_ids)
                .values_list("id", flat=True)
            ]
            if len(team_destination_ids) != len(set(destination_ids)):
                logger.warning(
                    "sink_destinations_dropped",
                    external_data_job_id=job_id,
                    team_id=team_id,
                    requested=sorted(destination_ids),
                    kept=sorted(team_destination_ids),
                )
            destination_ids = team_destination_ids
        else:
            destination_ids = [str(get_or_create_warehouse_destination(team_id).id)]

        sinks = ExternalDataSink.objects.for_team(team_id, canonical=True)
        sinks.bulk_create(
            [
                ExternalDataSink(
                    team_id=team_id,
                    schema_id=schema_id,
                    destination_id=destination_id,
                    role=ExternalDataSink.Role.PRIMARY,
                )
                for destination_id in destination_ids
            ],
            ignore_conflicts=True,
        )
        sink_ids = list(
            sinks.filter(
                schema_id=schema_id, destination_id__in=destination_ids, role=ExternalDataSink.Role.PRIMARY
            ).values_list("id", flat=True)
        )

        ExternalDataSinkRun.objects.for_team(team_id, canonical=True).bulk_create(
            [ExternalDataSinkRun(team_id=team_id, job_id=job_id, sink_id=sink_id) for sink_id in sink_ids],
            ignore_conflicts=True,
        )


def run_sinks_for_job(*, job_id: str, team_id: int) -> list[RunSink]:
    """The sinks of a run, in a stable order. Empty when the job has no sink runs."""
    rows = (
        ExternalDataSinkRun.objects.for_team(team_id, canonical=True)
        .filter(job_id=job_id)
        .order_by("sink_id")
        .values_list("sink_id", "sink__destination_id", "sink__destination__type")
    )
    return [
        RunSink(
            sink_id=str(sink_id),
            external_destination_id=(
                None if destination_type == ExternalDataDestination.Type.POSTHOG_WAREHOUSE else str(destination_id)
            ),
        )
        for sink_id, destination_id, destination_type in rows
    ]


def has_several_sinks(*, job_id: str, team_id: int) -> bool:
    return ExternalDataSinkRun.objects.for_team(team_id, canonical=True).filter(job_id=job_id).count() > 1


def complete_sink_run(*, job_id: str, team_id: int, sink_id: str | None) -> SinkCompletion:
    """Record that a sink loaded its last batch, and say whether the job may complete.

    Must run inside the caller's transaction, which then writes the job's status: the job row
    lock taken here keeps two sinks finishing at once from both seeing the other one waiting.

    With no `sink_id` (a row queued by a producer that predates sinks), every running sink run
    completes, since that row carried the batch to every destination.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("complete_sink_run must run inside the transaction that writes the job's status")
    runs = ExternalDataSinkRun.objects.for_team(team_id, canonical=True).filter(job_id=job_id)
    if not runs.exists():
        return "no_sink_runs"

    job = (
        ExternalDataJob.objects.select_for_update()
        .filter(id=job_id, team_id=team_id)
        .values_list("status", "latest_error")
        .first()
    )
    if job is None:
        return "job_closed"
    status, latest_error = job
    # A lock takeover fails the job while its batches may still land. Its sinks may then complete
    # again, and the job completes only if every one of them does.
    takeover_failed = status == ExternalDataJob.Status.FAILED and latest_error == LOCK_TAKEOVER_LATEST_ERROR
    if status != ExternalDataJob.Status.RUNNING and not takeover_failed:
        return "job_closed"

    completable = [ExternalDataSinkRun.Status.RUNNING]
    if takeover_failed:
        completable.append(ExternalDataSinkRun.Status.CANCELLED)
    to_complete = runs.filter(status__in=completable)
    if sink_id is not None:
        to_complete = to_complete.filter(sink_id=sink_id)
    now = timezone.now()
    to_complete.update(status=ExternalDataSinkRun.Status.COMPLETED, finished_at=now, updated_at=now)

    if runs.exclude(status=ExternalDataSinkRun.Status.COMPLETED).exists():
        return "waiting"
    return "all_done"


def reopen_sink_runs(*, job_id: str, team_id: int) -> None:
    """Set the completed sink runs of a running job back to running.

    For an attempt that extracts from the start: it sends every sink a new last batch, so a sink
    an earlier attempt completed must not count as done for this one.
    """
    ExternalDataSinkRun.objects.for_team(team_id, canonical=True).filter(
        job_id=job_id, job__status=ExternalDataJob.Status.RUNNING, status=ExternalDataSinkRun.Status.COMPLETED
    ).update(
        status=ExternalDataSinkRun.Status.RUNNING,
        finished_at=None,
        queryable_folder=None,
        table_size_written=None,
        updated_at=timezone.now(),
    )


def close_sink_runs(*, job_id: str, team_id: int, job_status: str, rows_synced: int) -> None:
    """Close the sink runs of a job that reached a final status.

    Completed: every running sink run completes, and each completed one gets the job's rows, once. Any other
    final status cancels the running ones and leaves completed and failed ones as they are.
    """
    runs = ExternalDataSinkRun.objects.for_team(team_id, canonical=True).filter(job_id=job_id)
    now = timezone.now()
    if job_status == ExternalDataJob.Status.COMPLETED:
        runs.filter(status=ExternalDataSinkRun.Status.RUNNING).update(
            status=ExternalDataSinkRun.Status.COMPLETED, finished_at=now, updated_at=now
        )
        # Set once: a redelivered last batch writes Completed again, and the job's count is not
        # guaranteed to stay put after the first completion.
        runs.filter(status=ExternalDataSinkRun.Status.COMPLETED, rows_synced__isnull=True).update(
            rows_synced=rows_synced, updated_at=now
        )
        return

    runs.filter(status=ExternalDataSinkRun.Status.RUNNING).update(
        status=ExternalDataSinkRun.Status.CANCELLED, finished_at=now, updated_at=now
    )


def fail_sink_run(*, job_id: str, team_id: int, sink_id: str, error: str) -> bool:
    """Mark a running sink run failed with the error that ended it. Returns whether it changed."""
    now = timezone.now()
    updated = (
        ExternalDataSinkRun.objects.for_team(team_id, canonical=True)
        .filter(job_id=job_id, sink_id=sink_id, status=ExternalDataSinkRun.Status.RUNNING)
        .update(status=ExternalDataSinkRun.Status.FAILED, latest_error=error, finished_at=now, updated_at=now)
    )
    return updated > 0


def save_post_load_result(
    *, job_id: str, team_id: int, sink_id: str, queryable_folder: str | None, table_size_written: bool
) -> None:
    """Keep the warehouse sink's post-load result for whichever sink completes the job last."""
    ExternalDataSinkRun.objects.for_team(team_id, canonical=True).filter(job_id=job_id, sink_id=sink_id).update(
        queryable_folder=queryable_folder, table_size_written=table_size_written, updated_at=timezone.now()
    )


def saved_post_load_result(*, job_id: str, team_id: int) -> WarehousePostLoadResult | None:
    """The warehouse sink's saved post-load result, or None when the job has no warehouse sink that saved one."""
    row = (
        ExternalDataSinkRun.objects.for_team(team_id, canonical=True)
        .filter(
            job_id=job_id,
            sink__destination__type=ExternalDataDestination.Type.POSTHOG_WAREHOUSE,
            sink__role=ExternalDataSink.Role.PRIMARY,
            table_size_written__isnull=False,
        )
        .values_list("queryable_folder", "table_size_written")
        .first()
    )
    if row is None:
        return None
    queryable_folder, table_size_written = row
    return WarehousePostLoadResult(queryable_folder=queryable_folder, table_size_written=bool(table_size_written))


def sink_runs_for_jobs(*, team_id: int, job_ids: list[str]) -> dict[str, list[ExternalDataJobSinkRun]]:
    """The sink runs of each job, keyed by job id, in one query. A job without sink runs is absent."""
    rows = (
        ExternalDataSinkRun.objects.for_team(team_id, canonical=True)
        .filter(job_id__in=job_ids)
        .order_by("sink__destination__name", "sink_id")
        .values_list(
            "job_id",
            "sink__destination_id",
            "sink__destination__name",
            "sink__destination__type",
            "sink__role",
            "status",
            "rows_synced",
            "latest_error",
        )
    )
    by_job: dict[str, list[ExternalDataJobSinkRun]] = {}
    for job_id, destination_id, name, destination_type, role, status, rows_synced, latest_error in rows:
        by_job.setdefault(str(job_id), []).append(
            ExternalDataJobSinkRun(
                destination_id=str(destination_id),
                destination_name=name,
                destination_type=destination_type,
                role=role,
                status=status,
                rows_synced=rows_synced,
                latest_error=latest_error,
            )
        )
    return by_job
