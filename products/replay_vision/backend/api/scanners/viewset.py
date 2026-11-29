"""The scanner viewset: CRUD plus the actions that are not split into mixins."""

from typing import Any, cast

from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, QuerySet

import structlog
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import ProductIntentContext, RecordingsQuery

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.tagged_item import set_tags_on_object
from posthog.event_usage import report_user_action
from posthog.models.tagged_item import TaggedItem
from posthog.models.user import User
from posthog.permissions import (
    filter_visible_project_objects,
    get_authenticator_scopes,
    is_scout_sandbox_request,
    request_subject,
)
from posthog.rate_limit import (
    AIBurstRateThrottle,
    AISustainedRateThrottle,
    ReplayVisionEstimateBurstRateThrottle,
    ReplayVisionEstimateSustainedRateThrottle,
)

from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.replay_vision.backend.api.cloud_only import ReplayVisionCloudOnly
from products.replay_vision.backend.api.errors import ReplayVisionErrorSerializer
from products.replay_vision.backend.api.filters import ordering_enum
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.core.constants import VISION_SIGNALS_SOURCE_PRODUCT, VISION_SIGNALS_SOURCE_TYPE
from products.replay_vision.backend.impact import compute_scanner_impact, create_affected_cohort
from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType, apply_experiment_targeting
from products.replay_vision.backend.queries import (
    PREVIEW_ESTIMATE_BUDGET,
    estimate_scanner_session_volume,
    project_monthly_observations,
)
from products.replay_vision.backend.quota import (
    free_credits_ceiling,
    free_credits_used_up,
    org_credit_cap,
    quota_state,
    spend_projection,
)
from products.replay_vision.backend.scanner_access import (
    accessible_observations,
    can_read_targeted_experiment,
    is_experiment_accessible,
)
from products.replay_vision.backend.scanner_dashboard import DashboardNotViewable, create_scanner_dashboard
from products.replay_vision.backend.scanner_draft import (
    DraftError,
    UnknownExperimentVariantError,
    UnwatchableExperimentError,
    draft_scanner_from_goal,
    scopes_allow_read,
)
from products.replay_vision.backend.scope.load import experiment_id_of
from products.replay_vision.backend.scout_writes import (
    check_scout_scanner_credit_limit,
    refuse_scout_scanner_delete,
    refuse_scout_scanner_scan,
)
from products.signals.backend.facade.api import get_outcomes_for_signal_source_slice

from . import (
    action_schemas,
    highlight_feed,
    lifecycle,
    list_filters,
    scan_actions,
    scanner_fields,
    scanner_serializer,
    viewset_base,
)

logger = structlog.get_logger(__name__)


def _scanner_copy_name(team_id: int, source_name: str) -> str:
    """First free "<name> (copy)" / "<name> (copy N)" variant, truncated to the name column limit.
    One query for the team's names, since suffix-dependent truncation defeats a startswith filter;
    scanner counts per team are small. The unique constraint stays the backstop for a concurrent
    create racing this check."""
    taken = set(ReplayScanner.objects.filter(team_id=team_id).values_list("name", flat=True))
    for n in range(1, len(taken) + 2):
        suffix = " (copy)" if n == 1 else f" (copy {n})"
        candidate = f"{source_name[: 255 - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
    # Unreachable given the range spans more than the collisions, but stay well-defined; the DB
    # uniqueness constraint is the final backstop.
    return source_name


