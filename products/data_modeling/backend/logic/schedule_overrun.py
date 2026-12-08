"""Refreshes a saved query's cadence tier skipped because the run before it was still going."""

import re
import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from django.db.models import F, Window
from django.db.models.functions import RowNumber

from posthog.dataclasses import frozen

from products.data_modeling.backend.facade.contracts import ScheduleOverrun
from products.data_modeling.backend.models.data_modeling_job import DataModelingJob, DataModelingJobEngine

SCHEDULE_OVERRUN_LOOKBACK = timedelta(days=1)
_SCHEDULED_RUN_ID = re.compile(r"^(execute-dag-[0-9a-f-]{36}:(\d+)(?::\d+)?)-(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)$")


@frozen
class ScheduledRun:
    schedule_id: str
    interval: timedelta
    at: datetime


def scheduled_run(parent_workflow_id: str | None) -> ScheduledRun | None:
    match = _SCHEDULED_RUN_ID.match(parent_workflow_id or "")
    if match is None:
        return None
    schedule_id, interval_seconds, scheduled_at = match.groups()
    return ScheduledRun(
        schedule_id=schedule_id,
        interval=timedelta(seconds=int(interval_seconds)),
        at=datetime.fromisoformat(scheduled_at),
    )


def schedule_overrun(latest: ScheduledRun, previous: ScheduledRun) -> ScheduleOverrun | None:
    if latest.schedule_id != previous.schedule_id:
        return None
    skipped_refreshes = round((latest.at - previous.at) / latest.interval) - 1
    if skipped_refreshes < 1:
        return None
    return ScheduleOverrun(interval=latest.interval, skipped_refreshes=skipped_refreshes, at=latest.at)


def schedule_overruns_by_saved_query(
    team_id: int, saved_query_ids: Iterable[str | uuid.UUID]
) -> dict[str, ScheduleOverrun]:
    ids = [str(saved_query_id) for saved_query_id in saved_query_ids]
    if not ids:
        return {}

    latest_two_runs = (
        DataModelingJob.objects.filter(
            team_id=team_id,
            saved_query_id__in=ids,
            engine=DataModelingJobEngine.CLICKHOUSE,
            last_run_at__gte=datetime.now(UTC) - SCHEDULE_OVERRUN_LOOKBACK,
            parent_workflow_id__regex=_SCHEDULED_RUN_ID.pattern,
        )
        .annotate(recency=Window(RowNumber(), partition_by=F("saved_query_id"), order_by=F("last_run_at").desc()))
        .filter(recency__lte=2)
        .order_by("saved_query_id", "recency")
        .values_list("saved_query_id", "parent_workflow_id")
    )
    runs_by_saved_query: dict[str, list[ScheduledRun]] = defaultdict(list)
    for saved_query_id, parent_workflow_id in latest_two_runs:
        run = scheduled_run(parent_workflow_id)
        if run is not None:
            runs_by_saved_query[str(saved_query_id)].append(run)

    return {
        saved_query_id: overrun
        for saved_query_id, runs in runs_by_saved_query.items()
        if len(runs) == 2 and (overrun := schedule_overrun(*runs)) is not None
    }
