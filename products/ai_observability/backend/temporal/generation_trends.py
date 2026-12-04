from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid5

from django.db import transaction
from django.utils import timezone

from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.models.team import Team

from ..logic.clustering.constants import MIN_CLUSTERING_ITEMS
from ..logic.clustering.eligibility_queries import eligible_clustering_team_ids
from ..logic.clustering.scope import scope_key
from ..logic.clustering.trend_config import enabled_jobs, history_scope, snapshot_run_id
from ..models import ClusteringJob, GenerationTrend, GenerationTrendDay
from .clustering_execution import require_current_job

if TYPE_CHECKING:
    from ..logic.clustering.generation_trends import DailyGroup
    from ..logic.clustering.trend_run import TrendItem

GRACE = timedelta(hours=6)
BACKFILL_DAYS = 14
AWAITING_SAMPLE = {"awaiting_sample": True}


@frozen
class TrendTarget:
    team_id: int
    job_id: str
    day: date
    event_filters: list[dict[str, Any]]
    analysis_level: Literal["trace", "generation"] = "generation"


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
        with transaction.atomic():
            job = (
                ClusteringJob.objects.supported()
                .select_for_update()
                .filter(team_id=team_id, pk=job_id, enabled=True)
                .first()
            )
            if not job:
                continue
            scope = history_scope(scope_key(job.analysis_level, job.event_filters))
            days = GenerationTrendDay.objects.for_team(team_id).filter(job=job, scope=scope)
            last = days.order_by("-day").values_list("day", flat=True).first()
            if last is None:
                start = last_closed - timedelta(days=BACKFILL_DAYS - 1)
                days.create(
                    team_id=team_id,
                    job=job,
                    scope=scope,
                    day=start,
                    sampled=0,
                    unassigned=0,
                    pending_membership=AWAITING_SAMPLE,
                )
            else:
                pending = (
                    days.filter(pending_membership__isnull=False).order_by("day").values_list("day", flat=True).first()
                )
                start = pending or last + timedelta(days=1)
        for offset in range(min(BACKFILL_DAYS, (last_closed - start).days + 1)):
            plan.append(
                TrendTarget(
                    team_id=team_id,
                    job_id=str(job.id),
                    event_filters=job.event_filters,
                    analysis_level=job.analysis_level,
                    day=start + timedelta(days=offset),
                )
            )
    return plan


