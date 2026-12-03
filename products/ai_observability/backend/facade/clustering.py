from posthog.models import Team, User

from ..logic.clustering.latest_run import DEFAULT_TRACES_JOB, latest_cluster_run, newest_scheduled_run, scheduled_job
from ..logic.clustering.latest_run_queries import load_clustering_setup, load_job_runs, load_run_clusters
from ..logic.traces.cluster_queries import can_read_clusters
from .clustering_contracts import LatestClusterRun


class ClustersAccessDeniedError(Exception):
    pass


def get_latest_cluster_run(team: Team, user: User) -> LatestClusterRun:
    """The newest scheduled run of the project's default traces clustering job, with its largest clusters, or why
    there is none. Raises `ClustersAccessDeniedError` when the user may not read the project's clusters."""
    if not can_read_clusters(team, user):
        raise ClustersAccessDeniedError()
    setup = load_clustering_setup(team, DEFAULT_TRACES_JOB)
    job = scheduled_job(setup)
    run = None if job is None else newest_scheduled_run(load_job_runs(team, user, job.id))
    clusters = () if run is None else load_run_clusters(team, user, event_uuid=run.uuid, ran_at=run.ran_at)
    return latest_cluster_run(setup, run, clusters)
