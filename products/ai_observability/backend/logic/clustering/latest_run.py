from collections.abc import Sequence
from datetime import datetime, timedelta

from posthog.dataclasses import frozen

from ...facade.clustering_contracts import ClusterRunSummary, LatestClusterRun, LatestClusterRunStatus, TopCluster
from ...models.clustering_job import DEFAULT_LEVEL_SPECS, ClusteringAnalysisLevel
from .constants import NOISE_CLUSTER_ID, TOP_CLUSTER_COUNT
from .latest_run_queries import ClusteringJobRow, ClusteringSetupRow, JobRunRow, RunClusterRow
from .runs import is_manual_run

TOP_TOPICS_LEVEL = ClusteringAnalysisLevel.TRACE
_DEFAULT_TRACES_JOB_NAME = next(name for name, level in DEFAULT_LEVEL_SPECS if level == TOP_TOPICS_LEVEL)


@frozen
class ScheduledRun:
    uuid: str
    run_id: str
    job_id: str
    job_name: str
    ran_at: datetime
    window_start: datetime
    window_end: datetime
    items_analysed: int


def scheduled_jobs(setup: ClusteringSetupRow) -> tuple[ClusteringJobRow, ...]:
    """The jobs the scheduler will run: the enabled ones, in projects with clustering on."""
    if not setup.project_eligible:
        return ()
    return tuple(job for job in setup.jobs if job.enabled)


def preferred_scheduled_run(runs: Sequence[JobRunRow], jobs: Sequence[ClusteringJobRow]) -> ScheduledRun | None:
    """The newest scheduled run of the first job, in preference order, that has one. Only runs that carry the window
    and item count a summary shows count."""
    names = {job.id: job.name for job in jobs}
    scheduled = [run for run in (_scheduled(row, names) for row in runs) if run is not None]
    for job in _by_preference(jobs):
        job_runs = [run for run in scheduled if run.job_id == job.id]
        if job_runs:
            return max(job_runs, key=lambda run: run.ran_at)
    return None


def _by_preference(jobs: Sequence[ClusteringJobRow]) -> list[ClusteringJobRow]:
    # The scheduler starts all of a project's jobs in the same daily batch. Picking the newest run across jobs would
    # then depend on which run finished last, so a fixed job order keeps the section on one job from day to day.
    return sorted(jobs, key=lambda job: (job.name != _DEFAULT_TRACES_JOB_NAME, job.created_at, job.id))


def _scheduled(row: JobRunRow, job_names: dict[str, str]) -> ScheduledRun | None:
    if row.run_id is None or row.job_id is None or row.job_id not in job_names:
        return None
    if is_manual_run(row.run_id, row.job_id):
        return None
    if row.window_start is None or row.window_end is None or row.items_analysed is None:
        return None
    return ScheduledRun(
        uuid=row.uuid,
        run_id=row.run_id,
        job_id=row.job_id,
        job_name=job_names[row.job_id],
        ran_at=row.ran_at,
        window_start=row.window_start,
        window_end=row.window_end,
        items_analysed=row.items_analysed,
    )


def latest_cluster_run(
    setup: ClusteringSetupRow, run: ScheduledRun | None, clusters: Sequence[RunClusterRow]
) -> LatestClusterRun:
    if not scheduled_jobs(setup):
        return LatestClusterRun(status=LatestClusterRunStatus.NOT_SET_UP, run=None)
    if run is None:
        return LatestClusterRun(status=LatestClusterRunStatus.NO_RUN, run=None)
    return LatestClusterRun(
        status=LatestClusterRunStatus.OK,
        run=ClusterRunSummary(
            id=run.run_id,
            job_name=run.job_name,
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
