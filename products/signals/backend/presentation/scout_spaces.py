"""The API that a scout run uses to read and write the space its scout runs in.

Every route takes the run's ID and needs the sandbox-only `signal_scout_internal:write` scope.
The server finds the space from the run's scout, so a run reaches its own space only.
"""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from drf_spectacular.utils import OpenApiResponse
from rest_framework import exceptions, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.models import User
from posthog.permissions import APIScopePermission

from products.signals.backend.facade import spaces as spaces_facade
from products.signals.backend.presentation.scout_permissions import ScoutCanonicalTeamAccessPermission
from products.signals.backend.presentation.space_serializers import (
    ScoutRunQuerySerializer,
    ScoutSpaceSerializer,
    ScoutSpaceSetupSerializer,
    ScoutSpaceSpecProposeSerializer,
    ScoutSpaceSpecUpdateSerializer,
    ScoutSpaceUpdateSerializer,
    SpaceContextSerializer,
    SpaceContextUpdateSerializer,
    SpaceReportsAddSerializer,
    SpaceSerializer,
    SpaceSpecSerializer,
    first_space_setup,
    goal_draft,
)
from products.signals.backend.presentation.spaces import (
    SpaceConflictErrorSerializer,
    SpaceErrorSerializer,
    space_errors,
)

_SCOPES = ["signal_scout_internal:write"]
_NO_SPACE = OpenApiResponse(
    response=SpaceErrorSerializer, description="The scout that the run belongs to is in no space. Code `no_space`."
)
_CONFLICT = OpenApiResponse(
    response=SpaceConflictErrorSerializer,
    description="The document changed after `base_version`. Read it again, then retry.",
)


class SignalScoutSpaceViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    serializer_class = ScoutSpaceSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    pagination_class = None

    def _run(self, request: ValidatedRequest) -> UUID:
        """The run that the request names, when the caller's token was minted for it.

        The facade refuses a trial run and a run that is not in progress, on the row that it hands to the service.
        """
        run_id = request.validated_query_data["run_id"]
        task_id = spaces_facade.scout_run_task_id(team=self.team, run_id=run_id)
        if task_id is None:
            raise exceptions.NotFound()
        authenticator = request.successful_authenticator
        bound_task_id = (
            authenticator.access_token.sandbox_task_id
            if isinstance(authenticator, OAuthAccessTokenAuthentication)
            else None
        )
        # Team scoping alone lets a run name a sibling's ID and write to that sibling's space.
        # Answered as 404, like another team's run, so the caller learns nothing about it. Checked
        # before the trial and status answers, which would tell the sibling's run apart.
        if bound_task_id is not None and bound_task_id != task_id:
            raise exceptions.NotFound()
        return run_id

    @validated_request(
        query_serializer=ScoutRunQuerySerializer,
        responses={200: ScoutSpaceSerializer, 404: _NO_SPACE},
        summary="Read the space your scout runs in",
        description=(
            "Read the Self-driving space, a space backed by a collection, that your scout runs in: its name, "
            "description, goals, the whole context document and its open specs."
        ),
        operation_id="signals_scout_space_retrieve",
    )
    @action(detail=False, methods=["get"], url_path="space", required_scopes=_SCOPES)
    def space(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        run_id = self._run(request)
        with space_errors():
            space = spaces_facade.get_run_space(team=self.team, run_id=run_id)
        return Response(ScoutSpaceSerializer(space).data)

    @validated_request(
        ScoutSpaceUpdateSerializer,
        query_serializer=ScoutRunQuerySerializer,
        responses={200: ScoutSpaceSerializer, 404: _NO_SPACE},
        summary="Update the space your scout runs in",
        description="Change the description of your space, replace its goals, or both.",
        operation_id="signals_scout_space_partial_update",
    )
    @space.mapping.patch
    def update_space(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        run_id = self._run(request)
        goals = request.validated_data.get("goals")
        with space_errors():
            space = spaces_facade.update_run_space(
                team=self.team,
                run_id=run_id,
                description=request.validated_data.get("description"),
                goals=[goal_draft(goal) for goal in goals] if goals is not None else None,
            )
        return Response(ScoutSpaceSerializer(space).data)

    @validated_request(
        SpaceContextUpdateSerializer,
        query_serializer=ScoutRunQuerySerializer,
        responses={200: SpaceContextSerializer, 404: _NO_SPACE, 409: _CONFLICT},
        summary="Replace the context document of your space",
        description=(
            "Replace the whole context document with new markdown. Send the version you read. On a conflict, "
            "read the space again and retry once. Do not rewrite or delete text that a person wrote."
        ),
        operation_id="signals_scout_space_context_update",
    )
    @action(detail=False, methods=["put"], url_path="space/context", required_scopes=_SCOPES)
    def space_context(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        run_id = self._run(request)
        with space_errors():
            context = spaces_facade.replace_run_space_context(
                team=self.team,
                run_id=run_id,
                markdown=request.validated_data["markdown"],
                base_version=request.validated_data["base_version"],
            )
        return Response(SpaceContextSerializer(context).data)

    @validated_request(
        SpaceReportsAddSerializer,
        query_serializer=ScoutRunQuerySerializer,
        responses={200: ScoutSpaceSerializer, 404: _NO_SPACE},
        summary="File reports into your space",
        description=(
            "File existing reports of the project into your space. The reports you emit are filed there "
            "without this call."
        ),
        operation_id="signals_scout_space_reports_create",
    )
    @action(detail=False, methods=["post"], url_path="space/reports", required_scopes=_SCOPES)
    def space_reports(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        run_id = self._run(request)
        with space_errors():
            space = spaces_facade.add_run_space_reports(
                team=self.team, run_id=run_id, report_ids=request.validated_data["report_ids"]
            )
        return Response(ScoutSpaceSerializer(space).data)

    @validated_request(
        ScoutSpaceSpecProposeSerializer,
        query_serializer=ScoutRunQuerySerializer,
        responses={201: SpaceSpecSerializer, 404: _NO_SPACE},
        summary="Propose a spec in your space",
        description=(
            "Propose a spec when two or more reports point at the same missing capability or the same cause. "
            "The spec waits as proposed until a person accepts or dismisses it."
        ),
        operation_id="signals_scout_space_specs_create",
    )
    @action(detail=False, methods=["post"], url_path="space/specs", required_scopes=_SCOPES)
    def space_specs(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        run_id = self._run(request)
        data = request.validated_data
        with space_errors():
            spec = spaces_facade.propose_run_space_spec(
                team=self.team,
                run_id=run_id,
                title=data["title"],
                body_markdown=data["body_markdown"],
                evidence_report_ids=data.get("evidence_report_ids", []),
            )
        return Response(SpaceSpecSerializer(spec).data, status=status.HTTP_201_CREATED)

    @validated_request(
        ScoutSpaceSpecUpdateSerializer,
        query_serializer=ScoutRunQuerySerializer,
        responses={200: SpaceSpecSerializer, 404: _NO_SPACE, 409: _CONFLICT},
        summary="Update a spec in your space",
        description="Change the body or the evidence of a spec in your space. You cannot change its state.",
        operation_id="signals_scout_space_specs_partial_update",
    )
    @action(
        detail=False, methods=["patch"], url_path=r"space/specs/(?P<spec_id>[0-9a-fA-F-]{36})", required_scopes=_SCOPES
    )
    def space_spec(self, request: ValidatedRequest, spec_id: str, **kwargs: Any) -> Response:
        try:
            # The route takes any 36 characters of hex digits and dashes, which is not always a UUID.
            parsed_spec_id = UUID(spec_id)
        except ValueError:
            raise exceptions.NotFound()
        run_id = self._run(request)
        data = request.validated_data
        with space_errors():
            spec = spaces_facade.update_run_space_spec(
                team=self.team,
                run_id=run_id,
                spec_id=parsed_spec_id,
                body_markdown=data.get("body_markdown"),
                base_version=data.get("base_version"),
                evidence_report_ids=data.get("evidence_report_ids"),
            )
        return Response(SpaceSpecSerializer(spec).data)

    @validated_request(
        ScoutSpaceSetupSerializer,
        query_serializer=ScoutRunQuerySerializer,
        responses={
            201: SpaceSerializer,
            400: OpenApiResponse(
                response=SpaceErrorSerializer,
                description="The run is not a first-space setup, or it already wrote its space.",
            ),
        },
        summary="Write the first space",
        description=(
            "Create the space that a first-space setup decided on, in one call: its name, description, goals, "
            "context document, scouts and reports. Only the first-space scout may call it, once per run."
        ),
        operation_id="signals_scout_space_setup_create",
    )
    @action(detail=False, methods=["post"], url_path="space/setup", required_scopes=_SCOPES)
    def space_setup(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        run_id = self._run(request)
        with space_errors():
            space = spaces_facade.apply_first_space_setup(
                team=self.team,
                user=cast(User, request.user),
                run_id=run_id,
                setup_plan=first_space_setup(request.validated_data),
            )
        return Response(SpaceSerializer(space).data, status=status.HTTP_201_CREATED)
