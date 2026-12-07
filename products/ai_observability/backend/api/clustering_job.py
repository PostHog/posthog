from typing import Any

from django.db import IntegrityError, transaction

from drf_spectacular.utils import OpenApiParameter, extend_schema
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
from ..facade.clustering import get_run_focus
from ..logic.clustering.constants import MAX_JOBS_PER_TEAM
from ..models.clustering_config import ClusteringConfig
from ..models.clustering_job import ClusteringJob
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
            "focus",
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


class PatternRunFocusSerializer(serializers.Serializer):
    focus = serializers.CharField(allow_null=True)


class ClusteringJobViewSet(TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
    """CRUD for clustering job configurations (max 10 per team)."""

    scope_object = "ai_observability_clusters"
    permission_classes = [IsAuthenticated, AccessControlPermission]
    serializer_class = ClusteringJobSerializer
    queryset = ClusteringJob.objects.supported()

    @property
    def requires_resource_level_access(self) -> bool:
        return self.action == "run_focus"

    def safely_get_queryset(self, queryset):
        return queryset.filter(team_id=self.team_id).order_by("created_at")

    @extend_schema(
        parameters=[OpenApiParameter("scope", str, required=True)],
        responses=PatternRunFocusSerializer,
    )
    @action(detail=False, methods=["get"], required_scopes=["ai_observability_clusters:read"], pagination_class=None)
    def run_focus(self, request: Request, **kwargs) -> Response:
        focus = get_run_focus(self.team, request.user, request.query_params.get("scope", ""))
        return Response({"focus": focus})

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
                        {"detail": f"Maximum of {MAX_JOBS_PER_TEAM} pattern configurations per team."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                return super().create(request, *args, **kwargs)
        except IntegrityError:
            return Response(
                {"detail": "A pattern configuration with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def perform_create(self, serializer: serializers.BaseSerializer) -> None:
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
                "has_focus": bool(instance.focus),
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
                {"detail": "A pattern configuration with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def perform_update(self, serializer: serializers.BaseSerializer) -> None:
        instance = serializer.save()
        report_user_action(
            self.request.user,
            "llma clustering job updated",
            {"job_id": instance.id, "name": instance.name, "has_focus": bool(instance.focus)},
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
