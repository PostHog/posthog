from django.db import models
from django.db.models.functions import Now
from django.utils import timezone

from posthog.models.scoping.manager import EnvironmentScopedManager
from posthog.models.utils import UUIDModel


class ClusteringAnalysisLevel(models.TextChoices):
    TRACE = "trace", "trace"
    GENERATION = "generation", "generation"


class ClusteringJobQuerySet(models.QuerySet):
    def supported(self) -> "ClusteringJobQuerySet":
        return self.filter(analysis_level__in=ClusteringAnalysisLevel.values)


class ClusteringJob(UUIDModel):
    """A named clustering configuration for a team.

    Each job defines one analysis level (trace or generation) and one set of
    event filters.  A team may have up to MAX_JOBS_PER_TEAM jobs (see api.clustering_job).
    """

    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="clustering_jobs",
    )
    name = models.CharField(max_length=100)
    analysis_level = models.CharField(
        max_length=20,
        choices=ClusteringAnalysisLevel.choices,
    )
    event_filters = models.JSONField(default=list, blank=True)
    focus = models.CharField(max_length=2000, blank=True, default="", db_default="")
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ClusteringJobQuerySet.as_manager()

    class Meta:
        db_table = "llm_analytics_clusteringjob"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "name"],
                name="unique_clustering_job_name_per_team",
            ),
        ]

    def __str__(self) -> str:
        return f"ClusteringJob(team={self.team_id}, name={self.name!r}, level={self.analysis_level})"


class PatternFocusSnapshot(UUIDModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    scope = models.CharField(max_length=38)
    focus = models.CharField(max_length=2000)
    last_emitted_at = models.DateTimeField(default=timezone.now, db_default=Now())
    objects = EnvironmentScopedManager()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["team", "scope"], name="unique_pattern_focus_scope_per_team")]


DEFAULT_LEVEL_SPECS = (
    ("Default - traces", ClusteringAnalysisLevel.TRACE),
    ("Default - generations", ClusteringAnalysisLevel.GENERATION),
)
