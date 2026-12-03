from collections.abc import Sequence
from datetime import datetime, timedelta

from posthog.dataclasses import frozen

from ...facade.clustering_contracts import ClusterRunSummary, LatestClusterRun, LatestClusterRunStatus, TopCluster
from ...models.clustering_job import DEFAULT_LEVEL_SPECS, ClusteringAnalysisLevel
from .constants import NOISE_CLUSTER_ID, TOP_CLUSTER_COUNT
from .latest_run_queries import ClusteringJobRow, ClusteringSetupRow, JobKey, JobRunRow, RunClusterRow
from .runs import is_manual_run

DEFAULT_TRACES_JOB = next(
    JobKey(name=name, analysis_level=level)
    for name, level in DEFAULT_LEVEL_SPECS
    if level == ClusteringAnalysisLevel.TRACE
)


@frozen
class ScheduledRun:
    uuid: str
    run_id: str
    ran_at: datetime
    window_start: datetime
    window_end: datetime
    items_analysed: int


def scheduled_job(setup: ClusteringSetupRow) -> ClusteringJobRow | None:
    """The default traces job when the scheduler will run it, else None. The scheduler only runs the enabled jobs of
    projects with clustering on."""
    if not setup.project_eligible or setup.job is None or not setup.job.enabled:
        return None
    return setup.job


def newest_scheduled_run(runs: Sequence[JobRunRow]) -> ScheduledRun | None:
    """The newest of the runs that the schedule started and that carry the window and item count a summary shows."""
    scheduled = [run for run in (_scheduled(row) for row in runs) if run is not None]
    return max(scheduled, key=lambda run: run.ran_at, default=None)


def _scheduled(row: JobRunRow) -> ScheduledRun | None:
    if row.run_id is None or is_manual_run(row.run_id, row.job_id):
        return None
    if row.window_start is None or row.window_end is None or row.items_analysed is None:
        return None
    return ScheduledRun(
        uuid=row.uuid,
        run_id=row.run_id,
        ran_at=row.ran_at,
        window_start=row.window_start,
        window_end=row.window_end,
        items_analysed=row.items_analysed,
    )


def latest_cluster_run(
    setup: ClusteringSetupRow, run: ScheduledRun | None, clusters: Sequence[RunClusterRow]
) -> LatestClusterRun:
    job = scheduled_job(setup)
    if job is None:
        return LatestClusterRun(status=LatestClusterRunStatus.NOT_SET_UP, run=None)
    if run is None:
        return LatestClusterRun(status=LatestClusterRunStatus.NO_RUN, run=None)
    return LatestClusterRun(
        status=LatestClusterRunStatus.OK,
        run=ClusterRunSummary(
            id=run.run_id,
            job_name=job.name,
            ran_at=run.ran_at,
            window_start=run.window_start,
            window_end=run.window_end,
            window_days=window_days(run.window_start, run.window_end),
            items_analysed=run.items_analysed,
            clusters=_top_clusters(clusters, run.items_analysed),
        ),
    )


def window_days(start: datetime, end: datetime) -> int:
    return max(1, round((end - start) / timedelta(days=1)))


def _top_clusters(clusters: Sequence[RunClusterRow], items_analysed: int) -> list[TopCluster]:
    largest = sorted(
        (cluster for cluster in clusters if cluster.cluster_id != NOISE_CLUSTER_ID),
        key=lambda cluster: (-cluster.size, cluster.cluster_id),
    )[:TOP_CLUSTER_COUNT]
    return [
        TopCluster(
            id=cluster.cluster_id,
            title=cluster.title,
            size=cluster.size,
            share=cluster.size / items_analysed if items_analysed > 0 else 0.0,
        )
        for cluster in largest
    ]
