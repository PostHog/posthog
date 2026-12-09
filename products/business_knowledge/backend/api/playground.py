from functools import cached_property
from typing import Any, cast

from django.db.models import QuerySet

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import DefaultLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import ErrorResponseSerializer
from posthog.models.user import User
from posthog.permissions import APIScopePermission
from posthog.rate_limit import BurstRateThrottle, SustainedRateThrottle

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.tasks.backend.facade import api as tasks_facade

from ..constants import MAX_OPEN_RUNS_PER_OWNER
from ..models import PlaygroundChat
from ..playground import (
    ask_playground_chat,
    create_playground_chat,
    serialize_playground_chat,
    serialize_playground_chat_list,
)
from ..sandbox import SandboxRunInProgress, SandboxRunLimitReached
from .sandbox import SandboxConflict
from .serializers import PlaygroundChatListSerializer, PlaygroundChatSerializer, SandboxQuestionSerializer
from .settings import CanonicalTeamTokenPermission


class PlaygroundChatPagination(DefaultLimitOffsetPagination):
    default_limit = 100
    max_limit = 100


class BusinessKnowledgePlaygroundChatViewSet(
    TeamAndOrgViewSetMixin,
    mixins.DestroyModelMixin,
    GenericViewSet,
):
    scope_object = "business_knowledge"
    requires_resource_level_access = True
    queryset = PlaygroundChat.objects.unscoped()
    serializer_class = PlaygroundChatSerializer
    pagination_class = PlaygroundChatPagination
    permission_classes = [
        IsAuthenticated,
        APIScopePermission,
        CanonicalTeamTokenPermission,
    ]
    throttle_classes = [BurstRateThrottle, SustainedRateThrottle]
    http_method_names = ["get", "post", "delete", "head", "options"]

    @cached_property
    def user_access_control(self) -> UserAccessControl:
        team = self.team.parent_team or self.team
        return UserAccessControl(user=cast(User, self.request.user), team=team, organization_id=self.organization_id)

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        if self.action in ("list", "retrieve"):
            return ["business_knowledge:read"]
        # Asking starts a billable sandbox run, so it needs write like the other mutations.
        if self.action in ("create", "destroy", "ask"):
            return ["business_knowledge:write"]
        return None

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(
            team_id=self.team_id,
            created_by_id=cast(User, self.request.user).id,
        ).order_by("-created_at")

    @extend_schema(
        responses={200: PlaygroundChatListSerializer(many=True)},
        summary="List business knowledge playground chats",
        description="Chats started by the current user in this project.",
    )
    def list(self, request: Request, **kwargs: Any) -> Response:
        # A refused first question leaves an untitled chat behind.
        page = self.paginate_queryset(self.get_queryset().exclude(title="").order_by("-updated_at", "-id"))
        chats = serialize_playground_chat_list(
            page or [],
            team_id=self.team_id,
            user_id=cast(User, request.user).id,
        )
        return self.get_paginated_response(PlaygroundChatListSerializer(chats, many=True).data)

    @extend_schema(
        request=None,
        responses={201: OpenApiResponse(response=PlaygroundChatSerializer, description="Empty playground chat.")},
        summary="Create a business knowledge playground chat",
        description="Create an empty chat. The first question sets the title.",
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        user = cast(User, request.user)
        chat = create_playground_chat(team=self.team, user=user)
        return Response(
            PlaygroundChatSerializer(serialize_playground_chat(chat=chat, user_id=user.id)).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={
            200: OpenApiResponse(response=PlaygroundChatSerializer, description="Playground chat with turns."),
            404: OpenApiResponse(description="No playground chat with this id for the current user."),
        },
        summary="Get a business knowledge playground chat",
        description="Reload a chat and its turns. Each turn's answer comes from its sandbox run. A chat started before AI data processing was turned off can still be read.",
    )
    def retrieve(self, request: Request, **kwargs: Any) -> Response:
        chat = self.get_object()
        return Response(
            PlaygroundChatSerializer(serialize_playground_chat(chat=chat, user_id=cast(User, request.user).id)).data
        )

    @extend_schema(
        responses={204: OpenApiResponse(description="Chat deleted.")},
        summary="Delete a business knowledge playground chat",
        description="Deletes the chat and its turns. Does not cancel a running sandbox agent.",
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return super().destroy(request, *args, **kwargs)

    @extend_schema(
        request=SandboxQuestionSerializer,
        responses={
            201: OpenApiResponse(response=PlaygroundChatSerializer, description="Chat with the new turn."),
            400: OpenApiResponse(response=ErrorResponseSerializer, description="This run history cannot be resumed."),
            403: OpenApiResponse(description="AI data processing is not approved for this organization."),
            409: OpenApiResponse(
                description=f"This chat already has an answer that has not finished, or this person already has {MAX_OPEN_RUNS_PER_OWNER} answers running."
            ),
            503: OpenApiResponse(
                response=ErrorResponseSerializer, description="Run history is temporarily unavailable."
            ),
        },
        summary="Ask a question in a playground chat",
        description=f"Append a turn and start a sandbox run. A second question in the same chat while its answer is still open returns 409. Other chats can run at the same time, up to {MAX_OPEN_RUNS_PER_OWNER} open answers per person.",
    )
    @validated_request(
        request_serializer=SandboxQuestionSerializer,
        responses={201: OpenApiResponse(response=PlaygroundChatSerializer)},
    )
    @action(detail=True, methods=["post"], url_path="ask")
    def ask(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        if self.team.organization.is_ai_data_processing_approved is not True:
            raise PermissionDenied("Enable AI data processing before asking another question.")
        chat = self.get_object()
        try:
            payload = ask_playground_chat(
                chat=chat,
                team=self.team,
                user_id=cast(User, request.user).id,
                question=request.validated_data["question"],
            )
        except SandboxRunLimitReached:
            raise SandboxConflict(
                f"You have {MAX_OPEN_RUNS_PER_OWNER} answers running. Wait for one to finish before you ask another question."
            )
        except SandboxRunInProgress:
            raise SandboxConflict()
        except tasks_facade.TaskDoneError as error:
            raise SandboxConflict(str(error))
        except tasks_facade.TaskGitHubApiResumeError as error:
            return Response(ErrorResponseSerializer({"error": str(error)}).data, status=status.HTTP_400_BAD_REQUEST)
        except tasks_facade.GitHubApiResumeUnavailable as error:
            return Response(
                ErrorResponseSerializer({"error": str(error)}).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )
        return Response(PlaygroundChatSerializer(payload).data, status=status.HTTP_201_CREATED)
