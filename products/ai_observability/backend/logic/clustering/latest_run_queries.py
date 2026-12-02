from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Product, tag_queries, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.models import Team, User

from ...models.clustering_job import ClusteringJob
from .constants import LATEST_RUN_LOOKBACK_DAYS, TRACE_CLUSTERS_EVENT
from .eligibility_queries import load_clustering_enabled_team_ids

# A job runs once a day, so the lookback holds about 90 scheduled runs and the rest leaves room for manual ones.
JOB_RUNS_LIMIT = 200
# Parses each cluster's three fields straight out of the run's clusters, so the traces and centroids each cluster
# carries, most of the property's size, never leave ClickHouse.
_CLUSTER_FIELDS = "Array(Tuple(cluster_id Int64, title String, size Int64))"

_JOB_RUNS_QUERY = """
SELECT
    uuid,
    timestamp,
    properties.$ai_clustering_run_id,
    properties.$ai_clustering_job_id,
    toDateTime(properties.$ai_window_start),
    toDateTime(properties.$ai_window_end),
    toInt(properties.$ai_total_items_analyzed)
FROM events
WHERE event = {event} AND timestamp >= {since} AND properties.$ai_clustering_job_id = {job_id}
ORDER BY timestamp DESC
LIMIT 1 BY uuid
LIMIT {limit}
"""

_RUN_CLUSTERS_QUERY = f"""
SELECT JSONExtract(properties.$ai_clusters, '{_CLUSTER_FIELDS}')
FROM events
WHERE event = {{event}} AND timestamp = {{ran_at}} AND uuid = {{event_uuid}}
LIMIT 1
"""


@frozen
class JobKey:
    name: str
    analysis_level: str


@frozen
class ClusteringJobRow:
    id: str
    name: str
    enabled: bool


@frozen
class ClusteringSetupRow:
    # Whether clustering is on for the project and its organization approved AI data processing.
    project_eligible: bool
    job: ClusteringJobRow | None


@frozen
class JobRunRow:
    uuid: str
    ran_at: datetime
    run_id: str | None
    job_id: str | None
    window_start: datetime | None
    window_end: datetime | None
    items_analysed: int | None


@frozen
class RunClusterRow:
    cluster_id: int
    title: str
    size: int


def load_clustering_setup(team: Team, job: JobKey) -> ClusteringSetupRow:
    """Whether clustering is on for the project, and the job with this name and level. Leaves out the scheduler's
    feature flag, so a user request never waits on the flag service."""
    job_row = (
        ClusteringJob.objects.filter(team_id=team.pk, name=job.name, analysis_level=job.analysis_level)
        .values("id", "name", "enabled")
        .first()
    )
    return ClusteringSetupRow(
        project_eligible=team.pk in load_clustering_enabled_team_ids([team.pk]),
        job=None
        if job_row is None
        else ClusteringJobRow(id=str(job_row["id"]), name=job_row["name"], enabled=job_row["enabled"]),
    )


def load_job_runs(team: Team, user: User | None, job_id: str) -> tuple[JobRunRow, ...]:
    """The job's runs over the last LATEST_RUN_LOOKBACK_DAYS days, newest first, manual ones included."""
    results = _execute(
        "ai_cluster_job_runs",
        _JOB_RUNS_QUERY,
        team,
        user,
        {
            "event": ast.Constant(value=TRACE_CLUSTERS_EVENT),
            "since": ast.Constant(value=timezone.now() - timedelta(days=LATEST_RUN_LOOKBACK_DAYS)),
            "job_id": ast.Constant(value=job_id),
            "limit": ast.Constant(value=JOB_RUNS_LIMIT),
        },
    )
    return tuple(_job_run_row(values) for values in results)


def load_run_clusters(team: Team, user: User | None, *, event_uuid: str, ran_at: datetime) -> tuple[RunClusterRow, ...]:
    """The id, title and size of each cluster of the run recorded by this event, outliers included."""
    results = _execute(
        "ai_cluster_run_clusters",
        _RUN_CLUSTERS_QUERY,
        team,
        user,
        {
            "event": ast.Constant(value=TRACE_CLUSTERS_EVENT),
            "ran_at": ast.Constant(value=ran_at),
            "event_uuid": ast.Constant(value=event_uuid),
        },
    )
    if not results or results[0][0] is None:
        return ()
    return tuple(
        RunClusterRow(cluster_id=cluster_id, title=title, size=size) for cluster_id, title, size in results[0][0]
    )


def _execute(
    name: str, query: str, team: Team, user: User | None, placeholders: dict[str, ast.Expr]
) -> Sequence[Sequence[Any]]:
    with tags_context(product=Product.LLM_ANALYTICS):
        tag_queries(name=name)
        response = execute_hogql_query(
            query=parse_select(query, placeholders=placeholders),
            team=team,
            user=user,
            query_type=name,
            workload=Workload.ONLINE,
            context=HogQLContext(
                team_id=team.pk, team=team, user=user, database=Database.create_for_posthog_tables(team)
            ),
        )
    return response.results or []


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _job_run_row(values: Sequence[Any]) -> JobRunRow:
    uuid, timestamp, run_id, job_id, window_start, window_end, items_analysed = values
    return JobRunRow(
        uuid=str(uuid),
        ran_at=timestamp,
        run_id=_text(run_id),
        job_id=_text(job_id),
        window_start=window_start,
        window_end=window_end,
        items_analysed=items_analysed,
    )
