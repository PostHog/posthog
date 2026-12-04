from uuid import UUID

from posthog.dataclasses import frozen

from ...models import ClusteringJob, ClusterTrendDay
from .constants import MIN_CLUSTERING_ITEMS
from .scope import scope_key
from .trend_config import history_scope


@frozen
class TrendWindow:
    job: ClusteringJob
    days: list[ClusterTrendDay]
    baseline: ClusterTrendDay | None


def load_trend_jobs(team_id: int, job_ids: set[UUID]) -> list[ClusteringJob]:
    jobs = ClusteringJob.objects.supported().filter(team_id=team_id, id__in=job_ids, enabled=True)
    return list(jobs.order_by("id"))


def load_trend_windows(jobs: list[ClusteringJob], limit: int) -> list[TrendWindow]:
    windows = []
    for job in jobs:
        scope = history_scope(scope_key(job.analysis_level, job.event_filters))
        rows = ClusterTrendDay.objects.for_team(job.team_id).filter(
            job=job, scope=scope, pending_membership__isnull=True
        )
        days = list(rows.defer("pending_membership").order_by("-day")[:limit])
        if days:
            baseline = (
                rows.filter(day__lt=days[-1].day, sampled__gte=MIN_CLUSTERING_ITEMS).order_by("-day").first()
                if len(days) == limit
                else None
            )
            windows.append(TrendWindow(job=job, days=days, baseline=baseline))
    return windows
