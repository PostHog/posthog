from datetime import datetime
from typing import cast
from uuid import UUID

from django.conf import settings
from django.http import HttpResponse
from django.http.response import HttpResponseBase

from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.pagination import facade_page_response
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.streaming import sse_streaming_response
from posthog.api.utils import action
from posthog.auth import OAuthAccessTokenAuthentication, SessionAuthentication
from posthog.exceptions import Conflict

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import ListWizardRunsInput, WizardRunDTO
from products.wizard.backend.facade.enums import WizardRunEnvironment, WizardRunStatus
from products.wizard.backend.facade.errors import (
    IllegalStatusTransitionError,
    WizardProjectNotPickableError,
    WizardProjectSelectionNotPendingError,
    WizardRunNotFoundError,
)
from products.wizard.backend.presentation.permissions import WizardRunAuthenticationRequired
from products.wizard.backend.presentation.runs.errors import (
    WIZARD_RUN_CREATION_ERRORS,
    WizardRunCreationError,
    run_creation_api_error,
)
from products.wizard.backend.presentation.runs.pagination import WizardRunPagination
from products.wizard.backend.presentation.runs.serializers import (
    UpdateWizardRunTaskListSerializer,
    WizardRunCreateRequestSerializer,
    WizardRunErrorSerializer,
    WizardRunProjectPickRequestSerializer,
    WizardRunSerializer,
    WizardRunStatusUpdateRequestSerializer,
    WizardRunTaskListSerializer,
)
from products.wizard.backend.presentation.runs.stream import wizard_run_event_stream
from products.wizard.backend.presentation.security import refuse_blocked_gateway_identity
from products.wizard.backend.presentation.sessions.views import EventStreamRenderer, _wizard_sync_killswitch_enabled
from products.wizard.backend.presentation.throttles import WizardRunCreateThrottle, WizardRunReadThrottle


class WizardRunViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    API endpoints for local and cloud Wizard runs.
    """

    permission_classes = [WizardRunAuthenticationRequired]
    scope_object = "wizard_run"
    scope_object_read_actions = ["list", "retrieve", "stream"]
    scope_object_write_actions = ["create", "partial_update", "project_selection"]
    http_method_names = ["get", "post", "patch", "head", "options"]
    lookup_field = "run_id"
    lookup_value_regex = "[0-9a-fA-F-]{36}"
    path_parameters = {"run_id": UUID}
    pagination_class = WizardRunPagination

    def get_throttles(self) -> list:
        if self.action == "create":
            return [WizardRunCreateThrottle()]
        return [WizardRunReadThrottle()]

    @extend_schema(
        responses={200: WizardRunSerializer(many=True)},
        parameters=[
            OpenApiParameter(
                name="status",
                type=str,
                enum=[status.value for status in WizardRunStatus],
                many=True,
                style="form",
                explode=False,
                description="Filter by one or more comma-separated run statuses.",
            ),
            OpenApiParameter(
                name="created_after",
                type=datetime,
                description="Only return runs created after this timestamp.",
            ),
            OpenApiParameter(
                name="created_by_id",
                type=int,
                description="Only return runs created by this user.",
            ),
        ],
        description="List Wizard runs for this project, ordered from newest to oldest.",
    )
    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        # GET /projects/:projectId/wizard/runs
        raw_status = request.query_params.get("status")
        try:
            statuses = (
                tuple(WizardRunStatus(value) for value in raw_status.split(",")) if raw_status is not None else ()
            )
        except ValueError as error:
            raise ValidationError({"status": "Invalid run status."}) from error
        raw_created_after = request.query_params.get("created_after")
        created_after = (
            cast(datetime, serializers.DateTimeField().run_validation(raw_created_after))
            if raw_created_after is not None
            else None
        )
        raw_created_by_id = request.query_params.get("created_by_id")
        created_by_id = (
            cast(int, serializers.IntegerField().run_validation(raw_created_by_id))
            if raw_created_by_id is not None
            else None
        )
        filters = ListWizardRunsInput(
            team_id=self.team_id, statuses=statuses, created_after=created_after, created_by_id=created_by_id
        )
        return facade_page_response(
            self, lambda page: wizard_facade.list_runs(filters, page), serializer_class=WizardRunSerializer
        )

    @extend_schema(
        request=WizardRunCreateRequestSerializer,
        responses={
            201: WizardRunSerializer,
            400: OpenApiResponse(response=WizardRunErrorSerializer),
            403: OpenApiResponse(response=WizardRunErrorSerializer),
            404: OpenApiResponse(response=WizardRunErrorSerializer),
            429: OpenApiResponse(response=WizardRunErrorSerializer),
        },
        description="Create a local or cloud Wizard run for a project workspace.",
    )
    def create(self, request: Request, *args: object, **kwargs: object) -> Response:
        # POST /projects/:projectId/wizard/runs
        serializer = WizardRunCreateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        params = serializer.to_contract(team_id=self.team_id, created_by_id=cast(int, request.user.id))

        # TODO: if creating a local run, only allow the Wizard's client ID.
        # Users should not be allowed to create local runs.

        if params.environment == WizardRunEnvironment.CLOUD:
            self._validate_cloud_creation(request)
            refuse_blocked_gateway_identity(request, self.team.organization_id, call_site="wizard_run")

        try:
            result = wizard_facade.create_run_with_result(params)
        except WIZARD_RUN_CREATION_ERRORS as error:
            raise run_creation_api_error(cast(WizardRunCreationError, error))

        response_status = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK

        return Response(WizardRunSerializer(result.run).data, status=response_status)

    @staticmethod
    def _validate_cloud_creation(request: Request) -> None:
        if not settings.WIZARD_CLOUD_RUN_OAUTH_CLIENT_ID:
            raise NotFound("Running the Wizard in the cloud is not available.")
        if not isinstance(request.successful_authenticator, SessionAuthentication):
            raise PermissionDenied("Sign in to start a cloud Wizard run.")

    @extend_schema(
        responses={
            200: WizardRunSerializer,
            404: OpenApiResponse(response=WizardRunErrorSerializer),
        },
        description="Retrieve a Wizard run in this project.",
    )
    # GET /projects/:projectId/wizard/runs/:runId
    def retrieve(self, request: Request, *args: object, **kwargs: object) -> Response:
        run = self._get_run()
        return Response(WizardRunSerializer(run).data)

    @extend_schema(
        description="Stream the current run state and subsequent updates. Use EventSource to consume this endpoint.",
        responses={(200, "text/event-stream"): {"type": "string"}, 204: None},
    )
    @action(detail=True, methods=["get"], pagination_class=None, renderer_classes=[EventStreamRenderer])
    def stream(self, request: Request, *args: object, **kwargs: object) -> HttpResponseBase:
        if _wizard_sync_killswitch_enabled(str(getattr(request.user, "distinct_id", self.team_id))):
            return HttpResponse(status=204)
        run = self._get_run()
        # The event stream is async, which WSGI can't consume; 204 stops EventSource reconnecting.
        if getattr(settings, "SERVER_GATEWAY_INTERFACE", "ASGI") != "ASGI":
            return HttpResponse(status=204)
        return sse_streaming_response(wizard_run_event_stream(self.team_id, run.id), endpoint="wizard_run")

    @extend_schema(
        request=WizardRunStatusUpdateRequestSerializer,
        responses={
            200: WizardRunSerializer,
            400: OpenApiResponse(response=WizardRunErrorSerializer),
            403: OpenApiResponse(response=WizardRunErrorSerializer),
            404: OpenApiResponse(response=WizardRunErrorSerializer),
            409: OpenApiResponse(response=WizardRunErrorSerializer),
        },
        description="Change the terminal status of a local Wizard run.",
    )
    # PATCH /projects/:projectId/wizard/runs/:runId
    def partial_update(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = WizardRunStatusUpdateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        next_status = serializer.to_status()

        try:
            current = self._get_owned_run()

            if current.environment == WizardRunEnvironment.CLOUD:
                if next_status != WizardRunStatus.CANCELLED:
                    raise Conflict(
                        "Only cancellation can be requested for a cloud Wizard run.", code="cloud_run_managed"
                    )

                run = wizard_facade.cancel_run(self.team_id, current.id)

            elif next_status == WizardRunStatus.CANCELLED:
                run = wizard_facade.cancel_run(self.team_id, current.id)

            else:
                # todo: once we have the state sync system, all transitions should be handled by it
                run = wizard_facade.update_run_status(
                    self.team_id,
                    current.id,
                    next_status,
                    error_code=serializer.to_error_code(),
                )

        except IllegalStatusTransitionError:
            raise Conflict(
                f"This Wizard run cannot be {next_status.value} from its current status.",
                code="invalid_transition",
            )

        return Response(WizardRunSerializer(run).data)

    @extend_schema(
        request=WizardRunProjectPickRequestSerializer,
        responses={
            200: WizardRunSerializer,
            400: OpenApiResponse(response=WizardRunErrorSerializer),
            403: OpenApiResponse(response=WizardRunErrorSerializer),
            404: OpenApiResponse(response=WizardRunErrorSerializer),
            409: OpenApiResponse(response=WizardRunErrorSerializer),
        },
        description="Pick the project a cloud Wizard run works in, while the run waits for that pick.",
    )
    # POST /projects/:projectId/wizard/runs/:runId/project_selection
    @action(detail=True, methods=["post"], url_path="project_selection")
    def project_selection(self, request: Request, *args: object, **kwargs: object) -> Response:
        # The pick is a person's answer in PostHog, so a token cannot give it.
        if not isinstance(request.successful_authenticator, SessionAuthentication):
            raise PermissionDenied("Sign in to PostHog to pick the project for this Wizard run.")
        current = self._get_owned_run()
        serializer = WizardRunProjectPickRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            run = wizard_facade.answer_project_selection(
                self.team_id, current.id, cast(str, serializer.validated_data["project"])
            )
        except WizardProjectSelectionNotPendingError:
            raise Conflict("This Wizard run is not waiting for a project.", code="selection_not_pending")
        except WizardProjectNotPickableError:
            raise ValidationError({"project": "Pick one of the projects this run can work in."})
        return Response(WizardRunSerializer(run).data)

    def _get_run(self) -> WizardRunDTO:
        try:
            return wizard_facade.get_run(self.team_id, self.kwargs["run_id"])
        except WizardRunNotFoundError:
            raise NotFound("No Wizard run was found for this project.")

    def _get_owned_run(self) -> WizardRunDTO:
        run = self._get_run()

        if run.created_by_id != self.request.user.id:
            raise PermissionDenied("Only the user who started this Wizard run can update it.")

        return run


class WizardRunTasksViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    API endpoints for managing Wizard run tasks. Access is scoped to the Wizard only.

    The Wizard should be the only client that can update the tasks of a run.
    """

    scope_object = "wizard_run"
    scope_object_read_actions = ["get_tasks"]
    scope_object_write_actions = ["tasks"]
    http_method_names = ["get", "put", "head", "options"]
    pagination_class = None
    lookup_field = "run_id"
    lookup_value_regex = "[0-9a-fA-F-]{36}"

    def get_throttles(self) -> list:
        return [WizardRunReadThrottle()]

    # PUT /projects/:projectId/wizard/runs/:runId/tasks
    @extend_schema(request=UpdateWizardRunTaskListSerializer, responses={204: None})
    @action(detail=True, methods=["put"], url_path="tasks")
    def tasks(self, request: Request, *args: object, **kwargs: object) -> Response:
        if not isinstance(request.successful_authenticator, OAuthAccessTokenAuthentication):
            raise PermissionDenied("Use the setup agent's OAuth credentials to update run tasks.")
        run = self._get_run()
        if run.created_by_id != request.user.id:
            raise PermissionDenied("Only the user who started this Wizard run can update it.")

        serializer = UpdateWizardRunTaskListSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        wizard_facade.update_run_task_list(self.team_id, run.id, serializer.to_contract())
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(responses={200: WizardRunTaskListSerializer})
    @tasks.mapping.get
    def get_tasks(self, request: Request, *args: object, **kwargs: object) -> Response:
        return Response(WizardRunTaskListSerializer(self._get_run()).data)

    def _get_run(self) -> WizardRunDTO:
        try:
            return wizard_facade.get_run(self.team_id, UUID(cast(str, self.kwargs["run_id"])))
        except WizardRunNotFoundError:
            raise NotFound("No Wizard run was found for this project.")
