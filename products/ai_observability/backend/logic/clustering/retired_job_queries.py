from ...models.clustering_job import ClusteringJob


def cleanup_retired_evaluation_jobs(*, batch_size: int, dry_run: bool) -> int:
    retired = ClusteringJob.objects.filter(analysis_level="evaluation")
    if dry_run:
        return retired.count()

    remaining = retired.order_by("pk")
    deleted = 0
    while ids := list(remaining.values_list("pk", flat=True)[:batch_size]):
        count, _ = retired.filter(pk__in=ids).delete()
        deleted += count
        remaining = retired.filter(pk__gt=ids[-1]).order_by("pk")
    return deleted
