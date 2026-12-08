"""Refreshes a saved query's cadence tier skipped because the run before it was still going."""

import re
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta

from django.db.models import F, Max, Window
from django.db.models.functions import RowNumber

from posthog.dataclasses import frozen

from products.data_modeling.backend.facade.contracts import ScheduleOverrun
from products.data_modeling.backend.logic.node_frequency import finest_scheduled_cadences
from products.data_modeling.backend.models.data_modeling_job import DataModelingJob, DataModelingJobEngine

SCHEDULE_OVERRUN_NOTICE_WINDOW = timedelta(days=1)
SCHEDULED_RUN_LOOKBACK = timedelta(days=3)
_SCHEDULED_RUN_ID = re.compile(r"^(execute-dag-[0-9a-f-]{36}:(\d+)(?::\d+)?)-(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)$")


@frozen
class ScheduledRun:
    workflow_id: str
    schedule_id: str
    interval: timedelta
    at: datetime


@frozen
class LastTwoRuns:
    latest: ScheduledRun
    previous: ScheduledRun

    @property
    def skipped_refreshes(self) -> int:
        if self.latest.schedule_id != self.previous.schedule_id:
            return 0
        return max(round((self.latest.at - self.previous.at) / self.latest.interval) - 1, 0)


def scheduled_run(parent_workflow_id: str | None) -> ScheduledRun | None:
    match = _SCHEDULED_RUN_ID.match(parent_workflow_id or "")
    if match is None:
        return None
    schedule_id, interval_seconds, scheduled_at = match.groups()
    return ScheduledRun(
        workflow_id=match.group(0),
        schedule_id=schedule_id,
        interval=timedelta(seconds=int(interval_seconds)),
        at=datetime.fromisoformat(scheduled_at),
    )


def schedule_overruns_by_saved_query(
    team_id: int, saved_query_ids: Iterable[str | uuid.UUID]
) -> dict[str, ScheduleOverrun]:
    notice_start = datetime.now(UTC) - SCHEDULE_OVERRUN_NOTICE_WINDOW
    gaps = {
        saved_query_id: runs
        for saved_query_id, runs in _last_two_scheduled_runs(team_id, saved_query_ids).items()
        if runs.skipped_refreshes > 0 and runs.latest.at >= notice_start
    }
    if not gaps:
        return {}

    run_ends = _run_end_times(team_id, [runs.previous for runs in gaps.values()])
    cadences = finest_scheduled_cadences(team_id, gaps.keys())
    return {
        saved_query_id: ScheduleOverrun(
            interval=runs.latest.interval, skipped_refreshes=runs.skipped_refreshes, at=runs.latest.at
        )
        for saved_query_id, runs in gaps.items()
        if _still_going_at_next_refresh(runs.previous, run_ends)
        and cadences.get(saved_query_id) == runs.latest.interval
    }


def _last_two_scheduled_runs(team_id: int, saved_query_ids: Iterable[str | uuid.UUID]) -> dict[str, LastTwoRuns]:
    ids = [str(saved_query_id) for saved_query_id in saved_query_ids]
    if not ids:
        return {}

    latest_two_jobs = (
        DataModelingJob.objects.filter(
            team_id=team_id,
            saved_query_id__in=ids,
            engine=DataModelingJobEngine.CLICKHOUSE,
            last_run_at__gte=datetime.now(UTC) - SCHEDULED_RUN_LOOKBACK,
            parent_workflow_id__regex=_SCHEDULED_RUN_ID.pattern,
        )
        .annotate(recency=Window(RowNumber(), partition_by=F("saved_query_id"), order_by=F("last_run_at").desc()))
        .filter(recency__lte=2)
        .order_by("saved_query_id", "recency")
        .values_list("saved_query_id", "parent_workflow_id")
    )
    runs_by_saved_query: dict[str, list[ScheduledRun]] = defaultdict(list)
    for saved_query_id, parent_workflow_id in latest_two_jobs:
        run = scheduled_run(parent_workflow_id)
        if run is not None:
            runs_by_saved_query[str(saved_query_id)].append(run)

    return {
        saved_query_id: LastTwoRuns(latest=runs[0], previous=runs[1])
        for saved_query_id, runs in runs_by_saved_query.items()
        if len(runs) == 2
    }


def _run_end_times(team_id: int, runs: Collection[ScheduledRun]) -> dict[str, datetime]:
    ends = (
        DataModelingJob.objects.filter(
            team_id=team_id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            parent_workflow_id__in={run.workflow_id for run in runs},
            created_at__gte=min(run.at for run in runs),
        )
        .values("parent_workflow_id")
        .annotate(ended_at=Max("last_run_at"))
        .values_list("parent_workflow_id", "ended_at")
    )
    return {workflow_id: ended_at for workflow_id, ended_at in ends if workflow_id is not None}


def _still_going_at_next_refresh(run: ScheduledRun, run_ends: dict[str, datetime]) -> bool:
    ended_at = run_ends.get(run.workflow_id)
    return ended_at is not None and ended_at > run.at + run.interval
