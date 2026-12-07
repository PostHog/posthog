from posthog.clickhouse.workload import Workload
from posthog.models import Team, User

from ..logic.clustering.focus_snapshot_queries import load_recent_focus
from ..logic.clustering.latest_run import TOP_TOPICS_LEVEL, latest_cluster_run, preferred_scheduled_run, scheduled_jobs
from ..logic.clustering.latest_run_queries import (
    load_clustering_setup,
    load_job_runs,
    load_retained_focus_scopes,
    load_run_clusters,
)
from ..logic.traces.cluster_queries import can_read_clusters
from .clustering_contracts import LatestClusterRun


class ClustersAccessDeniedError(Exception):
    pass


def get_run_focus(team: Team, user: User, scope: str) -> str | None:
    focus = load_recent_focus(team, scope)
    if focus and scope in load_retained_focus_scopes(team, user, [scope], workload=Workload.ONLINE):
        return focus
    return None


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
