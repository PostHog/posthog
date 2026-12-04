from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid5

from django.utils import timezone

from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.models.team import Team

from ..logic.clustering.constants import MIN_CLUSTERING_ITEMS, ClusterTrendLevel
from ..logic.clustering.eligibility_queries import eligible_clustering_team_ids
from ..logic.clustering.scope import scope_key
from ..logic.clustering.trend_config import enabled_jobs, history_scope, snapshot_run_id
from ..logic.clustering.trend_write_queries import (
    AWAITING_SAMPLE,
    AnchorRegistry,
    checkpoint_labels,
    checkpoint_membership,
    load_day,
    load_registry,
    mark_delivered,
    require_preceding_day,
    reserve_trend_start,
)
from ..models import ClusteringJob, ClusterTrend, ClusterTrendDay
from .clustering_execution import require_current_job

if TYPE_CHECKING:
    from ..logic.clustering.cluster_trends import DailyGroup
    from ..logic.clustering.trend_run import TrendItem

GRACE = timedelta(hours=6)
BACKFILL_DAYS = 14


@frozen
class TrendTarget:
    team_id: int
    job_id: str
    day: date
    event_filters: list[dict[str, Any]]
    analysis_level: ClusterTrendLevel


@frozen
class TrendDayResult:
    id: UUID
    created_at: datetime
    start: datetime
    end: datetime
    sampled: int
    groups: int


def plan_trend_days(as_of: str) -> list[TrendTarget]:
    last_closed = (datetime.fromisoformat(as_of).astimezone(UTC) - GRACE).date() - timedelta(days=1)
    plan = []
    targets = enabled_jobs()
    if not targets:
        return []
    eligible = eligible_clustering_team_ids(list({team for team, _ in targets}))
    for team_id, job_id in sorted(targets):
        if team_id not in eligible:
            continue
        reserved = reserve_trend_start(team_id, job_id, last_closed - timedelta(days=BACKFILL_DAYS - 1))
        if reserved is None:
            continue
        job, start = reserved.job, reserved.day
        for offset in range(min(BACKFILL_DAYS, (last_closed - start).days + 1)):
            plan.append(
                TrendTarget(
                    team_id=team_id,
                    job_id=str(job.id),
                    event_filters=job.event_filters,
                    analysis_level=cast(ClusterTrendLevel, job.analysis_level),
                    day=start + timedelta(days=offset),
                )
            )
    return plan


def _save_day(
    job: ClusteringJob, scope: str, day: date, sample: list[TrendItem], groups: list[DailyGroup]
) -> ClusterTrendDay:
    from products.ai_observability.backend.logic.clustering.cluster_trends import match_groups
    from products.ai_observability.backend.logic.clustering.trend_run import snapshot_clusters
    from products.ai_observability.backend.logic.clustering.trend_vector_queries import load_vectors, store_vectors

    stored_on = timezone.now().astimezone(UTC).date()
    prior = (
        load_registry(job, scope, stored_on - timedelta(days=60))
        if groups
        else AnchorRegistry(active=[], next_number=0)
    )
    registry = {trend.number: trend for trend in prior.active}
    anchors = load_vectors(job.team_id, prior.active)
    numbers = match_groups(anchors, groups, day.isoformat(), prior.next_number)
    assignments: dict[str, list[str]] = defaultdict(list)
    examples: dict[str, list[str]] = defaultdict(list)
    writes = {}
    founders = []
    refreshed = []
    first_seen = {}
    for number, group in zip(numbers, groups, strict=True):
        trend = registry.get(number)
        if trend is None:
            vector_hash = hashlib.sha256(group.center.tobytes()).hexdigest()
            trend = ClusterTrend(
                team_id=job.team_id,
                id=uuid5(job.id, f"{scope}/{day}/{number}/{vector_hash}"),
                job=job,
                scope=scope,
                number=number,
                title="",
                first_seen=day,
                vector_date=stored_on,
            )
            registry[number] = trend
            founders.append(trend)
            writes[str(trend.id)] = group.center
        elif trend.vector_date <= stored_on - timedelta(days=28):
            writes[str(trend.id)] = anchors[number]
            trend.vector_date = stored_on
            refreshed.append(trend)
        key = str(trend.id)
        first_seen[key] = trend.first_seen.isoformat()
        assignments[key].extend(group.members)
        examples[key].extend(group.examples)
    store_vectors(job.team_id, stored_on, writes)
    assigned = {gid for members in assignments.values() for gid in members}
    noise = [item.id for item in sample if item.id not in assigned]
    summaries = [
        {"id": key, "count": len(members), "examples": examples[key][:3], "first_seen": first_seen[key]}
        for key, members in assignments.items()
    ]
    members = {**assignments, "unassigned": noise}
    clusters = (
        snapshot_clusters(sample, members, summaries, job.analysis_level) if len(sample) >= MIN_CLUSTERING_ITEMS else []
    )
    return checkpoint_membership(
        job,
        scope,
        day,
        founders,
        refreshed,
        {
            "sampled": len(sample),
            "unassigned": len(noise),
            "groups": summaries,
            "pending_membership": {
                "members": members,
                "clusters": clusters,
                "batch_run_ids": {item.id: item.batch_run_id for item in sample if item.batch_run_id},
            },
        },
    )


