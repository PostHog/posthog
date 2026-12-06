from datetime import date

from ...facade import clustering_contracts as contracts
from ...models import ClusterTrendDay
from .constants import MIN_CLUSTERING_ITEMS
from .trend_config import snapshot_run_id
from .trend_history_queries import TrendWindow


def _compare_groups(today: ClusterTrendDay, previous: ClusterTrendDay | None) -> list[contracts.ClusterTrendGroup]:
    before = {g["id"]: g for g in previous.groups} if previous else {}
    current = {g["id"]: g for g in today.groups}
    result = []
    for group_id, group in (before | current).items():
        count = current[group_id]["count"] if group_id in current else 0
        share = 100 * count / today.sampled
        previous_share = 100 * before.get(group_id, {}).get("count", 0) / previous.sampled if previous else None
        first_seen = date.fromisoformat(group["first_seen"])
        status: contracts.ClusterTrendStatus | None = None
        if group_id not in current:
            status = "Disappeared"
        elif group_id in before:
            status = "Continuing"
        elif first_seen == today.day or (previous and first_seen > previous.day):
            status = "New"
        elif previous:
            status = "Returning"
        result.append(
            contracts.ClusterTrendGroup(
                id=group_id,
                title=group["title"],
                description=group.get("description", ""),
                first_seen=first_seen,
                count=count,
                examples=group.get("examples", []) if count else [],
                share=share,
                previous_share=previous_share,
                change=share - previous_share if previous_share is not None else None,
                status=status,
            )
        )
    return sorted(result, key=lambda g: (-g.count, -(g.previous_share or 0), g.id))


def compare_trend_window(window: TrendWindow) -> list[contracts.ClusterTrendDay]:
    previous = window.baseline
    result = []
    for row in reversed(window.days):
        clustered = row.sampled >= MIN_CLUSTERING_ITEMS
        result.append(
            contracts.ClusterTrendDay(
                job_id=window.job.id,
                job_name=window.job.name,
                analysis_level=window.job.analysis_level,
                run_id=snapshot_run_id(row.team_id, window.job.analysis_level, str(window.job.id), row.scope, row.day),
                day=row.day,
                sampled=row.sampled,
                unassigned=row.unassigned,
                clustered=clustered,
                previous_day=previous.day if previous and clustered else None,
                groups=_compare_groups(row, previous) if clustered else [],
            )
        )
        if clustered:
            previous = row
    return list(reversed(result))
