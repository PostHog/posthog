from collections.abc import Collection

from django.db import transaction
from django.db.models import Max, Q

from ..models.data_modeling_job import DataModelingJob
from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery


def materialized_build_read_scopes(
    team_id: int, saved_query_id: str, view_names: Collection[str] = ()
) -> frozenset[str]:
    names = {name.removeprefix("models.") for name in view_names} | set(view_names)
    saved_query_ids = {
        str(view_id)
        for view_id in DataWarehouseSavedQuery.objects.filter(
            Q(name__in=names) | Q(deleted_name__in=names), team_id=team_id
        ).values_list("id", flat=True)
    } | {saved_query_id}
    jobs = DataModelingJob.objects.filter(
        team_id=team_id, saved_query_id__in=saved_query_ids, engine=DataModelingJob.Engine.CLICKHOUSE
    )
    # Only a completed full refresh replaces every retained row. Failed writes can survive into a retry.
    last_full_refresh = {
        str(view_id): latest
        for view_id, latest in jobs.filter(status=DataModelingJob.Status.COMPLETED)
        .exclude(run_mode=DataModelingJob.RunMode.INCREMENTAL)
        .values("saved_query_id")
        .annotate(latest=Max("created_at"))
        .values_list("saved_query_id", "latest")
    }
    since_full_refresh = Q()
    for view_id in saved_query_ids:
        latest = last_full_refresh.get(view_id)
        since_full_refresh |= Q(saved_query_id=view_id, **({"created_at__gte": latest} if latest else {}))
    recorded = jobs.filter(since_full_refresh, read_scopes__isnull=False).values_list("read_scopes", flat=True)
    return frozenset(scope for scopes in recorded.distinct() if scopes is not None for scope in scopes)


def record_build_read_scopes(job: DataModelingJob, scopes: Collection[str], *, retain_history: bool = False) -> None:
    assert job.team_id is not None
    reads = set(scopes)
    if not retain_history and job.read_scopes is not None and reads.issubset(job.read_scopes):
        return
    if retain_history and job.saved_query_id is not None:
        reads |= materialized_build_read_scopes(job.team_id, str(job.saved_query_id))
    # Retries share the job, and a cancelled attempt's last write can still be in flight.
    with transaction.atomic():
        recorded = DataModelingJob.objects.select_for_update().get(pk=job.pk, team_id=job.team_id)
        reads.update(recorded.read_scopes or ())
        job.read_scopes = sorted(reads)
        if recorded.read_scopes != job.read_scopes:
            recorded.read_scopes = job.read_scopes
            recorded.save(update_fields=["read_scopes"])
