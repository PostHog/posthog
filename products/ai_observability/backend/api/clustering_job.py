from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Func, JSONField, Min, Value

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.monitoring import monitor
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.event_usage import report_user_action
from posthog.permissions import AccessControlPermission

from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.cohorts.backend.models.cohort import Cohort

from ..facade.api import validate_clustering_filters
from ..logic.clustering.constants import MAX_JOBS_PER_TEAM, MIN_CLUSTERING_ITEMS
from ..logic.clustering.eligibility_queries import load_clustering_enabled_team_ids
from ..logic.clustering.scope import scope_key
from ..logic.clustering.trend_config import enabled_jobs, history_scope, snapshot_run_id
from ..models.clustering_config import ClusteringConfig
from ..models.clustering_job import ClusteringAnalysisLevel, ClusteringJob
from ..models.generation_trends import GenerationTrendDay
from .metrics import llma_track_latency

_COHORT_FILTER_TYPES = ("cohort", "static-cohort", "precalculated-cohort")


class EventFiltersField(serializers.ListField):
    """Validate the filter shape on write, and pass the stored value through on read.

    The column is an unvalidated JSONField, and the team-level config writer only
    checks that the value is a list, so a row can already hold any shape. Running
    the strict read path over such a row raises and turns a job list into a 500,
    so reads keep the pass-through behavior the plain model field had.
    """

    def to_representation(self, data: Any) -> Any:
        return data