def process_trend_day(
    target: TrendTarget,
    prepare: Callable[[Team, str, datetime, datetime, datetime], tuple[list[TrendItem], list[DailyGroup]]],
    label: Callable[[Team, list[dict[str, Any]], dict[str, str], datetime, datetime, str], dict[int, dict[str, str]]],
    deliver: Callable[[Team, UUID, datetime, dict[str, Any]], None],
) -> TrendDayResult:
    if (target.team_id, UUID(target.job_id)) not in enabled_jobs():
        raise ApplicationError("Cluster trend pilot disabled", non_retryable=True)
    day = target.day
    start = datetime.combine(day, time.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    summary_cutoff = end + GRACE
    if summary_cutoff > timezone.now():
        raise ApplicationError("Cluster day is still open", non_retryable=True)
    job_scope = scope_key(target.analysis_level, target.event_filters)
    require_current_job(target.team_id, target.job_id, job_scope)
    scope = history_scope(job_scope)
    state = load_day(target.team_id, target.job_id, target.analysis_level, scope, day)
    job, snapshot = state.job, state.snapshot
    if snapshot is None or snapshot.pending_membership == AWAITING_SAMPLE:
        require_preceding_day(job, scope, day)
        sample, groups = prepare(job.team, job_scope, start, end, summary_cutoff)
        require_current_job(target.team_id, target.job_id, job_scope)
        snapshot = _save_day(job, scope, day, sample, groups)
    run_id = snapshot_run_id(job.team_id, job.analysis_level, str(job.id), scope, day)
    pending = snapshot.pending_membership
    if pending is not None and "clusters" in pending and not pending.get("labels_ready"):
        require_current_job(target.team_id, target.job_id, job_scope)
        labels = label(job.team, pending["clusters"], pending.get("batch_run_ids", {}), start, summary_cutoff, run_id)
        snapshot = checkpoint_labels(snapshot, labels)
    if snapshot.pending_membership is not None:
        require_current_job(target.team_id, target.job_id, job_scope)
        pending = snapshot.pending_membership
        deliver(
            job.team,
            snapshot.id,
            start,
            {
                "$ai_clustering_job_id": target.job_id,
                "trend_scope": scope,
                "day": day.isoformat(),
                "sampled": snapshot.sampled,
                "unassigned": snapshot.unassigned,
                "groups": snapshot.groups,
                "members": pending.get("members", pending),
                **(
                    {
                        "$ai_clustering_run_id": run_id,
                        "$ai_clustering_level": job.analysis_level,
                        "$ai_clustering_job_name": job.name,
                        "$ai_window_start": start.isoformat(),
                        "$ai_window_end": end.isoformat(),
                        "$ai_summary_cutoff": summary_cutoff.isoformat(),
                        "$ai_total_items_analyzed": snapshot.sampled,
                        "$ai_clusters": pending["clusters"],
                    }
                    if "clusters" in pending
                    else {}
                ),
            },
        )
        mark_delivered(snapshot)
    return TrendDayResult(
        id=snapshot.pk,
        created_at=snapshot.created_at,
        start=start,
        end=end,
        sampled=snapshot.sampled,
        groups=len(snapshot.groups),
    )