def _save_day(
    job: ClusteringJob, scope: str, day: date, sample: list[TrendItem], groups: list[DailyGroup]
) -> GenerationTrendDay:
    from products.ai_observability.backend.logic.clustering.generation_trends import match_groups
    from products.ai_observability.backend.logic.clustering.trend_run import snapshot_clusters
    from products.ai_observability.backend.logic.clustering.trend_vector_queries import load_vectors, store_vectors

    stored_on = timezone.now().astimezone(UTC).date()
    history = GenerationTrend.objects.for_team(job.team_id).filter(job=job, scope=scope)
    last_number = history.order_by("-number").values_list("number", flat=True).first()
    next_number = last_number + 1 if last_number is not None else 0
    active = list(history.filter(vector_date__gte=stored_on - timedelta(days=60))) if groups else []
    registry = {trend.number: trend for trend in active}
    anchors = load_vectors(job.team_id, active)
    numbers = match_groups(anchors, groups, day.isoformat(), next_number)
    assignments: dict[str, list[str]] = defaultdict(list)
    examples: dict[str, list[str]] = defaultdict(list)
    writes = {}
    for number, group in zip(numbers, groups, strict=True):
        trend = registry.get(number)
        if trend is None:
            trend = history.create(
                team_id=job.team_id,
                id=uuid5(job.id, f"{scope}/{day}/{group.members[0]}"),
                job=job,
                scope=scope,
                number=number,
                title="",
                vector_date=stored_on,
            )
            registry[number] = trend
            writes[str(trend.id)] = group.center
        elif trend.vector_date <= stored_on - timedelta(days=28):
            writes[str(trend.id)] = anchors[number]
            trend.vector_date = stored_on
            trend.save(update_fields=["vector_date"])
        key = str(trend.id)
        assignments[key].extend(group.members)
        examples[key].extend(group.examples)
    store_vectors(job.team_id, stored_on, writes)
    assigned = {gid for members in assignments.values() for gid in members}
    noise = [item.id for item in sample if item.id not in assigned]
    summaries = [
        {"id": key, "count": len(members), "examples": examples[key][:3]} for key, members in assignments.items()
    ]
    members = {**assignments, "unassigned": noise}
    clusters = (
        snapshot_clusters(sample, members, summaries, job.analysis_level) if len(sample) >= MIN_CLUSTERING_ITEMS else []
    )
    snapshot, _ = GenerationTrendDay.objects.for_team(job.team_id).update_or_create(
        team_id=job.team_id,
        job=job,
        scope=scope,
        day=day,
        defaults={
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
    return snapshot


def _checkpoint_labels(snapshot: GenerationTrendDay, labels: dict[int, dict[str, str]]) -> GenerationTrendDay:
    with transaction.atomic():
        snapshot = GenerationTrendDay.objects.for_team(snapshot.team_id).select_for_update().get(pk=snapshot.pk)
        pending = snapshot.pending_membership
        if pending is None or pending.get("labels_ready"):
            return snapshot
        by_trend = {}
        for cluster in pending["clusters"]:
            label = labels[cluster["cluster_id"]]
            cluster.update(label)
            if cluster["trend_id"]:
                by_trend[cluster["trend_id"]] = label
        for group in snapshot.groups:
            group.update(by_trend[group["id"]])
        trends = GenerationTrend.objects.for_team(snapshot.team_id)
        founders = list(trends.filter(job_id=snapshot.job_id, scope=snapshot.scope, id__in=by_trend, title=""))
        for founder in founders:
            founder.title = by_trend[str(founder.id)]["title"][:300]
        trends.bulk_update(founders, ["title"])
        pending.pop("batch_run_ids", None)
        pending["labels_ready"] = True
        snapshot.save(update_fields=["groups", "pending_membership"])
        return snapshot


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
    jobs = ClusteringJob.objects.filter(team_id=target.team_id, pk=target.job_id, analysis_level=target.analysis_level)
    job = jobs.select_related("team").get()
    days = GenerationTrendDay.objects.for_team(target.team_id).filter(job=job, scope=scope)
    snapshot = days.filter(day=day).first()
    if snapshot is None or snapshot.pending_membership == AWAITING_SAMPLE:
        sample, groups = prepare(job.team, job_scope, start, end, summary_cutoff)
        with transaction.atomic():
            jobs.select_for_update().get()
            require_current_job(target.team_id, target.job_id, job_scope)
            snapshot = days.filter(day=day).first()
            if snapshot is None or snapshot.pending_membership == AWAITING_SAMPLE:
                previous = days.exclude(day=day).order_by("-day").first()
                if previous and (previous.day + timedelta(days=1) != day or previous.pending_membership is not None):
                    raise ApplicationError("Previous cluster day must be finalized first", non_retryable=True)
                snapshot = _save_day(job, scope, day, sample, groups)
    run_id = snapshot_run_id(job.team_id, job.analysis_level, str(job.id), scope, day)
    pending = snapshot.pending_membership
    if pending is not None and "clusters" in pending and not pending.get("labels_ready"):
        require_current_job(target.team_id, target.job_id, job_scope)
        labels = label(job.team, pending["clusters"], pending.get("batch_run_ids", {}), start, summary_cutoff, run_id)
        snapshot = _checkpoint_labels(snapshot, labels)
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
        days.filter(pk=snapshot.pk).update(pending_membership=None)
    return TrendDayResult(
        id=snapshot.pk,
        created_at=snapshot.created_at,
        start=start,
        end=end,
        sampled=snapshot.sampled,
        groups=len(snapshot.groups),
    )
