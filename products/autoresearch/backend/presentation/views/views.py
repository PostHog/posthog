"""
DRF views for autoresearch.

Responsibilities:
- Validate incoming JSON (via serializers)
- Call facade functions
- Convert contracts to JSON responses

No business logic here — that lives behind ``facade/api.py``.
"""

from dataclasses import fields
from typing import Any, cast
from uuid import UUID

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import (
    serializers as drf_serializers,
    viewsets,
)
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.fields import empty
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from posthog.api.mixins import validated_request
from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import PathParameter, TeamAndOrgViewSetMixin
from posthog.models.user import User
from posthog.oauth_provenance import get_oauth_access_token, is_sandbox_origin_request
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle

from products.autoresearch.backend.facade import api
from products.autoresearch.backend.facade.access import has_autoresearch_access, training_refusal
from products.autoresearch.backend.facade.contracts import (
    ArtifactNotFound,
    ArtifactStorageUnavailable,
    AutoresearchConflict,
    InvalidArtifactPath,
    InvalidTarget,
    PipelineNotFound,
    SuggestionNotFound,
    TrainingBudgetReached,
    TrainingRunCapReached,
    TrainingRunNotFound,
)
from products.tasks.backend.facade import api as tasks_facade

from .serializers import (
    START_TRAINING_REFUSED_SERIALIZER,
    AgentModelOptionsSerializer,
    ArtifactContentSerializer,
    ArtifactDeleteResultSerializer,
    ArtifactListSerializer,
    ArtifactPathSerializer,
    ArtifactUploadSerializer,
    AutoresearchIterationSerializer,
    AutoresearchModelSerializer,
    AutoresearchPipelineCreateSerializer,
    AutoresearchPipelineSerializer,
    AutoresearchRunSerializer,
    AutoresearchSuggestionSerializer,
    AutoresearchTrainingRunSerializer,
    CompleteTrainingRunSerializer,
    CreateSuggestionSerializer,
    MaterializeFeaturesRequestSerializer,
    MaterializeFeaturesResponseSerializer,
    OnlinePerformanceQuerySerializer,
    OnlinePerformanceSerializer,
    OpenTrainingRunSerializer,
    ProjectLimitsSerializer,
    ProjectLimitsUpdateSerializer,
    RecordIterationSerializer,
    ResolvedTemplateSerializer,
    ResolveTemplateRequestSerializer,
    RespondToSuggestionSerializer,
    StartTrainingRequestSerializer,
    StoredArtifactSerializer,
    TemplateInfoSerializer,
    TrainingBudgetReachedSerializer,
    TrainingRunCapReachedSerializer,
    TrainingRunHistoryQuerySerializer,
    TrainingRunHistorySerializer,
    ValidatePipelineRequestSerializer,
    ValidatePipelineResponseSerializer,
    has_action_scope,
    resolve_target,
    validate_event_target,
)

logger = structlog.get_logger(__name__)


class AutoresearchAccessPermission(BasePermission):
    """Gate the autoresearch product behind the `autoresearch` feature flag."""

    message = "Autoresearch is not enabled for this team."

    def has_permission(self, request: Request, view: APIView) -> bool:
        team_id = getattr(view, "team_id", None)
        return has_autoresearch_access(request.user, team_id=team_id)


class ArtifactStorageUnavailableError(APIException):
    status_code = 503
    default_detail = "Object storage is unavailable, so the artifact could not be stored. Try again in a moment."
    default_code = "artifact_storage_unavailable"


def _parent_pipeline_id(view: Any) -> UUID | None:
    """The pipeline this nested route is scoped to, or None on the unscoped collection route."""
    return view.kwargs.get("parent_lookup_pipeline_id")


def _require_parent_pipeline_id(view: Any) -> UUID:
    """The pipeline id for a route that cannot act without one."""
    pipeline_id = _parent_pipeline_id(view)
    if pipeline_id is None:
        raise ValidationError("Pipeline not found.")
    return pipeline_id


def _is_training_agent_sandbox(request: Request, team_id: int) -> bool:
    """Whether to treat a sandbox request as the autoresearch training agent.

    A request without a task-bound sandbox token counts as the training agent, so the check
    fails closed when the header alone marks the request.
    """
    task_id = getattr(get_oauth_access_token(request), "sandbox_task_id", None)
    if task_id is None:
        return True
    tasks = tasks_facade.get_tasks_by_ids([task_id], [team_id])
    return not tasks or tasks[0].origin_product == tasks_facade.TaskOriginProduct.AUTORESEARCH


def _pipeline_write_fields(validated: Any) -> dict[str, Any]:
    """The fields to persist.

    ``validated`` is the write contract, where a field the request body did not carry is left as
    the ``empty`` sentinel. Skipping those is what stops a PATCH writing a default over a field
    the caller never mentioned; the values ``validate()`` derived are real, so they carry through.
    """
    return {
        f.name: getattr(validated, f.name) for f in fields(validated) if getattr(validated, f.name, empty) is not empty
    }


def _validated_with_sentinels(serializer: drf_serializers.BaseSerializer) -> Any:
    # On a partial update `DataclassSerializer.validated_data` swaps each `empty` sentinel for the
    # dataclass default, so reading it would write defaults over every field the PATCH left out.
    return drf_serializers.BaseSerializer.validated_data.fget(serializer)  # type: ignore[attr-defined]


