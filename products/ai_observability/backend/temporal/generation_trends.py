from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid5

from django.db import transaction
from django.utils import timezone

from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.models.team import Team

from ..logic.clustering.eligibility_queries import eligible_clustering_team_ids
from ..logic.clustering.scope import scope_key
from ..logic.clustering.trend_config import enabled_jobs, history_scope
from ..models import ClusteringJob, GenerationTrend, GenerationTrendDay
from .clustering_execution import require_current_job

if TYPE_CHECKING:
    from ..logic.clustering.generation_trends import DailyGroup

GRACE = timedelta(hours=6)
BACKFILL_DAYS = 14


@frozen
class TrendTarget:
    team_id: int
    job_id: str
    day: date
    event_filters: list[dict[str, Any]]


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
        job = ClusteringJob.objects.filter(
            team_id=team_id,
            pk=job_id,
            enabled=True,
            analysis_level="generation",
        ).first()
        if not job:
            continue
        scope = history_scope(scope_key("generation", job.event_filters))
        days = GenerationTrendDay.objects.filter(job=job, scope=scope)
        pending = days.filter(pending_membership__isnull=False).order_by("day").values_list("day", flat=True).first()
        last = days.order_by("-day").values_list("day", flat=True).first()
        start = pending or (last + timedelta(days=1) if last else last_closed - timedelta(days=BACKFILL_DAYS - 1))
        for offset in range(min(BACKFILL_DAYS, (last_closed - start).days + 1)):
            plan.append(
                TrendTarget(
                    team_id=team_id,
                    job_id=str(job.id),
                    event_filters=job.event_filters,
                    day=start + timedelta(days=offset),
                )
            )
    return plan


def _save_day(
    job: ClusteringJob, scope: str, day: date, ids: list[str], groups: list[DailyGroup]
) -> GenerationTrendDay:
    from products.ai_observability.backend.logic.clustering.generation_trends import match_groups
    from products.ai_observability.backend.logic.clustering.trend_vector_queries import load_vectors, store_vectors

    stored_on = timezone.now().astimezone(UTC).date()
    history = GenerationTrend.objects.filter(job=job, scope=scope)
    last_number = history.order_by("-number").values_list("number", flat=True).first()
    next_number = last_number + 1 if last_number is not None else 0
    active = list(history.filter(vector_date__gte=stored_on - timedelta(days=60))) if groups else []
    registry = {trend.number: trend for trend in active}
    anchors = load_vectors(job.team_id, active)
    numbers = match_groups(anchors, groups, day.isoformat(), next_number)
    assignments: dict[str, list[str]] = defaultdict(list)
    examples: dict[str, list[str]] = defaultdict(list)
    titles: dict[str, str] = {}
    writes = {}
    for number, group in zip(numbers, groups, strict=True):
        trend = registry.get(number)
        if trend is None:
            trend = GenerationTrend.objects.create(
                id=uuid5(job.id, f"{scope}/{day}/{group.members[0]}"),
                job=job,
                scope=scope,
                number=number,
                title=group.title or f"Trend {number + 1}",
                vector_date=stored_on,
            )
            registry[number] = trend
            writes[str(trend.id)] = group.center
        elif trend.vector_date <= stored_on - timedelta(days=28):
            writes[str(trend.id)] = anchors[number]
            trend.vector_date = stored_on
            trend.save(update_fields=["vector_date"])
        key = str(trend.id)
        titles[key] = trend.title
        assignments[key].extend(group.members)
        examples[key].extend(group.examples)
    store_vectors(job.team_id, stored_on, writes)
    assigned = {gid for members in assignments.values() for gid in members}
    noise = [gid for gid in ids if gid not in assigned]
    return GenerationTrendDay.objects.create(
        job=job,
        scope=scope,
        day=day,
        sampled=len(ids),
        unassigned=len(noise),
        groups=[
            {"id": key, "title": titles[key], "count": len(members), "examples": examples[key][:3]}
            for key, members in assignments.items()
        ],
        pending_membership={**assignments, "unassigned": noise},
    )


def process_trend_day(
    target: TrendTarget,
    prepare: Callable[[Team, str, datetime, datetime, datetime], tuple[list[str], list[DailyGroup]]],
    deliver: Callable[[Team, UUID, datetime, dict[str, Any]], None],
) -> TrendDayResult:
    if (target.team_id, UUID(target.job_id)) not in enabled_jobs():
        raise ApplicationError("Generation trend pilot disabled", non_retryable=True)
    day = target.day
    start = datetime.combine(day, time.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    if end + GRACE > timezone.now():
        raise ApplicationError("Generation day is still open", non_retryable=True)
    job_scope = scope_key("generation", target.event_filters)
    require_current_job(target.team_id, target.job_id, job_scope)
    scope = history_scope(job_scope)
    jobs = ClusteringJob.objects.filter(team_id=target.team_id, pk=target.job_id, analysis_level="generation")
    job = jobs.select_related("team").get()
    days = GenerationTrendDay.objects.filter(job=job, scope=scope)
    snapshot = days.filter(day=day).first()
    if snapshot is None:
        ids, groups = prepare(job.team, job_scope, start, end, end + GRACE)
        with transaction.atomic():
            jobs.select_for_update().get()
            require_current_job(target.team_id, target.job_id, job_scope)
            snapshot = days.filter(day=day).first()
            if snapshot is None:
                previous = days.order_by("-day").first()
                if previous and (previous.day + timedelta(days=1) != day or previous.pending_membership is not None):
                    raise ApplicationError("Previous generation trend day must be finalized first", non_retryable=True)
                snapshot = _save_day(job, scope, day, ids, groups)
    if snapshot.pending_membership is not None:
        require_current_job(target.team_id, target.job_id, job_scope)
        deliver(
            job.team,
            snapshot.id,
            snapshot.created_at,
            {
                "$ai_clustering_job_id": target.job_id,
                "trend_scope": scope,
                "day": day.isoformat(),
                "sampled": snapshot.sampled,
                "unassigned": snapshot.unassigned,
                "groups": snapshot.groups,
                "members": snapshot.pending_membership,
            },
        )
        days.filter(pk=snapshot.pk).update(pending_membership=None)
    return TrendDayResult(
        id=snapshot.pk,
        created_at=snapshot.created_at,
        start=start,
        end=end,
        sampled=snapshot.sampled,
        groups=len(snapshot.groups),
    )
