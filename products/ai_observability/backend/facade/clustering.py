from posthog.models import Team, User

from ..logic.clustering.eligibility_queries import load_clustering_enabled_team_ids
from ..logic.clustering.latest_run import TOP_TOPICS_LEVEL, latest_cluster_run, preferred_scheduled_run, scheduled_jobs
from ..logic.clustering.latest_run_queries import load_clustering_setup, load_job_runs, load_run_clusters
from ..logic.clustering.trend_config import enabled_jobs
from ..logic.clustering.trend_history import compare_trend_window
from ..logic.clustering.trend_history_queries import load_trend_jobs, load_trend_windows
from ..logic.traces.cluster_queries import can_read_clusters
from ..models import ClusteringJob
from .clustering_contracts import ClusterTrendHistory, LatestClusterRun


class ClustersAccessDeniedError(Exception):
    pass


def _trend_jobs(team_id: int) -> list[ClusteringJob]:
    jobs = {job for team, job in enabled_jobs() if team == team_id}
    if not jobs or team_id not in load_clustering_enabled_team_ids([team_id]):
        return []
    return load_trend_jobs(team_id, jobs)


def cluster_trends_enabled(team_id: int) -> bool:
    return bool(_trend_jobs(team_id))


def get_cluster_trend_history(team: Team, user: User) -> ClusterTrendHistory:
    if not can_read_clusters(team, user):
        raise ClustersAccessDeniedError()
    windows = load_trend_windows(_trend_jobs(team.id), limit=30)
    return ClusterTrendHistory(days=[day for window in windows for day in compare_trend_window(window)])


def get_latest_cluster_run(team: Team, user: User) -> LatestClusterRun:
    """The newest scheduled run of the project's preferred enabled traces clustering job, with its largest
    clusters, or why there is none. Raises `ClustersAccessDeniedError` when the user may not read the project's clusters."""
    if not can_read_clusters(team, user):
        raise ClustersAccessDeniedError()
    setup = load_clustering_setup(team, TOP_TOPICS_LEVEL)
    jobs = scheduled_jobs(setup)
    run = preferred_scheduled_run(load_job_runs(team, user, [job.id for job in jobs]), jobs) if jobs else None
    clusters = () if run is None else load_run_clusters(team, user, event_uuid=run.uuid, ran_at=run.ran_at)
    return latest_cluster_run(setup, run, clusters)