class ClusteringJobSerializer(serializers.ModelSerializer):
    event_filters = EventFiltersField(
        # A property filter can carry a null value or label, for example before the
        # user picks a value or when switching operators. A JSONField child rejects
        # null, so keep the child an untyped DictField to avoid 400ing valid filters.
        child=serializers.DictField(),
        required=False,
        help_text="PostHog property filters that scope this clustering job. Empty array means no filters.",
    )

    class Meta:
        model = ClusteringJob
        fields = [
            "id",
            "name",
            "analysis_level",
            "event_filters",
            "enabled",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
        ]

    def validate_event_filters(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Reject filters that reference a cohort that doesn't exist (or is deleted).

        Saved jobs run on a schedule with no human in the loop, so a dangling
        cohort id would silently break sampling. Catching it at save time gives
        the user immediate feedback. Cohorts deleted *after* save are still
        handled defensively in the sampling activity itself.
        """
        team = self.context["get_team"]()
        validate_clustering_filters(team.id, self.context["request"].user, value)
        referenced_ids: list[int] = []
        for f in value:
            if f.get("type") not in _COHORT_FILTER_TYPES:
                continue
            cohort_value = f.get("value")
            if not isinstance(cohort_value, (int, str)):
                continue
            try:
                referenced_ids.append(int(cohort_value))
            except (TypeError, ValueError):
                # Non-numeric cohort references (e.g. name lookups) are passed
                # through untouched — the resolver validates them at query time.
                continue

        if referenced_ids:
            existing = set(
                Cohort.objects.filter(
                    team__project_id=team.project_id,
                    id__in=referenced_ids,
                    deleted=False,
                ).values_list("id", flat=True)
            )
            missing = sorted({cid for cid in referenced_ids if cid not in existing})
            if missing:
                raise serializers.ValidationError(f"Cohort(s) not found or deleted: {missing}")

        return value


class GenerationTrendGroupSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True)
    first_seen = serializers.DateField(read_only=True)
    count = serializers.IntegerField()
    examples = serializers.ListField(child=serializers.CharField())


class GenerationTrendDaySerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    job_name = serializers.CharField()
    run_id = serializers.CharField(read_only=True)
    analysis_level = serializers.ChoiceField(choices=ClusteringAnalysisLevel.choices, read_only=True)
    day = serializers.DateField()
    sampled = serializers.IntegerField()
    clustered = serializers.BooleanField()
    baseline_only = serializers.BooleanField(read_only=True)
    unassigned = serializers.IntegerField()
    groups = GenerationTrendGroupSerializer(many=True)


class ClusteringJobViewSet(TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
    """CRUD for clustering job configurations (max 10 per team)."""

    scope_object = "ai_observability_clusters"
    scope_object_read_actions = ["list", "retrieve", "trend_history"]
    permission_classes = [IsAuthenticated, AccessControlPermission]
    serializer_class = ClusteringJobSerializer
    queryset = ClusteringJob.objects.supported()

    def safely_get_queryset(self, queryset):
        return queryset.filter(team_id=self.team_id).order_by("created_at")

    @extend_schema(responses=GenerationTrendDaySerializer(many=True))
    @action(detail=False, methods=["get"], pagination_class=None)
    def trend_history(self, request: Request, **kwargs) -> Response:
        job_ids = [job for team, job in enabled_jobs() if team == self.team_id]
        if not job_ids or self.team_id not in load_clustering_enabled_team_ids([self.team_id]):
            return Response([])
        history = []
        for job in self.get_queryset().filter(pk__in=job_ids, enabled=True):
            scope = history_scope(scope_key(job.analysis_level, job.event_filters))
            snapshots = GenerationTrendDay.objects.for_team(self.team_id).filter(
                job=job,
                scope=scope,
                pending_membership__isnull=True,
            )
            rows = snapshots.order_by("-day").values("job_id", "day", "sampled", "unassigned", "groups")
            days = list(rows[:30])
            baseline = None
            if len(days) == 30:
                baseline = rows.filter(day__lt=days[-1]["day"], sampled__gte=MIN_CLUSTERING_ITEMS).first()
                if baseline:
                    days.append(baseline)
            first_seen = {group["id"]: day["day"] for day in days for group in day["groups"]}
            if baseline and first_seen:
                older = (
                    snapshots.filter(day__lt=days[-1]["day"])
                    .annotate(
                        group_id=Func("groups", Value("$[*].id"), function="jsonb_path_query", output_field=JSONField())
                    )
                    .order_by()
                    .values("group_id")
                    .annotate(first_day=Min("day"))
                    .values_list("group_id", "first_day")
                )
                first_seen.update(older)
            for day in days:
                for group in day["groups"]:
                    group["first_seen"] = first_seen[group["id"]]
                history.append(
                    {
                        **day,
                        "baseline_only": day is baseline,
                        "job_name": job.name,
                        "analysis_level": job.analysis_level,
                        "run_id": snapshot_run_id(job.team_id, job.analysis_level, str(job.id), scope, day["day"]),
                        "clustered": day["sampled"] >= MIN_CLUSTERING_ITEMS,
                    }
                )
        return Response(GenerationTrendDaySerializer(history, many=True).data)

    @llma_track_latency("llma_clustering_job_list")
    @monitor(feature=None, endpoint="llma_clustering_job_list", method="GET")
    def list(self, request: Request, *args, **kwargs) -> Response:
        return super().list(request, *args, **kwargs)

    @llma_track_latency("llma_clustering_job_create")
    @monitor(feature=None, endpoint="llma_clustering_job_create", method="POST")
    def create(self, request: Request, *args, **kwargs) -> Response:
        try:
            with transaction.atomic():
                ClusteringConfig.objects.get_or_create(team_id=self.team_id)
                ClusteringConfig.objects.select_for_update().get(team_id=self.team_id)
                existing_count = self.get_queryset().count()
                if existing_count >= MAX_JOBS_PER_TEAM:
                    return Response(
                        {"detail": f"Maximum of {MAX_JOBS_PER_TEAM} clustering jobs per team."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                return super().create(request, *args, **kwargs)
        except IntegrityError:
            return Response(
                {"detail": "A clustering job with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def perform_create(self, serializer):
        instance = serializer.save(team_id=self.team_id)

        # Disable the migration-created default job for the same level.
        # Creating a custom job signals the default catch-all is too noisy.
        defaults = ClusteringJob.objects.filter(
            team_id=self.team_id,
            analysis_level=instance.analysis_level,
            name__startswith="Default - ",
            enabled=True,
        ).exclude(id=instance.id)
        disabled_count = defaults.update(enabled=False)

        report_user_action(
            self.request.user,
            "llma clustering job created",
            {
                "job_id": instance.id,
                "name": instance.name,
                "analysis_level": instance.analysis_level,
                "defaults_disabled": disabled_count,
            },
            team=self.team,
            request=self.request,
        )

    @llma_track_latency("llma_clustering_job_update")
    @monitor(feature=None, endpoint="llma_clustering_job_update", method="PATCH")
    def partial_update(self, request: Request, *args, **kwargs) -> Response:
        try:
            return super().partial_update(request, *args, **kwargs)
        except IntegrityError:
            return Response(
                {"detail": "A clustering job with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def perform_update(self, serializer):
        instance = serializer.save()
        report_user_action(
            self.request.user,
            "llma clustering job updated",
            {"job_id": instance.id, "name": instance.name},
            team=self.team,
            request=self.request,
        )

    @llma_track_latency("llma_clustering_job_destroy")
    @monitor(feature=None, endpoint="llma_clustering_job_destroy", method="DELETE")
    def destroy(self, request: Request, *args, **kwargs) -> Response:
        instance = self.get_object()
        report_user_action(
            self.request.user,
            "llma clustering job deleted",
            {"job_id": instance.id, "name": instance.name},
            team=self.team,
            request=request,
        )
        return super().destroy(request, *args, **kwargs)
