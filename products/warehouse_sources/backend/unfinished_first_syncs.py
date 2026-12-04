"""Find schemas whose first sync keeps starting and never completes.

`stalled_schedules` skips a schema with no completed sync, because it may still be on its first
snapshot. That leaves one fault unreported until the customer writes in: a first sync that
restarts from the start on every attempt (a worker restart before any progress is saved, a
heartbeat timeout) and never finishes. Every run fails or is cut short, so each attempt looks like
an ordinary sync failure and nothing marks the table as stuck.

A run that imports nothing still completes, so "no completed job" separates a first sync that
never finishes from an empty table.
"""

from datetime import timedelta

from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

# A first snapshot of a large table can take a day or more across several runs. Past this, an
# unfinished first sync is a fault rather than a slow start.
DEFAULT_MIN_AGE = timedelta(days=3)

# Attempts without a completed one. A daily schema reaches this after three days, and a schema
# that has barely run says nothing about its first sync.
DEFAULT_MIN_ATTEMPTS = 3

# Statuses that are deliberate or already explained by billing. A failing schema stays in, because
# a first sync that fails on every attempt is the fault this finds.
_EXCLUDED_STATUSES = (
    ExternalDataSchema.Status.BILLING_LIMIT_REACHED,
    ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW,
    ExternalDataSchema.Status.PAUSED,
)


@frozen
class UnfinishedFirstSync:
    schema_id: str
    team_id: int
    name: str
    source_id: str
    source_type: str
    attempts: int
    age: timedelta


def unfinished_first_sync_queryset(
    *,
    min_age: timedelta = DEFAULT_MIN_AGE,
    min_attempts: int = DEFAULT_MIN_ATTEMPTS,
) -> QuerySet[ExternalDataSchema]:
    completed = ExternalDataJob.objects.filter(
        schema_id=OuterRef("pk"), team_id=OuterRef("team_id"), status=ExternalDataJob.Status.COMPLETED
    )
    return (
        ExternalDataSchema.objects.filter(
            should_sync=True,
            deleted=False,
            source__deleted=False,
            created_at__lt=timezone.now() - min_age,
        )
        .exclude(source__access_method=ExternalDataSource.AccessMethod.DIRECT)
        .exclude(status__in=_EXCLUDED_STATUSES)
        .exclude(team__organization__is_active=False)
        # A CDC table's first snapshot can run for days by design, and has its own halt marker.
        .exclude(sync_type=ExternalDataSchema.SyncType.CDC)
        .annotate(has_completed_job=Exists(completed))
        .filter(has_completed_job=False)
        .annotate(
            attempts=Count(
                "externaldatajob",
                filter=Q(externaldatajob__team_id=F("team_id")),
            )
        )
        .filter(attempts__gte=min_attempts)
    )


def find_unfinished_first_syncs(
    *,
    min_age: timedelta = DEFAULT_MIN_AGE,
    min_attempts: int = DEFAULT_MIN_ATTEMPTS,
    limit: int | None = None,
) -> list[UnfinishedFirstSync]:
    queryset = (
        unfinished_first_sync_queryset(min_age=min_age, min_attempts=min_attempts)
        .select_related("source")
        .order_by("created_at")
    )
    if limit is not None:
        queryset = queryset[:limit]

    now = timezone.now()
    return [
        UnfinishedFirstSync(
            schema_id=str(schema.id),
            team_id=schema.team_id,
            name=schema.name,
            source_id=str(schema.source_id),
            source_type=schema.source.source_type,
            attempts=schema.attempts,  # type: ignore[attr-defined]
            age=now - schema.created_at,
        )
        for schema in queryset
    ]
