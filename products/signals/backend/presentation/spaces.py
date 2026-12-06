"""The API that people and their agents use to work with Self-driving spaces.

A space is a top-level collection with Self-driving data attached. Every route sits under
`signals/spaces/` and uses the `inbox` scope: `inbox:read` to read and `inbox:write` to change.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import QuerySet

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.pagination import BasePagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.file_system.file_system import file_system_access_filter
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import DefaultLimitOffsetPagination, FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import PathParameter, TeamAndOrgViewSetMixin
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.exceptions import Conflict
from posthog.models import User
from posthog.paging import Page, PageRequest
from posthog.permissions import (
    APIScopePermission,
    get_authenticator_scopes,
    is_scout_sandbox_request,
    scopes_missing_after_legacy_fallback,
)

from products.signals.backend.facade import spaces as spaces_facade
from products.signals.backend.facade.spaces import (
    ContextConflict,
    InvalidSpecTransition,
    MemoryEntry,
    NoSpace,
    NotebookAccessDenied,
    ScoutRunNotFound,
    ScoutRunNotInProgress,
    SetupRefused,
    SpaceNotFound,
    Spec,
    SpecConflict,
)
from products.signals.backend.presentation.scout_permissions import (
    SCOUT_CREATE_SCOPES,
    ScoutCanonicalTeamAccessPermission,
)
from products.signals.backend.presentation.space_serializers import (
    SpaceContextSerializer,
    SpaceContextUpdateSerializer,
    SpaceCreateSerializer,
    SpaceGoalCreateSerializer,
    SpaceGoalSerializer,
    SpaceGoalUpdateSerializer,
    SpaceMemoryEntrySerializer,
    SpaceScoutsAddSerializer,
    SpaceSerializer,
    SpaceSetupStatusSerializer,
    SpaceSpecCreateSerializer,
    SpaceSpecDetailSerializer,
    SpaceSpecListQuerySerializer,
    SpaceSpecSerializer,
    SpaceSpecUpdateSerializer,
    SpaceUpdateSerializer,
    goal_draft,
    spec_changes,
)

SPACE_ID = PathParameter(type=UUID, description="Identifier of the space.")


class NotBuilt(APIException):
    status_code = status.HTTP_501_NOT_IMPLEMENTED
    default_detail = "This part of spaces is not available yet."
    default_code = "not_implemented"


class SpaceErrorSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Kind of error, such as `validation_error`.")
    code = serializers.CharField(help_text="Machine-readable reason, such as `folder_exists` or `context_conflict`.")
    detail = serializers.CharField(help_text="What went wrong.")
    attr = serializers.CharField(allow_null=True, help_text="The request field the error is about, when there is one.")


class SpaceConflictExtraSerializer(serializers.Serializer):
    current_version = serializers.IntegerField(
        help_text="The document's version now. Read the document again, then send this as `base_version`."
    )


class SpaceConflictErrorSerializer(SpaceErrorSerializer):
    extra = SpaceConflictExtraSerializer(help_text="What a retry needs.")


class SpaceConflict(Conflict):
    def __init__(self, detail: str, *, code: str, current_version: int) -> None:
        super().__init__(detail, code=code)
        # drf-exceptions-hog adds `extra` to the error body, so the caller can read again without a second request.
        self.extra = {"current_version": current_version}


def _conflict(error: ContextConflict | SpecConflict, *, code: str, detail: str) -> SpaceConflict:
    return SpaceConflict(detail, code=code, current_version=error.current_version)


@contextmanager
def space_errors() -> Iterator[None]:
    """Turn the errors a space service raises into the API's responses."""
    try:
        yield
    except NotImplementedError:
        raise NotBuilt()
    except (ObjectDoesNotExist, SpaceNotFound, ScoutRunNotFound):
        raise NotFound()
    except NoSpace:
        raise NotFound("This scout runs in no space.", code="no_space")
    except NotebookAccessDenied as error:
        raise PermissionDenied(str(error))
    except ContextConflict as error:
        raise _conflict(
            error,
            code="context_conflict",
            detail="The context document changed after you read it. Read it again, then retry.",
        )
    except SpecConflict as error:
        raise _conflict(
            error, code="spec_conflict", detail="The spec's body changed after you read it. Read it again, then retry."
        )
    except InvalidSpecTransition as error:
        raise serializers.ValidationError({"state": str(error)})
    except SetupRefused as error:
        raise serializers.ValidationError(str(error), code=error.code)
    except ScoutRunNotInProgress as error:
        raise serializers.ValidationError(
            {"status": f"A space can only be reached from an in-progress run (current: {error.status})."}
        )


class SpacePagination(FacadeLimitOffsetPagination, DefaultLimitOffsetPagination):
    pass


class BaseSpaceViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    # Spaces belong to the canonical project, so a member of a child environment needs access to its parent.
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "inbox"
    # Spaces are project-wide and no object grant names one, so a grant on one inbox object opens none of them.
    requires_resource_level_access = True
    pagination_class: type[BasePagination] | None = SpacePagination

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str]:
        # The routes carry custom actions that the default action names do not cover, so the method decides.
        return ["inbox:read"] if request.method in ("GET", "HEAD", "OPTIONS") else ["inbox:write"]

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        # A scout token carries `inbox:read` and `inbox:write`, which would let a scout read and change
        # every space of the project here, and start inbox work through the report list on the acting
        # person's behalf. The `scout/space/` endpoints confine a run to its own scout's space.
        if is_scout_sandbox_request(request):
            raise PermissionDenied("Scouts reach their own space through the `scout/space/` endpoints.")

    def _user(self) -> User:
        return cast(User, self.request.user)

    def _visible(self) -> Callable[[QuerySet], QuerySet]:
        return file_system_access_filter(self, spaces_facade.canonical_team(self.team))

    def _token_scopes(self) -> list[str] | None:
        """The scopes of the personal API key or OAuth token behind this request, or None for a session."""
        return get_authenticator_scopes(self.request.successful_authenticator)

    def _by_agent(self) -> bool:
        """Whether a person's agent sent this request. An agent reaches these routes through MCP with a key or token."""
        return self._token_scopes() is not None

    def _may_create_scouts(self) -> bool:
        """Whether this request's credential could create a scout through `POST signals/scout/`.

        A session carries no token scopes and decides nothing here, the same as on that endpoint.
        """
        scopes = self._token_scopes()
        if scopes is None or "*" in scopes:
            return True
        return not scopes_missing_after_legacy_fallback(self.request, self, scopes, list(SCOUT_CREATE_SCOPES))


