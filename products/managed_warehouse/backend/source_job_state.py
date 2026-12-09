from __future__ import annotations

from datetime import datetime, tzinfo
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Max, Q
from django.db.models.functions import Coalesce, TruncDate

from products.managed_warehouse.backend.facade.contracts import (
    ManagedWarehouseSourceJobDayCount,
    ManagedWarehouseSourceJobRecord,
    ManagedWarehouseSourceJobStatus,
    ManagedWarehouseSourceJobUpdate,
    ManagedWarehouseSourceJobWorkflow,
)
from products.managed_warehouse.backend.models import ManagedWarehouseSourceJob


def _to_record(
    job: ManagedWarehouseSourceJob, *, last_completed_at: datetime | None = None
) -> ManagedWarehouseSourceJobRecord:
    return ManagedWarehouseSourceJobRecord(
        id=job.id,
        team_id=job.team_id,
        environment_id=job.environment_id,
        schema_id=job.schema_id,
        source_job_id=job.source_job_id,
        attempt_id=job.attempt_id,
        workflow_type=ManagedWarehouseSourceJobWorkflow(job.workflow_type),
        status=ManagedWarehouseSourceJobStatus(job.status),
        started_at=job.started_at,
        finished_at=job.finished_at,
        latest_error=job.latest_error,
        workflow_id=job.workflow_id,
        workflow_run_id=job.workflow_run_id,
        last_completed_at=last_completed_at,
    )


@transaction.atomic
def record_source_job_state(update: ManagedWarehouseSourceJobUpdate) -> None:
    for schema_id in update.schema_ids:
        ManagedWarehouseSourceJob.objects.for_team(update.team_id).update_or_create(
            environment_id=update.team_id,
            schema_id=schema_id,
            workflow_type=update.workflow_type.value,
            attempt_id=update.attempt_id,
            defaults={
                "team_id": update.team_id,
                "source_job_id": update.source_job_id,
                "status": update.status.value,
                "workflow_id": update.workflow_id,
                "workflow_run_id": update.workflow_run_id,
                "started_at": update.started_at,
                "finished_at": update.finished_at,
                "latest_error": update.latest_error[:2000] if update.latest_error else None,
            },
        )


def list_latest_source_jobs(*, team_id: int, schema_ids: list[UUID]) -> list[ManagedWarehouseSourceJobRecord]:
    if not schema_ids:
        return []

    jobs = (
        ManagedWarehouseSourceJob.objects.for_team(team_id)
        .filter(environment_id=team_id, schema_id__in=schema_ids)
        .exclude(workflow_type=ManagedWarehouseSourceJob.WorkflowType.REGISTER_GIGAHOG)
    )
    latest_jobs = jobs.order_by("schema_id", "-started_at", "-created_at").distinct("schema_id")
    last_completed_by_schema = dict(
        jobs.filter(status=ManagedWarehouseSourceJob.Status.COMPLETED)
        .values("schema_id")
        .annotate(last_completed_at=Max("finished_at"))
        .values_list("schema_id", "last_completed_at")
    )
    return [_to_record(job, last_completed_at=last_completed_by_schema.get(job.schema_id)) for job in latest_jobs]


def count_finished_source_jobs_by_day(
    *, team_id: int, schema_ids: list[UUID], start: datetime, end: datetime, tz: tzinfo
) -> list[ManagedWarehouseSourceJobDayCount]:
    """Count completed and failed attempts finished in [start, end), grouped by calendar day in `tz`."""
    if not schema_ids:
        return []

    rows = (
        ManagedWarehouseSourceJob.objects.for_team(team_id)
        .filter(
            environment_id=team_id,
            schema_id__in=schema_ids,
            status__in=[ManagedWarehouseSourceJob.Status.COMPLETED, ManagedWarehouseSourceJob.Status.FAILED],
            finished_at__gte=start,
            finished_at__lt=end,
        )
        .exclude(workflow_type=ManagedWarehouseSourceJob.WorkflowType.REGISTER_GIGAHOG)
        .annotate(day=TruncDate("finished_at", tzinfo=tz))
        .values("day")
        .annotate(
            completed=Count("id", filter=Q(status=ManagedWarehouseSourceJob.Status.COMPLETED)),
            failed=Count("id", filter=Q(status=ManagedWarehouseSourceJob.Status.FAILED)),
        )
        .order_by("day")
    )
    return [
        ManagedWarehouseSourceJobDayCount(day=row["day"], completed=row["completed"], failed=row["failed"])
        for row in rows
    ]


def source_schema_trino_ready_at(*, team_id: int, schema_id: UUID, after: datetime) -> datetime | None:
    """When the earliest completed managed-warehouse source sync starting at/after `after` landed in Trino."""
    row = (
        ManagedWarehouseSourceJob.objects.for_team(team_id)
        .filter(
            environment_id=team_id,
            schema_id=schema_id,
            status=ManagedWarehouseSourceJob.Status.COMPLETED,
            started_at__gte=after,
        )
        .exclude(workflow_type=ManagedWarehouseSourceJob.WorkflowType.REGISTER_GIGAHOG)
        .annotate(completed_at=Coalesce("finished_at", "started_at"))
        .order_by("completed_at", "started_at")
        .values_list("completed_at", flat=True)
        .first()
    )
    return row