@extend_schema(tags=["autoresearch"])
class AutoresearchPipelineViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    """
    Manage autoresearch prediction pipelines.

    A pipeline defines a target event, population, and horizon. The autoresearch
    training loop finds the best predictive recipe; the inference workflow scores
    users daily and emits autoresearch_prediction events.
    """

    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this autoresearch pipeline.")
    }
    scope_object = "autoresearch"
    # The HogQL actions also carry their own `required_scopes`, so a scoped token needs `query:read` too.
    scope_object_read_actions = [
        "list",
        "retrieve",
        "validate_definition",
        "list_templates",
        "resolve_template",
        "online_performance",
        "agent_models",
        "limits",
    ]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "start_training",
        "run_inference",
        "run_validation",
        "archive",
        "pause",
        "resume",
        "update_limits",
    ]
    permission_classes = [AutoresearchAccessPermission]
    serializer_class = AutoresearchPipelineSerializer
    queryset = None  # data is reached through the facade; declared for router/schema only
    pagination_class = FacadeLimitOffsetPagination

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if self.action not in self.scope_object_write_actions or not is_sandbox_origin_request(request):
            return
        # A training run is a paid Tasks sandbox, so a person starts it. Tasks applies the same
        # rule to its own launches.
        if self.action == "start_training":
            raise PermissionDenied(
                "Training cannot be started from inside a sandbox. Start training from the pipeline's page in PostHog."
            )
        # The training spend cap bounds what sandboxes cost, so no sandbox agent may change it.
        if self.action == "update_limits":
            raise PermissionDenied(
                "The training budget cannot be changed from inside a sandbox. Change it in PostHog instead."
            )
        # A sandbox token carries team-wide autoresearch:write, and the training agent writes only
        # through its run, so a confused or injected agent must not reach pipeline writes. A
        # user-driven sandbox, such as a PostHog AI task, can do what its user can do.
        if _is_training_agent_sandbox(request, self.team_id):
            raise PermissionDenied("Pipelines cannot be changed from inside a sandbox.")

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Scores on persons and the cleanup's $unset are person writes, so any request that turns
        # them on or off, or archives or deletes a pipeline that writes them, needs person:write
        # like /score does.
        if self.action in ("create", "update", "partial_update"):
            # A JSON null or list body is not a dict, so let the serializer reject it with a 400.
            writes_persons = isinstance(request.data, dict) and "write_person_property" in request.data
        elif self.action in ("archive", "destroy") and not getattr(self, "swagger_fake_view", False):
            # Schema generation has no pipeline to read, so it documents the base scopes.
            writes_persons = api.pipeline_writes_person_property(self.team_id, self.kwargs["pk"])
        else:
            writes_persons = False
        return ["autoresearch:write", "person:write"] if writes_persons else None

    def get_throttles(self) -> list[BaseThrottle]:
        # Several unsampled ClickHouse scans per call, so a personal API key gets the ClickHouse budget.
        if self.action in ("resolve_template", "validate_definition", "run_inference", "run_validation"):
            return [ClickHouseBurstRateThrottle(), ClickHouseSustainedRateThrottle()]
        return super().get_throttles()

    def get_serializer_class(self) -> type[AutoresearchPipelineSerializer | AutoresearchPipelineCreateSerializer]:
        if self.action in ("create", "partial_update", "update"):
            return AutoresearchPipelineCreateSerializer
        return AutoresearchPipelineSerializer

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return facade_page_response(
            self,
            lambda page: api.list_pipelines(self.team_id, page),
            serializer_class=AutoresearchPipelineSerializer,
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            pipeline = api.get_pipeline(self.team_id, self.kwargs["pk"])
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        return Response(AutoresearchPipelineSerializer(instance=pipeline).data)

    @extend_schema(
        request=AutoresearchPipelineCreateSerializer,
        # `create` responds with the read serializer, not the write one. Without this,
        # drf-spectacular infers the response from `get_serializer_class()` and the
        # generated client loses `id` — which `enrich_url: '{id}'` needs.
        responses={201: AutoresearchPipelineSerializer},
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = AutoresearchPipelineCreateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        pipeline = api.create_pipeline(
            self.team_id,
            fields=_pipeline_write_fields(serializer.validated_data),
            created_by=cast(User, request.user),
        )
        output = AutoresearchPipelineSerializer(instance=pipeline)
        headers = self.get_success_headers(output.data)
        return Response(output.data, status=201, headers=headers)

    @extend_schema(request=AutoresearchPipelineCreateSerializer, responses={200: AutoresearchPipelineSerializer})
    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        partial = kwargs.pop("partial", False)
        context = {**self.get_serializer_context(), "pipeline_id": self.kwargs["pk"]}
        serializer = AutoresearchPipelineCreateSerializer(data=request.data, partial=partial, context=context)
        # Validation reads the stored pipeline (the trained-model guard), so a missing or archived
        # id surfaces there first and must map to the same 404 as the write.
        try:
            serializer.is_valid(raise_exception=True)
            pipeline = api.update_pipeline(
                self.team_id,
                self.kwargs["pk"],
                fields=_pipeline_write_fields(_validated_with_sentinels(serializer)),
                user_id=request.user.pk,
            )
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchPipelineSerializer(instance=pipeline).data)

    # Both respond with the read serializer, so the generated client keeps `id` for `enrich_url`.
    @extend_schema(request=AutoresearchPipelineCreateSerializer, responses={200: AutoresearchPipelineSerializer})
    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    @extend_schema(
        responses={
            204: OpenApiResponse(description="The pipeline and its rows were deleted."),
            400: OpenApiResponse(description="A training run is in progress for this pipeline."),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
        }
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            api.delete_pipeline(self.team_id, self.kwargs["pk"], user_id=self.request.user.pk)
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(status=204)

    @extend_schema(
        responses={200: TemplateInfoSerializer(many=True)},
        summary="List available templates",
        description=(
            "Return all built-in autoresearch prediction templates. "
            "Each entry describes what the template predicts, its default horizon and prediction mode, "
            "and whether it requires you to supply a target_event. "
            "After choosing a template, call autoresearch-resolve-template-create to get a fully "
            "resolved pipeline config ready to pass to autoresearch-create."
        ),
    )
    @action(detail=False, methods=["get"], url_path="templates", pagination_class=None)
    def list_templates(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(TemplateInfoSerializer(instance=api.list_templates(), many=True).data)

    @extend_schema(
        responses={200: AgentModelOptionsSerializer},
        summary="List training agent models",
        description=(
            "Return the models a pipeline's training agent may run on, with the reasoning efforts each supports "
            "and its relative token cost, plus the model and effort a pipeline with blank settings uses. "
            "Pass a model id as agent_model and an effort as agent_reasoning_effort on create or update."
        ),
    )
    @action(detail=False, methods=["get"], url_path="agent_models", pagination_class=None)
    def agent_models(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(AgentModelOptionsSerializer(instance=api.list_agent_model_options()).data)

    @extend_schema(
        responses={200: ProjectLimitsSerializer},
        summary="Read the project's limits",
        description=(
            "Return the project's autoresearch limits and how much of each it is using: sandbox training runs "
            "against the daily limit, with when the next run can start at the limit, the "
            "most experiments per training run, live pipelines against the live pipeline limit, and this UTC "
            "calendar month's training spend against the monthly budget, with when it resets. "
            "Read-only; it runs no queries."
        ),
    )
    @action(detail=False, methods=["get"], url_path="limits", pagination_class=None)
    def limits(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(ProjectLimitsSerializer(instance=api.get_project_limits(self.team_id)).data)

    @validated_request(
        request_serializer=ProjectLimitsUpdateSerializer,
        responses={
            200: OpenApiResponse(
                response=ProjectLimitsSerializer, description="The project's limits after the change."
            ),
            400: OpenApiResponse(
                description=(
                    "The budget is above training_spend_ceiling_usd_per_month, which the error names, "
                    "or the body names a limit only staff can change."
                )
            ),
            403: OpenApiResponse(description="The request came from inside a sandbox."),
        },
        operation_id="autoresearch_limits_partial_update",
        summary="Change the project's training budget",
        description=(
            "Set the project's own monthly budget for sandbox training, in whole US dollars, up to the ceiling that "
            "the limits endpoint reports. At the budget a new training run is refused, a run in progress finishes, "
            "and scoring continues. The month is the UTC calendar month. Null clears the project's budget, so the "
            "ceiling applies. The other limits can only be changed by staff. The change is recorded in the activity log."
        ),
    )
    @limits.mapping.patch
    def update_limits(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            project_limits = api.set_project_training_spend_cap(
                self.team_id, request.validated_data["max_training_spend_usd_per_month"]
            )
        except AutoresearchConflict as exc:
            raise ValidationError({"max_training_spend_usd_per_month": str(exc)}) from exc
        return Response(ProjectLimitsSerializer(instance=project_limits).data)

    @validated_request(
        request_serializer=ResolveTemplateRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ResolvedTemplateSerializer,
                description=(
                    "Resolved pipeline config. Pass target_event, horizon_days, training_lookback_days, "
                    "training_population, inference_population, and output_person_property directly "
                    "to autoresearch-create. Always run autoresearch-validate-create on the resolved "
                    "config before creating."
                ),
            ),
            400: OpenApiResponse(description="Unknown template key or missing required target_event override."),
        },
        summary="Resolve a template",
        description=(
            "Resolve a template key and optional overrides into a concrete pipeline config. "
            "For activity-based templates ('likely_active_soon', 'at_risk_of_inactivity', "
            "'return_after_first_use'), the target event is auto-resolved from your event schema — "
            "check resolved_activity_event and activity_event_alternatives, then override if needed. "
            "For 'feature_adoption' and 'repeat_key_behavior', supply target_event. "
            "After resolving, call autoresearch-validate-create to check volume and warnings, "
            "then autoresearch-create to create the pipeline."
        ),
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=False,
        methods=["post"],
        url_path="resolve-template",
        required_scopes=["autoresearch:read", "query:read"],
    )
    def resolve_template(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        try:
            resolved = api.resolve_template(
                self.team_id,
                template_key=data["template_key"],
                target_event_override=data.get("target_event"),
                horizon_days_override=data.get("horizon_days"),
                user=cast(User, request.user),
            )
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        # The auto-resolved event is the team's own data, so it gets the same check as an override.
        validate_event_target(resolved.target_event, error_key="target_event")
        return Response(ResolvedTemplateSerializer(instance=resolved).data)

    @validated_request(
        request_serializer=ValidatePipelineRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ValidatePipelineResponseSerializer,
                description="Validation result with volume estimates, base rate, and warnings.",
            ),
        },
        summary="Validate a pipeline definition",
        description=(
            "Validate a proposed pipeline's target event and population before creating it. "
            "Returns volume estimates, base rate, and any warnings. Creation does not enforce the result: "
            "'horizon_exceeds_lookback' and an 'error' 'population_too_large' mean a run would fail, and the other "
            "'error' codes mean the data is too thin for a reliable model. Call this before autoresearch-create."
        ),
    )
    @action(detail=False, methods=["post"], url_path="validate", required_scopes=["autoresearch:read", "query:read"])
    def validate_definition(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        target_event, target_definition = resolve_target(
            team=self.team,
            target_event=data.get("target_event", ""),
            target_definition=data.get("target_definition"),
            request=request,
        )
        result = api.validate_definition(
            self.team_id,
            target_event=target_event,
            target_definition=target_definition,
            horizon_days=data.get("horizon_days", 7),
            training_lookback_days=data.get("training_lookback_days", 180),
            training_population=data["training_population"],
            # Creation stores the training population when this is omitted or empty, so count the same one.
            inference_population=data.get("inference_population") or data["training_population"],
            user=cast(User, request.user),
        )
        return Response(ValidatePipelineResponseSerializer(instance=result).data)

    @validated_request(
        request_serializer=StartTrainingRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=AutoresearchTrainingRunSerializer,
                description="The created training run. Poll it through the training runs endpoint.",
            ),
            400: OpenApiResponse(
                description=(
                    "A training run is already in progress, the pipeline is paused, "
                    "the pipeline's target or creator is no longer valid, "
                    "or the pipeline is a draft and the project already has its limit of live pipelines."
                )
            ),
            403: OpenApiResponse(
                description=(
                    "The organization is deactivated or pending deletion (code 'organization_deactivated'), "
                    "the organization has not approved AI data processing (code 'ai_data_processing_not_approved'), "
                    "autoresearch is not enabled for the caller, or the request comes from inside a sandbox."
                )
            ),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
            429: OpenApiResponse(
                response=START_TRAINING_REFUSED_SERIALIZER,
                description=(
                    "The project used its daily limit of training runs, or its monthly training budget "
                    "(code 'training_budget_reached')."
                ),
            ),
        },
        summary="Start a training run",
        description=(
            "Start an asynchronous training run for this pipeline. Creates a Task/TaskRun sandbox where "
            "the autoresearch agent iterates on features and models, and returns the run immediately with "
            "status 'running'. Poll the training run until it reaches a terminal status (completed or "
            "failed). A pipeline's first run has no champion until it completes and promotion runs; on a "
            "retrain the existing champion stays live and keeps scoring until a new one is promoted."
        ),
    )
    # The sandbox agent gets a token with these read scopes, so the caller must already hold them.
    @action(
        detail=True,
        methods=["post"],
        url_path="train",
        required_scopes=["autoresearch:write", "query:read", "insight:read"],
    )
    def start_training(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # Session auth passes ActiveOrganizationPermission, so a deactivated organization is refused here.
        if refusal := training_refusal(request.user, self.organization, team_id=self.team_id):
            raise PermissionDenied(refusal.detail, code=refusal.code)
        try:
            training_run = api.start_training(
                self.team_id,
                self.kwargs["pk"],
                iteration_budget=request.validated_data.get("iteration_budget"),
                user_id=cast(User, request.user).id,
                # Training labels on the action's steps, so an action target needs the same scope it took to set.
                allow_action_target=has_action_scope(request),
            )
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        except InvalidTarget as exc:
            raise ValidationError({"target_definition": str(exc)}) from exc
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        except TrainingRunCapReached as exc:
            body = {"detail": str(exc), "used": exc.used, "limit": exc.limit, "next_slot_at": exc.next_slot_at}
            return Response(TrainingRunCapReachedSerializer(instance=body).data, status=429)
        except TrainingBudgetReached as exc:
            budget_body = {
                "detail": str(exc),
                "code": exc.code,
                "spent_usd": exc.spent_usd,
                "limit_usd": exc.limit_usd,
                "resets_at": exc.resets_at,
            }
            return Response(TrainingBudgetReachedSerializer(instance=budget_body).data, status=429)
        return Response(AutoresearchTrainingRunSerializer(instance=training_run).data)

    @validated_request(
        responses={
            200: OpenApiResponse(
                response=AutoresearchRunSerializer,
                description=(
                    "The inference run, with status running. If a run for the pipeline is already running, "
                    "this is that run. Poll the run until its status is completed or failed."
                ),
            ),
            400: OpenApiResponse(
                description=(
                    "The pipeline has no champion model or is paused, or an action target needs the action:read scope."
                )
            ),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
        },
        summary="Run inference (score users)",
        description=(
            "Start scoring the inference population using the champion model. Scoring runs in the background: "
            "it emits autoresearch_prediction events for each scored user and sets the pipeline's "
            "output_person_property on each scored person. The response returns at once with the running run. "
            "A second request while a run is running returns that run and starts nothing. "
            "The daily Temporal inference workflow also scores each pipeline on its cadence."
        ),
    )
    # Scoring sets the pipeline's output property on every scored person, so it needs person:write too.
    @action(
        detail=True,
        methods=["post"],
        url_path="score",
        required_scopes=["autoresearch:write", "query:read", "person:write"],
    )
    def run_inference(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            run = api.score_pipeline(
                self.team_id,
                self.kwargs["pk"],
                user=cast(User, request.user),
                # Scoring can label or select on the action's steps, so an action target needs the action scope.
                allow_action_target=has_action_scope(request),
            )
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        except InvalidTarget as exc:
            raise ValidationError({"target_definition": str(exc)}) from exc
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchRunSerializer(instance=run).data)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response=AutoresearchRunSerializer(many=True),
                description=(
                    "One AutoresearchRun per matured prediction date that was validated. "
                    "Empty list when no prediction dates have matured yet."
                ),
            ),
            400: OpenApiResponse(description="An action target needs the action:read scope."),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
        },
        summary="Run online validation",
        description=(
            "Validate predictions against realized outcomes for all matured prediction dates. "
            "A prediction date is matured when today >= prediction_date + horizon_days. "
            "Computes realized AUC, Brier score, calibration error (ECE), and lift@10/20 per model. "
            "Updates the model's realized_score, calibration_error, and clears the is_preliminary flag. "
            "Already-validated dates are skipped. In production this is triggered by the daily "
            "Temporal validation workflow after inference runs."
        ),
    )
    # pagination_class=None so the generated client types the response as a bare array of runs
    # (matching what this returns) rather than a paginated envelope.
    @action(
        detail=True,
        methods=["post"],
        url_path="validate_online",
        pagination_class=None,
        required_scopes=["autoresearch:write", "query:read"],
    )
    def run_validation(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            runs = api.validate_pipeline_online(
                self.team_id,
                self.kwargs["pk"],
                user=cast(User, request.user),
                # Realized labels come from the action's steps, so an action target needs the action scope.
                allow_action_target=has_action_scope(request),
            )
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        except InvalidTarget as exc:
            raise ValidationError({"target_definition": str(exc)}) from exc
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchRunSerializer(instance=runs, many=True).data)

    @validated_request(
        query_serializer=OnlinePerformanceQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=OnlinePerformanceSerializer,
                description="Realized metrics per model per validated prediction date, newest date first.",
            ),
            404: OpenApiResponse(description="The pipeline does not exist."),
        },
        summary="Read realized performance history",
        description=(
            "Return the realized metrics online validation recorded for each model on each validated "
            "prediction date, newest date first. Each row has realized AUC with a 95% interval, Brier score, "
            "calibration error, quantile calibration bins, mean predicted probability against the base rate, "
            "lift, and the model's role when it emitted and now. The rows come from the validation runs, so a "
            "former champion that a promotion archived keeps its history. Read-only; it runs no queries."
        ),
    )
    @action(detail=True, methods=["get"], url_path="online_performance", pagination_class=None)
    def online_performance(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            performance = api.online_performance(
                self.team_id, self.kwargs["pk"], limit=request.validated_query_data["limit"]
            )
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        return Response(OnlinePerformanceSerializer(instance=performance).data)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response=AutoresearchPipelineSerializer,
                description="The pipeline after archiving.",
            ),
            400: OpenApiResponse(description="A training run is in progress for this pipeline."),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
        },
        summary="Archive a pipeline",
        description=(
            "Soft-delete a pipeline. Stops daily scoring and training. Predictions and metrics are preserved. "
            "When write_person_property is on, a cleanup run removes output_person_property from the people it scored. "
            "Refused while a training run is in progress."
        ),
    )
    @action(detail=True, methods=["post"], url_path="archive")
    def archive(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._set_status("archived")

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response=AutoresearchPipelineSerializer,
                description="The pipeline after pausing.",
            ),
            400: OpenApiResponse(description="The pipeline is not running."),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
        },
        summary="Pause a pipeline",
        description=(
            "Pause daily scoring and training on a running pipeline. The pipeline can be resumed later. "
            "A training run already in progress finishes and can promote a new champion, "
            "but the pipeline stays paused and scores nobody until it is resumed."
        ),
    )
    @action(detail=True, methods=["post"], url_path="pause")
    def pause(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._set_status("paused")

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response=AutoresearchPipelineSerializer,
                description="The pipeline after resuming.",
            ),
            400: OpenApiResponse(
                description="The pipeline is not paused, or the project already has its limit of live pipelines."
            ),
            404: OpenApiResponse(description="The pipeline does not exist or is archived."),
        },
        summary="Resume a pipeline",
        description=(
            "Resume a paused pipeline. Daily scoring and training will restart on the next cadence tick. "
            "Refused when the project already has its limit of live pipelines, which the limits endpoint reports."
        ),
    )
    @action(detail=True, methods=["post"], url_path="resume")
    def resume(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._set_status("running")

    def _set_status(self, status: str) -> Response:
        try:
            pipeline = api.set_pipeline_status(
                self.team_id, self.kwargs["pk"], status=status, user_id=self.request.user.pk
            )
        except PipelineNotFound:
            raise NotFound("Pipeline not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchPipelineSerializer(instance=pipeline).data)


@extend_schema(tags=["autoresearch"])
class AutoresearchModelViewSet(TeamAndOrgViewSetMixin, viewsets.ReadOnlyModelViewSet):
    """
    List and retrieve champion/challenger models for a pipeline.

    Models are the persisted artifacts produced by training runs. Each model
    holds a portable recipe (feature SQL, transforms, model class, params) that
    the daily inference workflow compiles to score users.
    """

    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this autoresearch model."),
        "pipeline_id": UUID,
    }
    scope_object = "autoresearch"
    scope_object_read_actions = ["list", "retrieve"]
    scope_object_write_actions: list[str] = []
    permission_classes = [AutoresearchAccessPermission]
    serializer_class = AutoresearchModelSerializer
    queryset = None  # data is reached through the facade; declared for router/schema only
    pagination_class = FacadeLimitOffsetPagination

    def _should_skip_parents_filter(self) -> bool:
        return True

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return facade_page_response(
            self,
            lambda page: api.list_models(self.team_id, pipeline_id=_parent_pipeline_id(self), page=page),
            serializer_class=AutoresearchModelSerializer,
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        model = api.get_model(self.team_id, self.kwargs["pk"], pipeline_id=_parent_pipeline_id(self))
        if model is None:
            raise NotFound("Model not found.")
        return Response(AutoresearchModelSerializer(instance=model).data)


@extend_schema(tags=["autoresearch"])
class AutoresearchRunViewSet(TeamAndOrgViewSetMixin, viewsets.ReadOnlyModelViewSet):
    """
    List and retrieve inference and validation runs for a pipeline.
    """

    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this autoresearch run."),
        "pipeline_id": UUID,
    }
    scope_object = "autoresearch"
    scope_object_read_actions = ["list", "retrieve"]
    scope_object_write_actions: list[str] = []
    permission_classes = [AutoresearchAccessPermission]
    serializer_class = AutoresearchRunSerializer
    queryset = None  # data is reached through the facade; declared for router/schema only
    pagination_class = FacadeLimitOffsetPagination

    def _should_skip_parents_filter(self) -> bool:
        return True

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return facade_page_response(
            self,
            lambda page: api.list_runs(self.team_id, pipeline_id=_parent_pipeline_id(self), page=page),
            serializer_class=AutoresearchRunSerializer,
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        run = api.get_run(self.team_id, self.kwargs["pk"], pipeline_id=_parent_pipeline_id(self))
        if run is None:
            raise NotFound("Run not found.")
        return Response(AutoresearchRunSerializer(instance=run).data)


@extend_schema(tags=["autoresearch"])
class AutoresearchTrainingRunViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    """
    List and retrieve training runs for a pipeline.

    A training run records the agent's search for a model: each iteration's recipe and holdout
    score, and the summary of the run once it completes.
    """

    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this autoresearch training run."),
        "pipeline_id": UUID,
    }
    scope_object = "autoresearch"
    scope_object_read_actions = ["list", "retrieve", "list_artifacts", "get_artifact", "history"]
    scope_object_write_actions = [
        "create",
        "record_iteration",
        "complete",
        "materialize_features",
        "upload_artifact",
        "delete_artifact",
        "stop",
    ]
    permission_classes = [AutoresearchAccessPermission]
    serializer_class = AutoresearchTrainingRunSerializer
    queryset = None  # data is reached through the facade; declared for router/schema only
    pagination_class = FacadeLimitOffsetPagination

    def get_throttles(self) -> list[BaseThrottle]:
        # The feature query and the anchor count are unsampled ClickHouse scans, so a personal API
        # key gets the ClickHouse budget here as on the pipeline viewset's query-backed actions.
        if self.action == "materialize_features":
            return [ClickHouseBurstRateThrottle(), ClickHouseSustainedRateThrottle()]
        return super().get_throttles()

    # A training run is opened and appended to, never edited or deleted.
    http_method_names = ["get", "post", "head", "options"]

    def _should_skip_parents_filter(self) -> bool:
        return True

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return facade_page_response(
            self,
            lambda page: api.list_training_runs(self.team_id, pipeline_id=_parent_pipeline_id(self), page=page),
            serializer_class=AutoresearchTrainingRunSerializer,
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        training_run = api.get_training_run(self.team_id, self.kwargs["pk"], pipeline_id=_parent_pipeline_id(self))
        if training_run is None:
            raise NotFound("Training run not found.")
        return Response(AutoresearchTrainingRunSerializer(instance=training_run).data)

    @validated_request(
        request_serializer=OpenTrainingRunSerializer,
        responses={
            201: OpenApiResponse(
                response=AutoresearchTrainingRunSerializer,
                description="The opened training run. Record iterations against its id, then call complete.",
            ),
            400: OpenApiResponse(
                description=(
                    "The pipeline is archived or paused, a run is already in progress, "
                    "an action target needs the action:read scope, or the pipeline is a draft, which this run "
                    "would make live, and the project already has its limit of live pipelines."
                )
            ),
        },
        summary="Open a training run",
        description=(
            "Open a new training run for a pipeline and return its id. An agent — the in-house sandbox, an "
            "external bring-your-own agent, or a scheduled job — then records iterations against this run "
            "and finalizes it with the complete endpoint. The run starts in 'running'."
        ),
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # The training agent works inside the run /train opened for it, so it never opens one itself.
        if is_sandbox_origin_request(request):
            raise PermissionDenied("Training runs cannot be opened from inside a sandbox.")
        try:
            training_run = api.open_training_run(
                self.team_id,
                _require_parent_pipeline_id(self),
                iteration_budget=request.validated_data.get("iteration_budget"),
                allow_action_target=has_action_scope(request),
            )
        except PipelineNotFound as exc:
            raise NotFound(str(exc)) from exc
        except InvalidTarget as exc:
            raise ValidationError({"target_definition": str(exc)}) from exc
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchTrainingRunSerializer(instance=training_run).data, status=201)

    @validated_request(
        request_serializer=RecordIterationSerializer,
        responses={
            201: OpenApiResponse(
                response=AutoresearchIterationSerializer,
                description="The recorded iteration.",
            ),
            400: OpenApiResponse(
                description=(
                    "Recipe failed validation (feature_sql does not read from {anchors}, model_class missing, "
                    "a non-object model_params), the run is not running, its iteration budget is used, or "
                    "baseline_of_model is not the current champion or another iteration is already the baseline."
                )
            ),
        },
        summary="Record a training iteration",
        description=(
            "Record one iteration of an open training run. Idempotent on iteration_number: re-sending the "
            "same number updates that iteration. A new iteration_number is refused once the run's "
            "iteration_budget is used. The recipe is validated server-side: feature_sql must be a read-only "
            "SELECT from {anchors} keyed on person_id, and model_class must be set. The class allowlist "
            "applies only at completion, to a run that uploaded no bundle. baseline_of_model marks the one "
            "iteration that refits the current champion's recipe on this run's data."
        ),
    )
    @action(detail=True, methods=["post"], url_path="iterations")
    def record_iteration(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            iteration = api.record_iteration(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                fields=dict(request.validated_data),
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchIterationSerializer(instance=iteration).data, status=201)

    @validated_request(
        request_serializer=MaterializeFeaturesRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=MaterializeFeaturesResponseSerializer,
                description="Sandbox paths to the train/holdout feature and label parquet files, plus row counts and feature columns.",
            ),
            400: OpenApiResponse(
                description=(
                    "Run not running, features_sql invalid, sandbox unavailable, the query produced no usable "
                    "rows, or the holdout split cannot be scored."
                )
            ),
        },
        summary="Materialize training features to the sandbox",
        description=(
            "Run features_sql server-side against the labeled training population and write the resulting "
            "train/holdout feature and label parquet files directly into this run's sandbox. Returns the local "
            "sandbox paths, row counts, and feature columns. The rows never pass through the agent's context and "
            "there is no 500-row cap. Read the returned paths with pd.read_parquet and iterate in Python."
        ),
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="materialize-features",
        required_scopes=["autoresearch:write", "query:read"],
    )
    def materialize_features(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            result = api.materialize_features(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                features_sql=request.validated_data["features_sql"],
                user=cast(User, request.user),
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        logger.info(
            "autoresearch_features_materialized_to_sandbox",
            training_run_id=str(self.kwargs["pk"]),
            n_train=result.n_train,
            n_holdout=result.n_holdout,
            n_features=result.n_features,
        )
        return Response(MaterializeFeaturesResponseSerializer(instance=result).data)

    @validated_request(
        request_serializer=CompleteTrainingRunSerializer,
        responses={
            200: OpenApiResponse(
                response=AutoresearchTrainingRunSerializer,
                description="The completed training run. Call autoresearch-models-list to see the resulting champion/challenger.",
            ),
            400: OpenApiResponse(
                description="Run is already completed or failed, has no recorded iterations, or has no usable model artifact (no bundle and no feature SQL)."
            ),
        },
        summary="Complete a training run",
        description=(
            "Finalize a training run. The backend selects the kept iteration with the highest holdout score, "
            "decides champion vs challenger via the promotion ladder, and persists the model. "
            "best_iteration_id is advisory: it breaks a tie at the top score and is otherwise logged and "
            "ignored. Agents cannot set the champion directly, because promotion is server-side."
        ),
    )
    @action(detail=True, methods=["post"], url_path="complete")
    def complete(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        try:
            training_run = api.complete_run(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                best_iteration_id=data.get("best_iteration_id"),
                model_explanation=data.get("model_explanation") or {},
                recommended_next=data.get("recommended_next") or "",
                distillation=data.get("distillation") or "",
                report_notebook_short_id=data.get("report_notebook_short_id") or "",
                reader_summary=data.get("reader_summary"),
                headline=data.get("headline"),
                next_steps=data.get("next_steps"),
                verdict=data.get("verdict"),
                verdict_reason=data.get("verdict_reason"),
                verdict_next_run_in_days=data.get("verdict_next_run_in_days"),
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchTrainingRunSerializer(instance=training_run).data)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response=AutoresearchTrainingRunSerializer,
                description="The stopped training run, with status 'failed'.",
            ),
            400: OpenApiResponse(description="The training run already finished."),
            403: OpenApiResponse(description="The request came from the training agent's sandbox."),
            404: OpenApiResponse(description="The training run does not exist under this pipeline."),
        },
        summary="Stop a training run",
        description=(
            "Stop a pending or running training run. The run fails with a 'stopped' error, its sandbox is "
            "cancelled, and no model is promoted from it, so the current champion keeps scoring. The iterations "
            "it recorded stay. When this was the pipeline's first run, the pipeline goes back to draft and its "
            "definition can change again. The run still counts against the project's daily training limit."
        ),
    )
    @action(detail=True, methods=["post"], url_path="stop")
    def stop(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # The training agent writes only through its own run, so a confused or injected agent must not stop runs.
        if is_sandbox_origin_request(request) and _is_training_agent_sandbox(request, self.team_id):
            raise PermissionDenied("Training runs cannot be stopped from inside a training sandbox.")
        try:
            training_run = api.stop_training_run(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                user_id=request.user.pk,
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchTrainingRunSerializer(instance=training_run).data)

    @validated_request(
        query_serializer=TrainingRunHistoryQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=TrainingRunHistorySerializer,
                description="Prior completed training runs with their iteration trails, for orienting a new run.",
            )
        },
        summary="Read prior training-run history",
        description=(
            "Return recent completed training runs and their iteration trails so a new run can learn "
            "from what was already tried. Scoped to this pipeline first, then same-target sibling "
            "pipelines on the team. Read this before iterating to reuse winning features and avoid "
            "repeating discarded approaches."
        ),
    )
    @action(detail=False, methods=["get"], url_path="history", pagination_class=None)
    def history(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        limit = request.validated_query_data["limit"]
        try:
            history = api.training_run_history(self.team_id, _require_parent_pipeline_id(self), limit=limit)
        except PipelineNotFound as exc:
            raise NotFound(str(exc)) from exc
        return Response(TrainingRunHistorySerializer(instance=history).data)

    @extend_schema(
        responses={
            200: OpenApiResponse(
                response=ArtifactListSerializer,
                description="The relative paths of every file in this run's artifact bundle.",
            ),
        },
        summary="List artifact bundle files",
        description=(
            "List the files an agent has uploaded for this training run's artifact bundle "
            "(train.py, predict.py, features.sql, and any eda/ notebooks)."
        ),
    )
    @action(detail=True, methods=["get"], url_path="artifacts")
    def list_artifacts(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            listing = api.list_artifacts(self.team_id, self.kwargs["pk"], pipeline_id=_parent_pipeline_id(self))
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        return Response(ArtifactListSerializer(instance=listing).data)

    @validated_request(
        request_serializer=ArtifactUploadSerializer,
        responses={
            201: OpenApiResponse(
                response=StoredArtifactSerializer,
                description="The stored file's path, size, and content hash.",
            ),
            400: OpenApiResponse(
                description=(
                    "Invalid or reserved path, content is not base64, file exceeds the size limit, the bundle "
                    "holds its maximum number of files, or the run is no longer running."
                )
            ),
            503: OpenApiResponse(description="Object storage is unavailable; nothing was stored."),
        },
        summary="Upload an artifact bundle file",
        description=(
            "Upload one file of this training run's artifact bundle. Send the file contents "
            "base64-encoded in content_base64. Re-uploading the same path overwrites it. "
            "Use this — not curl/set_output — to author train.py, predict.py, and features.sql. "
            "The bundle is frozen once the run completes or fails."
        ),
    )
    @action(detail=True, methods=["post"], url_path="artifacts/upload")
    def upload_artifact(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        try:
            stored = api.write_artifact(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                path=data["path"],
                content_base64=data["content_base64"],
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except (AutoresearchConflict, InvalidArtifactPath) as exc:
            raise ValidationError(str(exc)) from exc
        except ArtifactStorageUnavailable as exc:
            raise ArtifactStorageUnavailableError(str(exc)) from exc
        return Response(StoredArtifactSerializer(instance=stored).data, status=201)

    @validated_request(
        request_serializer=ArtifactPathSerializer,
        responses={
            200: OpenApiResponse(
                response=ArtifactContentSerializer,
                description="The file's content, base64-encoded, with its size and hash.",
            ),
            404: OpenApiResponse(description="No file at that path in this run's bundle."),
        },
        summary="Get an artifact bundle file",
        description="Fetch one file from this training run's artifact bundle, base64-encoded.",
    )
    @action(detail=True, methods=["post"], url_path="artifacts/get")
    def get_artifact(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            content = api.read_artifact(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                path=request.validated_data["path"],
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except InvalidArtifactPath as exc:
            raise ValidationError(str(exc)) from exc
        except ArtifactNotFound as exc:
            raise NotFound(str(exc)) from exc
        return Response(ArtifactContentSerializer(instance=content).data)

    @validated_request(
        request_serializer=ArtifactPathSerializer,
        responses={
            200: OpenApiResponse(
                response=ArtifactDeleteResultSerializer,
                description="Whether a file existed at that path and was removed.",
            ),
            400: OpenApiResponse(description="Invalid path, or the run is no longer running."),
            503: OpenApiResponse(description="Object storage is unavailable; nothing was deleted."),
        },
        summary="Delete an artifact bundle file",
        description=(
            "Remove one file from this training run's artifact bundle. Idempotent — deleting a missing "
            "file is a no-op. The bundle is frozen once the run completes or fails."
        ),
    )
    @action(detail=True, methods=["post"], url_path="artifacts/delete")
    def delete_artifact(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            result = api.delete_artifact(
                self.team_id,
                self.kwargs["pk"],
                pipeline_id=_parent_pipeline_id(self),
                path=request.validated_data["path"],
            )
        except TrainingRunNotFound:
            raise NotFound("Training run not found.")
        except (AutoresearchConflict, InvalidArtifactPath) as exc:
            raise ValidationError(str(exc)) from exc
        except ArtifactStorageUnavailable as exc:
            raise ArtifactStorageUnavailableError(str(exc)) from exc
        return Response(ArtifactDeleteResultSerializer(instance=result).data)


@extend_schema(tags=["autoresearch"])
class AutoresearchSuggestionViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    Submit and list steering suggestions for a running pipeline.

    A suggestion is a free-text hypothesis or direction injected by a user or agent.
    At the start of the next training batch the sandbox agent reads pending suggestions
    and decides whether to translate each into a concrete iteration, apply it as a
    search constraint, or dismiss it with rationale.
    """

    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this autoresearch suggestion."),
        "pipeline_id": UUID,
    }
    scope_object = "autoresearch"
    scope_object_read_actions = ["list", "retrieve"]
    scope_object_write_actions = ["create", "respond"]
    permission_classes = [AutoresearchAccessPermission]
    serializer_class = AutoresearchSuggestionSerializer
    queryset = None  # data is reached through the facade; declared for router/schema only
    pagination_class = FacadeLimitOffsetPagination

    def _should_skip_parents_filter(self) -> bool:
        return True

    @extend_schema(
        responses={200: AutoresearchSuggestionSerializer(many=True)},
        summary="List suggestions",
        description=(
            "List steering suggestions for a pipeline, ordered most recent first. "
            "Check 'status' to see which have been picked up or acted on by the agent."
        ),
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return facade_page_response(
            self,
            lambda page: api.list_suggestions(self.team_id, pipeline_id=_parent_pipeline_id(self), page=page),
            serializer_class=AutoresearchSuggestionSerializer,
        )

    @extend_schema(
        responses={200: AutoresearchSuggestionSerializer},
        summary="Get suggestion",
        description="Get details for a specific suggestion including its status and agent_response.",
    )
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        suggestion = api.get_suggestion(self.team_id, self.kwargs["pk"], pipeline_id=_parent_pipeline_id(self))
        if suggestion is None:
            raise NotFound("Suggestion not found.")
        return Response(AutoresearchSuggestionSerializer(instance=suggestion).data)

    @validated_request(
        request_serializer=CreateSuggestionSerializer,
        responses={
            201: OpenApiResponse(
                response=AutoresearchSuggestionSerializer,
                description="The created suggestion. The agent will pick it up at the start of the next training batch.",
            ),
        },
        summary="Submit a suggestion",
        description=(
            "Inject a free-text hypothesis or direction into a running pipeline. "
            "The sandbox agent reads queued suggestions at the start of each iteration batch and decides: "
            "translate into a concrete iteration ('acted_on'), apply as a search constraint ('picked_up'), "
            "or reject with rationale ('dismissed'). "
            "Use priority='try_next' to instruct the agent to act on this before autonomous iterations; "
            "'consider' is advisory. "
            "Check 'agent_response' after the next training run to see how the suggestion was interpreted."
        ),
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        try:
            suggestion = api.create_suggestion(
                self.team_id,
                _require_parent_pipeline_id(self),
                prompt=data["prompt"],
                priority=data.get("priority", "consider"),
                # The permission class rejects anonymous callers, so this is always a real user.
                created_by=cast(User, request.user),
                from_training_agent=is_sandbox_origin_request(request)
                and _is_training_agent_sandbox(request, self.team_id),
            )
        except PipelineNotFound as exc:
            raise NotFound(str(exc)) from exc
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchSuggestionSerializer(instance=suggestion).data, status=201)

    @validated_request(
        request_serializer=RespondToSuggestionSerializer,
        responses={
            200: OpenApiResponse(
                response=AutoresearchSuggestionSerializer,
                description="The updated suggestion with its new status and agent_response.",
            ),
            400: OpenApiResponse(
                description=(
                    "The status would move the suggestion backwards, acted_on has no linked iteration, "
                    "a dismissal has no explanation, or the pipeline is archived."
                )
            ),
        },
        summary="Respond to a suggestion",
        description=(
            "Record how the agent handled a steering suggestion: set status to 'picked_up' (applied as a "
            "search constraint), 'acted_on' (spawned iterations), or 'dismissed' (rejected — explain in "
            "agent_response), and write the agent_response note the human will read. Call this from the "
            "training loop after deciding what to do with a pending suggestion. Recording an iteration with "
            "parent_suggestion set already advances a suggestion to 'acted_on'; use this to add the narrative "
            "or to mark a suggestion picked_up/dismissed without spawning an iteration. A suggestion only "
            "moves forward (queued, picked_up, then acted_on or dismissed); the same status again updates the note."
        ),
    )
    @action(detail=True, methods=["post"], url_path="respond")
    def respond(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        try:
            suggestion = api.respond_to_suggestion(
                self.team_id,
                self.kwargs["pk"],
                status=data["status"],
                agent_response=data.get("agent_response"),
                pipeline_id=_parent_pipeline_id(self),
            )
        except SuggestionNotFound:
            raise NotFound("Suggestion not found.")
        except AutoresearchConflict as exc:
            raise ValidationError(str(exc)) from exc
        return Response(AutoresearchSuggestionSerializer(instance=suggestion).data)