class SignalSpaceViewSet(BaseSpaceViewSet):
    serializer_class = SpaceSerializer
    path_parameters = {"pk": SPACE_ID}

    @extend_schema(
        summary="List spaces",
        description=(
            "List the project's Self-driving spaces, by name. A space is one area of your product that "
            "Self-driving looks after, backed by a collection. It is not a task channel."
        ),
        responses={200: SpaceSerializer(many=True)},
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        def fetch(page: PageRequest) -> Page[spaces_facade.Space]:
            return spaces_facade.list_spaces(team=self.team, user=self._user(), page=page)

        return facade_page_response(self, fetch, SpaceSerializer)

    @validated_request(
        request_serializer=SpaceCreateSerializer,
        responses={
            201: SpaceSerializer,
            400: OpenApiResponse(response=SpaceErrorSerializer, description="The name or the collection is refused."),
            409: OpenApiResponse(
                response=SpaceErrorSerializer, description="A folder with this name exists. Code `folder_exists`."
            ),
        },
        summary="Create a space",
        description=(
            "Create a Self-driving space on a new collection, or on an existing one. The space gets a context "
            "document, a notebook filed in the collection, for people and scouts to fill in."
        ),
    )
    def create(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        with space_errors():
            space = spaces_facade.create_space(
                team=self.team,
                user=self._user(),
                name=data.get("name"),
                collection_id=data.get("collection_id"),
                description=data.get("description", ""),
                visible=self._visible(),
            )
        return Response(SpaceSerializer(space).data, status=status.HTTP_201_CREATED)

    @extend_schema(summary="Get a space", responses={200: SpaceSerializer})
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            space = spaces_facade.get_space(team=self.team, user=self._user(), space_id=self.kwargs["pk"])
        return Response(SpaceSerializer(space).data)

    @validated_request(
        request_serializer=SpaceUpdateSerializer,
        responses={
            200: SpaceSerializer,
            409: OpenApiResponse(
                response=SpaceErrorSerializer, description="A folder with this name exists. Code `folder_exists`."
            ),
        },
        summary="Rename or describe a space",
        description="Change a space's name, its description, or both. A new name renames the collection.",
    )
    def partial_update(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        with space_errors():
            space = spaces_facade.update_space(
                team=self.team,
                user=self._user(),
                space_id=self.kwargs["pk"],
                name=data.get("name"),
                description=data.get("description"),
                visible=self._visible(),
            )
        return Response(SpaceSerializer(space).data)

    @extend_schema(
        summary="Delete a space",
        description=(
            "Delete a space with its goals and specs' states. The collection and every file in it stay, and "
            "the space's scouts keep running project-wide."
        ),
        responses={204: None},
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            spaces_facade.delete_space(team_id=self.team_id, space_id=self.kwargs["pk"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Read a space's context document",
        description="Read the markdown document that tells scouts what a space is for and what they learned in it.",
        responses={200: SpaceContextSerializer},
    )
    @action(detail=True, methods=["get"], url_path="context", pagination_class=None)
    def context(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            context = spaces_facade.get_context(team_id=self.team_id, user=self._user(), space_id=self.kwargs["pk"])
        return Response(SpaceContextSerializer(context).data)

    @validated_request(
        request_serializer=SpaceContextUpdateSerializer,
        responses={
            200: SpaceContextSerializer,
            409: OpenApiResponse(
                response=SpaceConflictErrorSerializer,
                description="The document changed after `base_version`. Code `context_conflict`.",
            ),
        },
        summary="Replace a space's context document",
        description=(
            "Replace the whole context document with new markdown. Send the version you read. The write is "
            "refused when someone else changed the document after it."
        ),
    )
    @context.mapping.put
    def replace_context(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        with space_errors():
            context = spaces_facade.replace_context(
                team_id=self.team_id,
                user=self._user(),
                space_id=self.kwargs["pk"],
                markdown=data["markdown"],
                base_version=data["base_version"],
            )
        return Response(SpaceContextSerializer(context).data)

    @extend_schema(
        summary="List what a space's scouts remember",
        description=(
            "List the scratchpad entries that runs of a space's scouts wrote, newest first. Read-only. "
            "An entry of kind `learned` is something a scout decided a later run should know."
        ),
        responses={200: SpaceMemoryEntrySerializer(many=True)},
    )
    @action(detail=True, methods=["get"], url_path="memory")
    def memory(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        def fetch(page: PageRequest) -> Page[MemoryEntry]:
            return spaces_facade.list_memory(
                team_id=self.team_id, user=self._user(), space_id=self.kwargs["pk"], page=page
            )

        with space_errors():
            return facade_page_response(self, fetch, SpaceMemoryEntrySerializer)

    @extend_schema(
        summary="Read your first-space setup",
        description="Read where the space setup that you asked for stands, and the space it created.",
        responses={200: SpaceSetupStatusSerializer},
    )
    @action(detail=False, methods=["get"], url_path="setup", pagination_class=None)
    def first_space_setup(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            setup_status = spaces_facade.first_space_setup_status(team=self.team, user=self._user())
        return Response(SpaceSetupStatusSerializer(setup_status).data)

    @extend_schema(
        summary="Set up a first space",
        description=(
            "Start a scout that creates one working space for you from the project's activity and its "
            "connected repositories: a description, goals, a context document, scouts and recent reports. "
            "Runs once per request. Read the result with the status endpoint."
        ),
        request=None,
        responses={
            202: SpaceSetupStatusSerializer,
            400: OpenApiResponse(response=SpaceErrorSerializer, description="The setup cannot start."),
        },
    )
    @first_space_setup.mapping.post
    def start_first_space_setup(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            setup_status = spaces_facade.start_first_space_setup(
                team=self.team,
                user=self._user(),
                may_create_scouts=self._may_create_scouts(),
                visible=self._visible(),
            )
        return Response(SpaceSetupStatusSerializer(setup_status).data, status=status.HTTP_202_ACCEPTED)


class SignalSpaceGoalViewSet(BaseSpaceViewSet):
    serializer_class = SpaceGoalSerializer
    pagination_class = None
    lookup_url_kwarg = "goal_id"
    path_parameters = {
        "space_id": SPACE_ID,
        "goal_id": PathParameter(type=UUID, description="Identifier of the goal."),
    }

    @extend_schema(
        summary="List a space's goals",
        description="List what a space is trying to achieve, in order. A space holds at most ten goals.",
        responses={200: SpaceGoalSerializer(many=True)},
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            goals = spaces_facade.list_goals(
                team=self.team, user=self._user(), space_id=self.kwargs["parent_lookup_space_id"]
            )
        return Response(SpaceGoalSerializer(goals, many=True).data)

    @validated_request(
        request_serializer=SpaceGoalCreateSerializer,
        responses={201: SpaceGoalSerializer},
        summary="Add a goal to a space",
        description="Add a goal: a sentence, and optionally the saved insight that shows it.",
    )
    def create(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            goal = spaces_facade.create_goal(
                team=self.team,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                draft=goal_draft(request.validated_data),
                position=request.validated_data.get("position"),
            )
        return Response(SpaceGoalSerializer(goal).data, status=status.HTTP_201_CREATED)

    @validated_request(
        request_serializer=SpaceGoalUpdateSerializer,
        responses={200: SpaceGoalSerializer},
        summary="Change a goal",
        description="Change a goal's text, its insight, or its place in the list.",
    )
    def partial_update(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        with space_errors():
            goal = spaces_facade.update_goal(
                team=self.team,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                goal_id=self.kwargs["goal_id"],
                text=data.get("text"),
                insight_short_id=data.get("insight_short_id"),
                clear_insight="insight_short_id" in data and not data["insight_short_id"],
                position=data.get("position"),
            )
        return Response(SpaceGoalSerializer(goal).data)

    @extend_schema(summary="Remove a goal", responses={204: None})
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            spaces_facade.delete_goal(
                team_id=self.team_id, space_id=self.kwargs["parent_lookup_space_id"], goal_id=self.kwargs["goal_id"]
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignalSpaceScoutViewSet(BaseSpaceViewSet):
    serializer_class = SpaceSerializer
    pagination_class = None
    lookup_url_kwarg = "scout_id"
    path_parameters = {
        "space_id": SPACE_ID,
        "scout_id": PathParameter(type=UUID, description="Identifier of the scout."),
    }

    @validated_request(
        request_serializer=SpaceScoutsAddSerializer,
        responses={200: SpaceSerializer},
        summary="Put scouts in a space",
        description=(
            "Put scouts in a space, so that they read its description, goals and context, and file their "
            "reports into it. A scout runs in one space. A scout that is in another space moves here."
        ),
    )
    def create(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            space = spaces_facade.attach_scouts(
                team=self.team,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                scout_ids=request.validated_data["scout_ids"],
            )
        return Response(SpaceSerializer(space).data)

    @extend_schema(
        summary="Take a scout out of a space",
        description="Take a scout out of a space. The scout keeps running project-wide.",
        responses={204: None},
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            spaces_facade.detach_scout(
                team_id=self.team_id, space_id=self.kwargs["parent_lookup_space_id"], scout_id=self.kwargs["scout_id"]
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignalSpaceSpecViewSet(BaseSpaceViewSet):
    serializer_class = SpaceSpecSerializer
    lookup_url_kwarg = "spec_id"
    path_parameters = {
        "space_id": SPACE_ID,
        "spec_id": PathParameter(type=UUID, description="Identifier of the spec."),
    }

    @validated_request(
        query_serializer=SpaceSpecListQuerySerializer,
        responses={200: SpaceSpecSerializer},
        summary="List a space's specs",
        description=(
            "List a space's specs without their bodies, newest first. A spec describes something to build, "
            "and cites the reports that are the evidence for it."
        ),
    )
    def list(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        state = request.validated_query_data.get("state")

        def fetch(page: PageRequest) -> Page[Spec]:
            return spaces_facade.list_specs(
                team_id=self.team_id,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                page=page,
                state=state,
            )

        with space_errors():
            return facade_page_response(self, fetch, SpaceSpecSerializer)

    @validated_request(
        request_serializer=SpaceSpecCreateSerializer,
        responses={201: SpaceSpecSerializer},
        summary="Write a spec",
        description="Create a spec in a space as a draft. Its body is a markdown notebook in the collection.",
    )
    def create(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        with space_errors():
            spec = spaces_facade.create_spec(
                team_id=self.team_id,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                title=data["title"],
                body_markdown=data["body_markdown"],
                evidence_report_ids=data.get("evidence_report_ids", []),
                owner_id=data.get("owner_id"),
            )
        return Response(SpaceSpecSerializer(spec).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Get a spec",
        description="Read one spec with its body, as markdown.",
        responses={200: SpaceSpecDetailSerializer},
    )
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            spec = spaces_facade.get_spec(
                team_id=self.team_id,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                spec_id=self.kwargs["spec_id"],
            )
        return Response(SpaceSpecDetailSerializer(spec).data)

    @validated_request(
        request_serializer=SpaceSpecUpdateSerializer,
        responses={
            200: SpaceSpecSerializer,
            409: OpenApiResponse(
                response=SpaceConflictErrorSerializer,
                description="The body changed after `base_version`. Code `spec_conflict`.",
            ),
        },
        summary="Change a spec",
        description=(
            "Change a spec's title, body, state, evidence or owner. A body write needs the body version you "
            "read. A state change must be one of the allowed moves."
        ),
    )
    def partial_update(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            spec = spaces_facade.update_spec(
                team_id=self.team_id,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                spec_id=self.kwargs["spec_id"],
                changes=spec_changes(request.validated_data),
            )
        return Response(SpaceSpecSerializer(spec).data)

    @extend_schema(
        summary="Delete a spec",
        description="Delete a spec and the notebook that holds its body.",
        responses={204: None},
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        with space_errors():
            spaces_facade.delete_spec(
                team_id=self.team_id,
                user=self._user(),
                space_id=self.kwargs["parent_lookup_space_id"],
                spec_id=self.kwargs["spec_id"],
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
