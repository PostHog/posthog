from django.db import models

from posthog.models.utils import UUIDModel

from .clustering_job import ClusteringJob


class GenerationTrend(UUIDModel):
    job = models.ForeignKey(ClusteringJob, on_delete=models.CASCADE)
    scope = models.CharField(max_length=100)
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=300)
    vector_date = models.DateField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job", "scope", "number"], name="aio_generation_trend_number")]


class GenerationTrendDay(UUIDModel):
    job = models.ForeignKey(ClusteringJob, on_delete=models.CASCADE)
    scope = models.CharField(max_length=100)
    day = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    sampled = models.PositiveIntegerField()
    unassigned = models.PositiveIntegerField()
    groups = models.JSONField(default=list)
    pending_membership = models.JSONField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job", "scope", "day"], name="aio_generation_trend_day")]