@extend_schema_view(
    list=extend_schema(
        parameters=[
            # OrderingFilter renders as an array by default, which the MCP client serializes as a JSON-bracketed
            # string the filter rejects. Declare it as a single-value string enum so it serializes as ?order_by=field.
            OpenApiParameter(
                "order_by",
                str,
                OpenApiParameter.QUERY,
                required=False,
                enum=ordering_enum(list_filters.SCANNER_ORDER_FIELDS),
                description=(
                    f"Sort scanners by {', '.join(list_filters.SCANNER_ORDER_FIELDS)}. Prefix with `-` for descending."
                ),
            )
        ]
    )
)
class ReplayScannerViewSet(
    highlight_feed.HighlightFeedMixin,
    scan_actions.ScanActionsMixin,
    TeamAndOrgViewSetMixin,
    AccessControlViewSetMixin,
    viewsets.ModelViewSet,
):
    """CRUD for Replay Vision scanners."""

    scope_object = "replay_scanner"
    permission_classes = [ReplayVisionCloudOnly]
    # Custom actions must be listed explicitly or personal-API-key callers 403 silently.
    scope_object_read_actions = [
        "list",
        "retrieve",
        "creators",
        "stats",
        "self_driving_stats",
        "highlight_feed",
    ]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "duplicate",
        "observe",
        "bulk_observe",
        "inline_scan",
    ]
    serializer_class = scanner_serializer.ReplayScannerSerializer
    queryset = ReplayScanner.objects.all()
    filter_backends = [DjangoFilterBackend]
    filterset_class = list_filters.ReplayScannerFilter
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    # Same authorization as /observe/: configuring a scanner indirectly exposes recording contents.
    _CONFIG_ACTIONS = {"create", "update", "partial_update", "duplicate"}

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        if self.action in self._CONFIG_ACTIONS:
            return ["replay_scanner:write", "session_recording:read"]
        # Falls through to AccessControlViewSetMixin's scope requirements for its
        # access_controls/resource_access_controls/users_with_access actions.
        return super().dangerously_get_required_scopes(request, view)

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if self.action in {"observe", "bulk_observe", "inline_scan"}:
            refuse_scout_scanner_scan(is_scout_sandbox_request(request))
        if self.action in self._CONFIG_ACTIONS and not viewset_base.can_access_resource(
            self, ResourceType.SESSION_RECORDING, Action.VIEW
        ):
            raise PermissionDenied("Configuring a Replay Vision scanner requires session_recording read access.")

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        # The credit limit rule runs in the serializer, because only a serializer error keys its
        # message to the `credit_limit` field.
        context["scout_sandbox_caller"] = is_scout_sandbox_request(self.request)
        return context

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # The per-scout grant excludes deletion, and one scope object covers the whole scanner
        # surface, so this is where that exclusion lives.
        refuse_scout_scanner_delete(is_scout_sandbox_request(request))
        return super().destroy(request, *args, **kwargs)

    def safely_get_queryset(self, queryset: QuerySet[ReplayScanner]) -> QuerySet[ReplayScanner]:
        # `queryset` comes off the fail-closed default manager, so every action here — list, retrieve,
        # update, destroy — is configured-only. An inline scan's id is not a scanner id as far as this
        # viewset is concerned; its results are read through the observations endpoint instead.
        return (
            queryset.filter(team_id=self.team_id)
            .select_related("created_by", "team__organization")
            # prefetched_tags feeds the tags in to_representation; without it list serialization is N+1.
            .prefetch_related(
                Prefetch(
                    "tagged_items",
                    queryset=TaggedItem.objects.select_related("tag"),
                    to_attr="prefetched_tags",
                )
            )
            .order_by("name", "id")
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        response = super().retrieve(request, *args, **kwargs)
        # Funnel entry point (created → viewed → rated).
        report_user_action(
            cast(User, request.user),
            "replay_vision_scanner_viewed",
            {"scanner_id": str(response.data["id"])},
            team=self.team,
            request=request,
        )
        return response

    def perform_create(self, serializer: Any) -> None:
        super().perform_create(serializer)
        # Saving a scanner means writing a prompt and picking a type, which is the least ambiguous
        # "wants to use this" signal the product has.
        lifecycle._register_replay_vision_intent(
            self.request,
            self.team,
            ProductIntentContext.REPLAY_VISION_SCANNER_CREATED,
            {
                "scanner_id": str(serializer.instance.id),
                "scanner_type": serializer.instance.scanner_type,
            },
        )

    def perform_destroy(self, instance: ReplayScanner) -> None:
        # Snapshot lifecycle props before the row is deleted.
        properties = lifecycle.scanner_lifecycle_properties(instance)
        super().perform_destroy(instance)
        report_user_action(
            cast(User, self.request.user),
            "replay_vision_scanner_deleted",
            properties,
            team=self.team,
            request=self.request,
        )

    @extend_schema(request=None, responses={201: scanner_serializer.ReplayScannerSerializer})
    @action(detail=True, methods=["post"])
    def duplicate(self, request: Request, **kwargs: Any) -> Response:
        """Copy a scanner into a new disabled scanner named "<name> (copy)".

        Copies the stored model row rather than the serializer's read representation, so a query
        that no longer validates survives the copy; duplicating through the create endpoint would
        silently drop it. Experiment targeting is the exception and follows the read path instead.
        Unlike create, no digest is provisioned: the copy starts disabled and unreviewed."""
        # An object-level editor grant on one scanner is enough to get past the permission
        # class, but this action creates a new scanner, so it must clear the same
        # resource-level bar the create action enforces.
        if not viewset_base.can_access_resource(self, ResourceType.REPLAY_SCANNER, Action.EDIT):
            raise PermissionDenied("Duplicating a scanner requires editor access to Replay Vision scanners.")
        source = self.get_object()
        scout_caller = is_scout_sandbox_request(request)
        check_scout_scanner_credit_limit(
            scout_caller,
            instance=None,
            attrs={"credit_limit": source.credit_limit},
            max_credit_limit=quota_state(self.team.organization_id).credit_limit if scout_caller else None,
        )
        if not self.team.organization.is_ai_data_processing_approved:
            raise serializers.ValidationError(
                "Your organization needs to allow AI analysis before you can create a Replay Vision scanner."
            )
        user = cast(User, request.user)
        # A scanner is viewable at a coarser grain than its targeted experiment, so the read path
        # nulls an experiment the caller cannot view. Drop it from the copy for the same reason:
        # create rejects targeting such an experiment, and duplicate must not be the way around it.
        experiment_targeting = source.experiment_targeting
        if experiment_targeting:
            experiment_id = experiment_targeting.get("experiment_id")
            if experiment_id is None or not is_experiment_accessible(
                self.user_access_control, self.team_id, experiment_id
            ):
                experiment_targeting = None
        # Stripped rather than refused, the way targeting is: the copy then watches what its
        # filters match instead of an experiment the caller cannot view.
        scope = source.scope if isinstance(source.scope, dict) else None
        if scope is not None:
            scope_id = scope.get("experiment_id")
            if not isinstance(scope_id, int) or not is_experiment_accessible(
                self.user_access_control, self.team_id, scope_id
            ):
                scope = None
        if source.scanner_type == ScannerType.EXPERIMENT:
            scope_experiment_id = experiment_id_of(source)
            if scope_experiment_id is None or not is_experiment_accessible(
                self.user_access_control, self.team_id, scope_experiment_id
            ):
                # The experiment type can't exist without its experiment, so there is no
                # targeting-stripped copy to fall back to the way the legacy types have.
                raise serializers.ValidationError("Duplicating this scanner requires access to its experiment.")
        # One transaction so a failed tag write can't leave an untagged copy behind. Side effects stay outside.
        with transaction.atomic():
            try:
                scanner = ReplayScanner.objects.create(
                    team=self.team,
                    created_by=user,
                    name=_scanner_copy_name(self.team_id, source.name),
                    description=source.description,
                    scanner_type=source.scanner_type,
                    scanner_config=source.scanner_config,
                    # Same prompt, so the source's question still describes it.
                    prompt_question=source.prompt_question,
                    prompt_question_source=source.prompt_question_source,
                    prompt_valence=source.prompt_valence,
                    query=source.query,
                    sampling_rate=source.sampling_rate,
                    credit_limit=source.credit_limit,
                    free_only=source.free_only,
                    provider=source.provider,
                    model=source.model,
                    emits_signals=source.emits_signals,
                    experiment_targeting=experiment_targeting,
                    scope=scope,
                    enabled=False,
                )
            except IntegrityError as e:
                scanner_serializer.ReplayScannerSerializer._reraise_unique_name_violation(e)
            tags = list(source.tagged_items.values_list("tag__name", flat=True))
            if tags:
                set_tags_on_object(tags, scanner)
        lifecycle._refresh_estimate_fail_soft(scanner)
        # Distinct from replay_vision_scanner_created so duplicates don't inflate wizard-completion counts.
        report_user_action(
            user,
            "replay_vision_scanner_duplicated",
            {**lifecycle.scanner_lifecycle_properties(scanner), "source_scanner_id": str(source.id)},
            team=self.team,
            request=request,
        )
        return Response(self.get_serializer(scanner).data, status=status.HTTP_201_CREATED)

    @extend_schema(responses={200: action_schemas.ScannerCreatorsResponseSerializer})
    @action(detail=False, methods=["get"], pagination_class=None)
    def creators(self, request: Request, **kwargs: Any) -> Response:
        """Distinct creators across the team's scanners — feeds the `Created by` filter dropdown."""
        # Mirror the per-resource RBAC the `list` action applies — the dropdown must not leak creator
        # identities for scanners the caller can't see.
        accessible = filter_visible_project_objects(
            ReplayScanner.objects.filter(team_id=self.team_id, created_by_id__isnull=False),
            team_id=self.team_id,
            include_all_if_admin=False,
        )
        users = User.objects.filter(
            id__in=accessible.values_list("created_by_id", flat=True),
        ).order_by("first_name", "last_name", "email", "id")
        return Response(action_schemas.ScannerCreatorsResponseSerializer({"creators": users}).data)

    @extend_schema(responses={200: action_schemas.ScannerStatsResponseSerializer})
    @action(detail=False, methods=["get"], pagination_class=None)
    def stats(self, request: Request, **kwargs: Any) -> Response:
        """Team-wide scanner counts — independent of list filters, so the overview stays stable."""
        accessible = filter_visible_project_objects(
            ReplayScanner.objects.filter(team_id=self.team_id), team_id=self.team_id, include_all_if_admin=False
        )
        # `.order_by()` so the default ordering doesn't leak into GROUP BY.
        rows = accessible.order_by().values("scanner_type", "enabled").annotate(c=Count("*"))
        by_type: dict[str, dict[str, int]] = {value: {"enabled": 0, "total": 0} for value, _ in ScannerType.choices}
        total = 0
        enabled = 0
        for row in rows:
            bucket = by_type.setdefault(row["scanner_type"], {"enabled": 0, "total": 0})
            bucket["total"] += row["c"]
            total += row["c"]
            if row["enabled"]:
                bucket["enabled"] += row["c"]
                enabled += row["c"]
        return Response(
            action_schemas.ScannerStatsResponseSerializer({"total": total, "enabled": enabled, "by_type": by_type}).data
        )

    def _impact_observations(self, scanner: ReplayScanner) -> QuerySet[ReplayObservation]:
        # Same experiment gates as the observations endpoint: not-found for the scanner's current
        # experiment, row-level for the experiments in each observation's snapshot.
        if not can_read_targeted_experiment(self.user_access_control, self.team_id, scanner):
            raise NotFound()
        return accessible_observations(self.user_access_control, self.team_id, ReplayObservation.objects.all())

    @extend_schema(
        parameters=[action_schemas.ScannerImpactQuerySerializer],
        responses={200: action_schemas.ScannerImpactSerializer},
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="impact",
        required_scopes=["replay_scanner:read", "session_recording:read"],
    )
    def impact(self, request: Request, **kwargs: Any) -> Response:
        """Affected sessions and users for this scanner over the trailing window."""
        # Impact counts are derived from recording observations; without this gate a member denied
        # session_recording access could read verdict/tag/score aggregates the observations endpoint blocks.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Reading scanner impact requires session_recording read access.")
        scanner = self.get_object()
        observations = self._impact_observations(scanner)
        params = action_schemas.ScannerImpactQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        try:
            impact = compute_scanner_impact(
                scanner,
                params.validated_data["window_days"],
                verdict=params.validated_data["verdict"],
                tag=params.validated_data["tag"],
                min_score=params.validated_data["min_score"],
                max_score=params.validated_data["max_score"],
                observations=observations,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return Response(action_schemas.ScannerImpactSerializer(instance=impact).data)

    @extend_schema(responses={200: action_schemas.ScannerSelfDrivingStatsSerializer})
    @action(
        detail=True,
        methods=["get"],
        url_path="self_driving_stats",
        required_scopes=["replay_scanner:read", "inbox:read"],
    )
    def self_driving_stats(self, request: Request, **kwargs: Any) -> Response:
        """What self-driving did with this scanner's signals: reports contributed to and PRs opened."""
        # `required_scopes` only gates API keys, so a session member denied inbox access would otherwise
        # read the report titles, statuses and PR links that the inbox itself never shows them.
        if not viewset_base.can_access_resource(self, ResourceType.TASK, Action.VIEW):
            raise PermissionDenied("Reading self-driving stats requires inbox read access.")
        scanner = self.get_object()
        outcomes = get_outcomes_for_signal_source_slice(
            team=self.team,
            source_product=VISION_SIGNALS_SOURCE_PRODUCT,
            source_type=VISION_SIGNALS_SOURCE_TYPE,
            extra_equals={"scanner_id": str(scanner.id)},
        )
        return Response(
            action_schemas.ScannerSelfDrivingStatsSerializer(
                instance={
                    "signals_emitted": outcomes.signal_count,
                    "reports_contributed": outcomes.report_count,
                    "prs_opened": outcomes.pr_count,
                    "prs_merged": outcomes.merged_pr_count,
                    "reports": outcomes.reports[: action_schemas.MAX_SELF_DRIVING_LINKS],
                    "pull_requests": outcomes.pull_requests[: action_schemas.MAX_SELF_DRIVING_LINKS],
                }
            ).data
        )

    @extend_schema(
        request=action_schemas.AffectedCohortRequestSerializer,
        responses={201: action_schemas.AffectedCohortResponseSerializer},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="affected_cohort",
        required_scopes=["replay_scanner:read", "session_recording:read", "cohort:write"],
    )
    def affected_cohort(self, request: Request, **kwargs: Any) -> Response:
        """Save the users this scanner matched as a static cohort, for surveys, funnels, and retention analysis."""
        # The cohort materializes recording-derived identities; require the same recording access
        # the observations endpoint enforces before exposing per-session results.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Saving an affected cohort requires session_recording read access.")
        # `cohort:write` in required_scopes only constrains API keys; session RBAC evaluates against this
        # viewset's replay_scanner scope object, so the caller's cohort access must be checked explicitly.
        if not viewset_base.can_access_resource(self, ResourceType.COHORT, Action.EDIT):
            raise PermissionDenied("Saving an affected cohort requires cohort edit access.")
        scanner = self.get_object()
        observations = self._impact_observations(scanner)
        body = action_schemas.AffectedCohortRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        window_days: int = body.validated_data["window_days"]
        try:
            cohort, inserted = create_affected_cohort(
                scanner,
                cast(User, request.user),
                window_days=window_days,
                verdict=body.validated_data["verdict"],
                tag=body.validated_data["tag"],
                min_score=body.validated_data["min_score"],
                max_score=body.validated_data["max_score"],
                observations=observations,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        report_user_action(
            cast(User, request.user),
            "replay_vision_affected_cohort_created",
            {
                "scanner_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "cohort_id": cohort.id,
                "users_in_cohort": inserted,
                "window_days": window_days,
            },
            team=self.team,
            request=request,
        )
        return Response(
            action_schemas.AffectedCohortResponseSerializer(
                {
                    "cohort_id": cohort.id,
                    "name": cohort.name,
                    "users_in_cohort": inserted,
                    "window_days": window_days,
                }
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=None,
        responses={
            201: action_schemas.ScannerDashboardResponseSerializer,
            200: OpenApiResponse(
                response=action_schemas.ScannerDashboardResponseSerializer,
                description="The scanner already had a dashboard.",
            ),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="create_dashboard",
        required_scopes=["replay_scanner:read", "session_recording:read", "dashboard:write", "insight:write"],
    )
    def create_dashboard(self, request: Request, **kwargs: Any) -> Response:
        """Create a dashboard that charts this scanner's observations, and link it to the scanner.

        The tiles depend on the scanner type: who the scanner matched, which accounts they belong to,
        type-specific breakdowns, and the latest matching recordings. Calling it again returns the
        existing dashboard rather than a second one."""
        # The tiles show scanner reasoning and link recordings, which is the same exposure as the observations endpoint.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Creating a scanner dashboard requires session_recording read access.")
        # `dashboard:write` in required_scopes only constrains API keys; session RBAC evaluates against this
        # viewset's replay_scanner scope object, so the caller's dashboard access must be checked explicitly.
        if not viewset_base.can_access_resource(self, ResourceType.DASHBOARD, Action.EDIT):
            raise PermissionDenied("Creating a scanner dashboard requires dashboard edit access.")
        scanner = self.get_object()
        user = cast(User, request.user)
        try:
            dashboard, created = create_scanner_dashboard(scanner, user)
        except DashboardNotViewable:
            raise PermissionDenied("This scanner already has a dashboard that you don't have access to.")
        if created:
            report_user_action(
                user,
                "replay_vision_scanner_dashboard_created",
                {
                    "scanner_id": str(scanner.id),
                    "scanner_type": scanner.scanner_type,
                    "dashboard_id": dashboard.id,
                },
                team=self.team,
                request=request,
            )
        return Response(
            action_schemas.ScannerDashboardResponseSerializer(
                {"dashboard_id": dashboard.id, "name": dashboard.name, "created": created}
            ).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @extend_schema(
        request=action_schemas.EstimateRequestSerializer,
        responses={200: action_schemas.EstimateResponseSerializer},
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="estimate",
        required_scopes=["replay_scanner:read", "session_recording:read"],
        throttle_classes=[ReplayVisionEstimateBurstRateThrottle, ReplayVisionEstimateSustainedRateThrottle],
    )
    def estimate(self, request: Request, **kwargs: Any) -> Response:
        """Estimate the observation volume a proposed scanner would generate, for the pre-save cost preview."""
        # The query runs over recording data, so a probed filter can leak recording metadata
        # (URLs, events, person properties, console logs); gate on session_recording read.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Estimating scanner volume requires session_recording read access.")

        body = action_schemas.EstimateRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        sampling_rate: float = body.validated_data["sampling_rate"]

        # Reject a scanner_id outside this project before doing any work, so it can't silently undercount the others-sum.
        # Treat missing object-level access the same as missing-entirely so a denied scanner's existence and
        # credit usage can't be inferred by comparing responses.
        scanner_id = body.validated_data.get("scanner_id")
        if scanner_id is not None:
            scanner = ReplayScanner.objects.filter(team_id=self.team_id, pk=scanner_id).first()
            if scanner is None or not authorization.check(
                resource=resource_for_object(scanner), action=Action.VIEW, subject=request_subject(request)
            ):
                raise serializers.ValidationError({"scanner_id": "No scanner with this id exists in this project."})

        # A denied experiment must read the same as a nonexistent one, mirroring
        # validate_experiment_targeting: the query runner's own access check answers with a 403,
        # which would confirm to a scanner-editor that a hidden experiment id exists.
        scope_field = "experiment" if body.validated_data.get("experiment") else "experiment_targeting"
        targeting = body.validated_data.get(scope_field)
        if targeting is not None and not is_experiment_accessible(
            self.user_access_control, self.team_id, targeting["experiment_id"]
        ):
            raise serializers.ValidationError({scope_field: "Experiment not found in this project."})

        if (query := body.validated_data.get("query")) is not None:
            self._check_query_references(query, get_authenticator_scopes(request.successful_authenticator))
        # validate_query already validated this; the empty-dict default needs `kind` to parse.
        query_dict: dict[str, Any] = dict(body.validated_data.get("query") or {})
        query_dict.setdefault("kind", "RecordingsQuery")
        recordings_query = apply_experiment_targeting(RecordingsQuery.model_validate(query_dict), targeting)

        estimate = estimate_scanner_session_volume(
            team=self.team,
            query=recordings_query,
            # The exposure filter's access check runs as the requesting user, so a preview can't
            # count exposed sessions of an experiment the caller is denied.
            user=cast(User, request.user),
            budget=PREVIEW_ESTIMATE_BUDGET,
        )
        observations_per_month = project_monthly_observations(estimate, sampling_rate)
        credits_per_observation = observation_credits_for_model(body.validated_data["model"])

        # One projection read, excluding the scanner being edited, so the editor adds this estimate on top of a
        # consistent snapshot instead of subtracting a possibly-stale per-scanner field.
        projection = spend_projection(
            self.team.organization_id, exclude_scanner_id=scanner_id, include_free_headroom=True
        )

        return Response(
            action_schemas.EstimateResponseSerializer(
                {
                    "matched_sessions_in_window": estimate.matched_sessions,
                    "window_days": estimate.effective_window_days,
                    "estimated_observations_per_month": observations_per_month,
                    "credits_per_observation": credits_per_observation,
                    "estimated_credits_per_month": observations_per_month * credits_per_observation,
                    "other_enabled_scanners_monthly_credits": projection.scanners_monthly_credits,
                    "active_backfill_credits": projection.backfills_committed_credits,
                    "free_only_monthly_credits_left": projection.free_only_monthly_credits_left or 0,
                    "sampling_rate": sampling_rate,
                }
            ).data
        )

    def _check_query_references(self, query: dict[str, Any], allowed_scopes: list[str] | None) -> None:
        if error := scanner_fields.query_reference_error(
            query, team=self.team, user_access_control=self.user_access_control, allowed_scopes=allowed_scopes
        ):
            raise ValidationError({"query": error})

    @extend_schema(
        request=action_schemas.DraftScannerRequestSerializer,
        responses={
            200: action_schemas.DraftScannerResponseSerializer,
            400: OpenApiResponse(
                response=ReplayVisionErrorSerializer,
                description="The goal is missing or AI consent hasn't been granted.",
            ),
            403: OpenApiResponse(
                response=ReplayVisionErrorSerializer,
                description="The caller lacks the required access, or the feature isn't enabled.",
            ),
            503: OpenApiResponse(response=ReplayVisionErrorSerializer, description="The draft couldn't be generated."),
        },
    )
    # Each call is an inline LLM request, so it gets the shared AI rate limits like the other inline AI endpoints.
    @action(
        detail=False,
        methods=["post"],
        url_path="draft",
        required_scopes=["replay_scanner:write", "session_recording:read"],
        throttle_classes=[AIBurstRateThrottle, AISustainedRateThrottle],
    )
    def draft(self, request: Request, **kwargs: Any) -> Response:
        """Draft a full scanner configuration from a natural-language goal and a monthly credit budget."""
        # This action is `detail=False`, so the generic gate settles for editor access to any one scanner.
        # A draft spends model budget toward a scanner only editors can save, so hold it to `create`'s bar.
        if not viewset_base.can_access_resource(self, ResourceType.REPLAY_SCANNER, Action.EDIT):
            raise PermissionDenied("Drafting a Replay Vision scanner requires edit access to this project's scanners.")
        # The draft feeds a scanner that will expose recording contents, so mirror the config actions' gate.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Drafting a Replay Vision scanner requires session_recording read access.")
        # Same consent requirement as scanner creation: the goal and the team's taxonomy go to the model.
        if not self.team.organization.is_ai_data_processing_approved:
            raise ValidationError(
                "Your organization needs to allow AI analysis before you can draft a Replay Vision scanner."
            )

        body = action_schemas.DraftScannerRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)

        goal = body.validated_data["goal"]
        free_only = body.validated_data["free_only"]
        if free_only:
            cap = org_credit_cap(self.team.organization_id)
            # A free-only scanner is sized to what the organization can spend for free, which billing can lower.
            monthly_credit_budget = free_credits_ceiling(cap)
            if monthly_credit_budget is None:
                raise ValidationError(
                    {
                        "free_only": "Every credit is free for your organization, so set a monthly credit budget "
                        "to size this scanner."
                    }
                )
            # A free-only draft saved after the free credits run out turns off before its first scan.
            if free_credits_used_up(self.team.organization_id, cap):
                raise ValidationError(
                    {
                        "free_only": "Your organization has used its free credits for this billing period. "
                        "Set a monthly credit budget instead."
                    }
                )
        else:
            monthly_credit_budget = body.validated_data["monthly_credit_budget"]
        scope = body.validated_data.get("chosen_scope")
        # The goal is customer text, so only its length goes into telemetry.
        draft_properties: dict[str, Any] = {
            "goal_length": len(goal),
            "team_id": self.team_id,
            "monthly_credit_budget": monthly_credit_budget,
            "free_only": free_only,
            "query_pinned": "query" in body.validated_data,
            "experiment_from_query": bool(scope and scope.experiment_from_query),
        }
        # Scoped tokens must not receive data their scopes exclude. Core memory is INTERNAL
        # (session-only), so any scoped token loses it; the goal-based entity grounding (surveys,
        # actions, experiments) is gated per resource against these scopes inside the drafter.
        allowed_scopes = get_authenticator_scopes(request.successful_authenticator)
        include_business_context = allowed_scopes is None
        experiment_id = body.validated_data.get("experiment_id")
        # Denied, out-of-scope and nonexistent ids read the same, so the error never confirms an experiment exists.
        if experiment_id is not None and not (
            scopes_allow_read(allowed_scopes, "experiment")
            and is_experiment_accessible(self.user_access_control, self.team_id, experiment_id)
        ):
            raise ValidationError({"experiment_id": "Experiment not found in this project."})
        if scope is not None:
            self._check_query_references(scope.query, allowed_scopes)

        try:
            drafted = draft_scanner_from_goal(
                team=self.team,
                user=cast(User, request.user),
                goal=goal,
                monthly_credit_budget=monthly_credit_budget,
                user_access_control=self.user_access_control,
                include_business_context=include_business_context,
                allowed_scopes=allowed_scopes,
                experiment_id=experiment_id,
                experiment_variants=scope.experiment_variants if scope else None,
                free_only=free_only,
                chosen_query=scope.query if scope else None,
            )
        except UnwatchableExperimentError:
            raise ValidationError(
                {"experiment_id": "Pick a running experiment that splits people, not groups, into variants."}
            )
        except UnknownExperimentVariantError as error:
            raise ValidationError({"query": f"The experiment has no variant named {error.variant!r}."})
        except DraftError as e:
            # The 503 below is deliberately uniform, so the reason only survives here.
            logger.warning(
                "replay_vision.scanner_draft.failed",
                team_id=self.team_id,
                reason=e.reason,
            )
            # Report failures too, so model errors don't read as user abandonment.
            report_user_action(
                cast(User, request.user),
                "replay_vision_scanner_drafted",
                {**draft_properties, "success": False, "failure_reason": e.reason},
                team=self.team,
                request=request,
            )
            return Response(
                {"detail": "Couldn't draft a scanner right now. Try again in a moment."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        report_user_action(
            cast(User, request.user),
            "replay_vision_scanner_drafted",
            {
                **draft_properties,
                "success": True,
                "scanner_type": drafted.scanner_type,
                # Whether the goal mapped to a real filter or fell back to no targeting.
                "has_query": bool(drafted.query),
                "query_extended": bool(drafted.query_additions),
                # Why proposed narrowing was not kept, so a prompt that keeps proposing dead filters shows up.
                "narrowing_refusal": drafted.narrowing_refusal,
                "has_experiment_targeting": drafted.scanner_type == ScannerType.EXPERIMENT,
                "experiment_picked": experiment_id is not None,
                "sampling_rate": drafted.sampling_rate,
                "model": drafted.model,
                "credit_limit": drafted.credit_limit,
                "estimated_monthly_observations": drafted.estimated_monthly_observations,
            },
            team=self.team,
            request=request,
        )

        return Response(
            action_schemas.DraftScannerResponseSerializer(
                {
                    "name": drafted.name,
                    "description": drafted.description,
                    "scanner_type": drafted.scanner_type,
                    "scanner_config": drafted.scanner_config,
                    "rationale": drafted.rationale,
                    "query": drafted.query,
                    "query_additions": drafted.query_additions,
                    "sampling_rate": drafted.sampling_rate,
                    "model": drafted.model,
                    "credit_limit": drafted.credit_limit,
                    "free_only": drafted.free_only,
                    "estimated_monthly_observations": drafted.estimated_monthly_observations,
                }
            ).data
        )
