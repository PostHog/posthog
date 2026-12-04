from datetime import date, timedelta
from typing import Any
from uuid import UUID

from django.db import transaction

from posthog.dataclasses import frozen

from ...models import ClusteringJob, ClusterTrend, ClusterTrendDay
from .scope import scope_key
from .trend_config import history_scope

AWAITING_SAMPLE = {"awaiting_sample": True}


class TrendDayConflict(Exception):
    pass


@frozen
class TrendJobStart:
    job: ClusteringJob
    day: date


@transaction.atomic
def reserve_trend_start(team_id: int, job_id: UUID, first_day: date) -> TrendJobStart | None:
    job = ClusteringJob.objects.supported().select_for_update().filter(team_id=team_id, pk=job_id, enabled=True).first()
    if job is None:
        return None
    scope = history_scope(scope_key(job.analysis_level, job.event_filters))
    days = ClusterTrendDay.objects.for_team(team_id).filter(job=job, scope=scope)
    pending = days.filter(pending_membership__isnull=False).order_by("day").values_list("day", flat=True).first()
    if pending is not None:
        return TrendJobStart(job=job, day=pending)
    last = days.order_by("-day").values_list("day", flat=True).first()
    if last is not None:
        return TrendJobStart(job=job, day=last + timedelta(days=1))
    days.create(
        team_id=team_id,
        job=job,
        scope=scope,
        day=first_day,
        sampled=0,
        unassigned=0,
        pending_membership=AWAITING_SAMPLE,
    )
    return TrendJobStart(job=job, day=first_day)


@frozen
class AnchorRegistry:
    active: list[ClusterTrend]
    next_number: int


def load_registry(job: ClusteringJob, scope: str, active_since: date) -> AnchorRegistry:
    history = ClusterTrend.objects.for_team(job.team_id).filter(job=job, scope=scope)
    last_number = history.order_by("-number").values_list("number", flat=True).first()
    return AnchorRegistry(
        active=list(history.filter(vector_date__gte=active_since)),
        next_number=last_number + 1 if last_number is not None else 0,
    )


@frozen
class TrendDayState:
    job: ClusteringJob
    snapshot: ClusterTrendDay | None


def load_day(team_id: int, job_id: str, level: str, scope: str, day: date) -> TrendDayState:
    job = ClusteringJob.objects.select_related("team").get(team_id=team_id, pk=job_id, analysis_level=level)
    snapshot = ClusterTrendDay.objects.for_team(team_id).filter(job=job, scope=scope, day=day).first()
    return TrendDayState(job=job, snapshot=snapshot)


def mark_delivered(snapshot: ClusterTrendDay) -> None:
    ClusterTrendDay.objects.for_team(snapshot.team_id).filter(pk=snapshot.pk).update(pending_membership=None)


def require_preceding_day(job: ClusteringJob, scope: str, day: date) -> None:
    previous = (
        ClusterTrendDay.objects.for_team(job.team_id)
        .filter(job=job, scope=scope)
        .exclude(day=day)
        .order_by("-day")
        .only("day", "pending_membership")
        .first()
    )
    if previous and (previous.day + timedelta(days=1) != day or previous.pending_membership is not None):
        raise TrendDayConflict("Previous cluster day must be finalized first")


@transaction.atomic
def checkpoint_membership(
    job: ClusteringJob,
    scope: str,
    day: date,
    founders: list[ClusterTrend],
    refreshed: list[ClusterTrend],
    fields: dict[str, Any],
) -> ClusterTrendDay:
    current = ClusteringJob.objects.select_for_update().get(team_id=job.team_id, pk=job.id)
    if not current.enabled or scope != history_scope(scope_key(current.analysis_level, current.event_filters)):
        raise TrendDayConflict("Clustering job changed during sampling")
    days = ClusterTrendDay.objects.for_team(job.team_id).filter(job=job, scope=scope)
    existing = days.filter(day=day).first()
    if existing is not None and existing.pending_membership != AWAITING_SAMPLE:
        return existing
    require_preceding_day(job, scope, day)
    trends = ClusterTrend.objects.for_team(job.team_id)
    trends.bulk_create(founders)
    trends.bulk_update(refreshed, ["vector_date"])
    snapshot, _ = days.update_or_create(team_id=job.team_id, job=job, scope=scope, day=day, defaults=fields)
    return snapshot


def checkpoint_labels(snapshot: ClusterTrendDay, labels: dict[int, dict[str, str]]) -> ClusterTrendDay:
    with transaction.atomic():
        snapshot = ClusterTrendDay.objects.for_team(snapshot.team_id).select_for_update().get(pk=snapshot.pk)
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
        trends = ClusterTrend.objects.for_team(snapshot.team_id)
        founders = list(trends.filter(job_id=snapshot.job_id, scope=snapshot.scope, id__in=by_trend, title=""))
        for founder in founders:
            founder.title = by_trend[str(founder.id)]["title"][:300]
        trends.bulk_update(founders, ["title"])
        pending.pop("batch_run_ids", None)
        pending["labels_ready"] = True
        snapshot.save(update_fields=["groups", "pending_membership"])
        return snapshot
