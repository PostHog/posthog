from typing import Any
from uuid import UUID, uuid4

from django.http import HttpResponse

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import BaseParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.search import ENTITY_MAP, search_entities
from posthog.oauth_provenance import is_sandbox_oauth_request
from posthog.permissions import scopes_caller_lacks

from products.hogs.backend.facade import api
from products.hogs.backend.facade.contracts import CommandOutcome
from products.hogs.backend.presentation.replica_serializers import (
    HogArtifactSerializer,
    HogBudgetSerializer,
    HogChangesQuerySerializer,
    HogChangesSerializer,
    HogChatModelChoiceSerializer,
    HogChatModelsSerializer,
    HogCommandsRequestSerializer,
    HogCommandsResponseSerializer,
    HogGoalCheckSerializer,
    HogPostHogSourceQuerySerializer,
    HogSnapshotSerializer,
    HogSourceSearchQuerySerializer,
    HogStopSerializer,
    HogTaskConversationSerializer,
    HogTaskMessageSerializer,
    RoutineDetailsSerializer,
    ServerSearchSerializer,
    SourceCandidateSerializer,
    SourceProviderSerializer,
    SourceServerSerializer,
)
from products.hogs.backend.presentation.scout_access import canonical_scout_access, show_scouts


class FileParser(BaseParser):
    media_type = "application/octet-stream"

    def parse(self, stream: Any, media_type: str | None = None, parser_context: dict | None = None) -> dict:
        limit = 16 * 1024 * 1024
        contents = stream.read(limit + 1)
        if len(contents) > limit:
            raise serializers.ValidationError("Files must be at most 16 MiB.")
        return {"contents": contents}


SOURCE_SEARCH_LIMIT = 40


_NOT_FOUND = OpenApiResponse(description="The Hog, task or file does not exist for this person.")
_BINARY = OpenApiResponse(
    response=OpenApiTypes.BINARY,
    description="File contents. The x-hogs-revision header holds the revision; x-hogs-conflict-head names a competing revision.",
)
_FILE_PATH = OpenApiParameter("path", OpenApiTypes.STR, OpenApiParameter.PATH, description="File path in the Hog.")


class ReplicaViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "hogs"
    scope_object_read_actions = ["file_contents", "topic_models"]
    scope_object_write_actions = ["upload_file", "choose_model", "check_goals"]
    permission_classes = [IsAuthenticated]
    pagination_class = None
    path_parameters = {"topic_id": UUID, "item_id": UUID, "thread_id": UUID}
    records_have_object_access_rules = False

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if is_sandbox_oauth_request(request):
            raise PermissionDenied("Use the topic tools for this task.")

    @validated_request(
        operation_id="hogs_v1_commands",
        request_serializer=HogCommandsRequestSerializer,
        responses={
            200: OpenApiResponse(response=HogCommandsResponseSerializer, description="One receipt per command.")
        },
        summary="Apply Hog commands",
        description="Apply up to 64 commands in order. Reuse a command ID to retry it; an applied ID is not applied twice.",
    )
    @action(detail=False, methods=["post"], required_scopes=["hogs:write", "task:write"])
    def commands(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        results = []
        for envelope in request.validated_data["commands"]:
            command = envelope["command"]
            if command.get("kind") in ("AddGoal", "SetGoalInsight") and scopes_caller_lacks(request, ["insight:read"]):
                results.append(
                    CommandOutcome(
                        status="rejected", id=envelope["id"], reason="You need permission to read the insight."
                    )
                )
                continue
            setup_request = None
            if (
                command.get("kind") == "ApproveSetup"
                and not scopes_caller_lacks(request, ["signal_scout:write", "llm_skill:write"])
                and canonical_scout_access(self)
            ):
                setup_request = request
            results.append(
                api.command(
                    self.team_id,
                    request.user.pk,
                    envelope["id"],
                    envelope["topic"],
                    command,
                    steer=envelope["steer"],
                    setup_request=setup_request,
                )
            )
        return Response(HogCommandsResponseSerializer({"results": results}).data)

    @validated_request(
        operation_id="hogs_v1_changes",
        query_serializer=HogChangesQuerySerializer,
        responses={200: OpenApiResponse(response=HogChangesSerializer, description="Hogs that changed.")},
        summary="List Hog changes",
        description="Return the Hogs that changed after the cursor. Repeat with the returned cursor while more is true.",
    )
    @action(detail=False, methods=["get"], required_scopes=["hogs:read"])
    def changes(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        query = request.validated_query_data
        page = api.changes(
            self.team_id,
            request.user.pk,
            query["cursor"],
            include_scouts=show_scouts(self),
            compact=query["compact"],
        )
        return Response({"topics": page.topics, "cursor": page.cursor, "more": page.more})

    @validated_request(
        operation_id="hogs_v1_topic",
        responses={
            200: OpenApiResponse(response=HogSnapshotSerializer, description="The Hog at its latest revision."),
            404: _NOT_FOUND,
        },
        summary="Get a Hog",
    )
    @action(
        detail=False, methods=["get"], url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})", required_scopes=["hogs:read"]
    )
    def topic_snapshot(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.topic_snapshot(self.team_id, request.user.pk, topic_id, include_scouts=show_scouts(self)))

    @extend_schema(operation_id="hogs_v1_topic_budget", responses={200: HogBudgetSerializer, 404: _NOT_FOUND})
    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/budget",
        required_scopes=["hogs:read"],
    )
    def topic_budget(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(HogBudgetSerializer(api.topic_budget(self.team_id, request.user.pk, topic_id)).data)

    @extend_schema(
        operation_id="hogs_v1_check_goals",
        request=None,
        responses={
            200: HogGoalCheckSerializer,
            404: _NOT_FOUND,
            429: OpenApiResponse(description="This Hog was checked in the last ten minutes."),
        },
        summary="Check Hog goals",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/goals/check",
        required_scopes=["hogs:write", "insight:read", "task:write"],
    )
    def check_goals(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        result = api.check_goals(self.team_id, request.user.pk, topic_id)
        return Response(HogGoalCheckSerializer(result).data)

    @validated_request(
        operation_id="hogs_v1_task_conversation",
        responses={
            200: OpenApiResponse(response=HogTaskConversationSerializer, description="Runs of the task or reply."),
            404: _NOT_FOUND,
        },
        summary="Get the runs of a task or chat reply",
        description="item_id is a task ID, or the ID of a chat thread for its reply runs.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/tasks/(?P<item_id>[0-9a-fA-F-]{36})/conversation",
        required_scopes=["hogs:read", "task:read"],
    )
    def task_conversation(self, request: Request, topic_id: UUID, item_id: UUID, **kwargs: Any) -> Response:
        return Response(api.task_conversation(self.team_id, request.user.pk, topic_id, item_id))

    @extend_schema(
        operation_id="hogs_v1_task_message",
        request=HogTaskMessageSerializer,
        responses={
            200: OpenApiResponse(description="The message was delivered or a new run started."),
            404: _NOT_FOUND,
        },
        summary="Send a follow-up to a task",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/tasks/(?P<item_id>[0-9a-fA-F-]{36})/messages",
        required_scopes=["hogs:write", "task:write"],
    )
    def task_messages(self, request: Request, topic_id: UUID, item_id: UUID, **kwargs: Any) -> HttpResponse:
        message = HogTaskMessageSerializer(data=request.data)
        message.is_valid(raise_exception=True)
        api.send_task_message(
            self.team_id,
            request.user.pk,
            topic_id,
            item_id,
            message.validated_data["text"],
            message.validated_data.get("model"),
        )
        return HttpResponse("null", content_type="application/json")

    @validated_request(
        operation_id="hogs_v1_stop_thread",
        request_serializer=None,
        responses={
            200: OpenApiResponse(response=HogStopSerializer, description="Stop request result."),
            404: _NOT_FOUND,
        },
        summary="Stop a chat reply",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/threads/(?P<thread_id>[0-9a-fA-F-]{36})/stop",
        required_scopes=["hogs:write", "task:write"],
    )
    def stop_thread(self, request: Request, topic_id: UUID, thread_id: UUID, **kwargs: Any) -> Response:
        return Response(api.stop_chat(self.team_id, request.user.pk, topic_id, thread_id))

    @extend_schema(
        operation_id="hogs_v1_files",
        responses={
            200: OpenApiResponse(
                response={"type": "array", "items": {"type": "string", "description": "File path."}},
                description="Paths of the current files, sorted.",
            ),
            404: _NOT_FOUND,
        },
        summary="List Hog files",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/files",
        required_scopes=["hogs:read"],
    )
    def file_list(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.files(self.team_id, request.user.pk, topic_id))

    @extend_schema(
        operation_id="hogs_v1_file_read",
        parameters=[
            _FILE_PATH,
            OpenApiParameter(
                "revision",
                OpenApiTypes.INT,
                OpenApiParameter.QUERY,
                description="Revision to read. Defaults to the current revision.",
            ),
        ],
        responses={(200, "application/octet-stream"): _BINARY, 404: _NOT_FOUND},
        summary="Read a Hog file",
    )
    @action(
        detail=False,
        methods=["get"],
        parser_classes=[FileParser],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/files/(?P<path>.+?)",
    )
    def file_contents(self, request: Request, topic_id: UUID, path: str, **kwargs: Any) -> HttpResponse:
        revision = (
            serializers.IntegerField(min_value=1).run_validation(request.query_params["revision"])
            if "revision" in request.query_params
            else None
        )
        file = api.read_file(self.team_id, request.user.pk, topic_id, path, revision)
        return HttpResponse(
            bytes(file.contents),
            content_type="application/octet-stream",
            headers={"x-hogs-revision": str(file.revision)},
        )

    @extend_schema(
        operation_id="hogs_v1_file_write",
        request={"application/octet-stream": OpenApiTypes.BINARY},
        parameters=[
            _FILE_PATH,
            OpenApiParameter(
                "Idempotency-Key",
                OpenApiTypes.UUID,
                OpenApiParameter.HEADER,
                description="Upload ID. Reuse it when you retry the same upload.",
            ),
            OpenApiParameter(
                "x-hogs-base-revision",
                OpenApiTypes.INT,
                OpenApiParameter.HEADER,
                description="Revision the new contents start from. A newer current revision makes a competing revision.",
            ),
        ],
        responses={(200, "application/octet-stream"): _BINARY, 404: _NOT_FOUND},
        summary="Write a Hog file",
        description="Write up to 16 MiB. The response holds the saved contents.",
    )
    @file_contents.mapping.put
    def upload_file(self, request: Request, topic_id: UUID, path: str, **kwargs: Any) -> HttpResponse:
        key = serializers.UUIDField().run_validation(request.headers.get("Idempotency-Key", uuid4()))
        base = request.headers.get("x-hogs-base-revision")
        base = serializers.IntegerField(min_value=0).run_validation(base) if base is not None else None
        file = api.upload(self.team_id, request.user.pk, topic_id, path, request.data["contents"], key, base)
        response = HttpResponse(
            bytes(file.contents),
            content_type="application/octet-stream",
            headers={"x-hogs-revision": str(file.revision)},
        )
        if file.competing_with is not None:
            response["x-hogs-conflict-head"] = str(file.competing_with)
        return response

    @validated_request(
        operation_id="hogs_v1_models",
        responses={
            200: OpenApiResponse(response=HogChatModelsSerializer, description="Models and the current choice."),
            404: _NOT_FOUND,
        },
        summary="List chat models",
    )
    @action(detail=False, methods=["get"], url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/models")
    def topic_models(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.chat_models(self.team_id, request.user.pk, topic_id, False, None, None))

    @validated_request(
        operation_id="hogs_v1_models_choose",
        request_serializer=HogChatModelChoiceSerializer,
        responses={
            200: OpenApiResponse(response=HogChatModelsSerializer, description="Models and the new choice."),
            404: _NOT_FOUND,
        },
        summary="Choose the chat model",
    )
    @topic_models.mapping.put
    def choose_model(self, request: ValidatedRequest, topic_id: UUID, **kwargs: Any) -> Response:
        choice = request.validated_data
        return Response(
            api.chat_models(
                self.team_id,
                request.user.pk,
                topic_id,
                True,
                choice["model"],
                choice["billing"],
                choice["effort"],
            )
        )

    @validated_request(
        operation_id="hogs_v1_routine",
        responses={
            200: OpenApiResponse(response=RoutineDetailsSerializer, description="Workflow state of the routine."),
            404: _NOT_FOUND,
        },
        summary="Get routine details",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"routines/(?P<topic_id>[0-9a-fA-F-]{36})/(?P<routine>[^/]+)",
        required_scopes=["hogs:read"],
    )
    def routine_details(self, request: Request, topic_id: UUID, routine: str, **kwargs: Any) -> Response:
        details = api.routine_details(
            team_id=self.team_id,
            owner_id=request.user.pk,
            topic_id=topic_id,
            routine=routine,
            enable_results=not scopes_caller_lacks(request, ["hog_flow:write"]),
        )
        return Response(RoutineDetailsSerializer(details).data)

    @validated_request(
        operation_id="hogs_v1_sources_posthog",
        query_serializer=HogPostHogSourceQuerySerializer,
        responses={200: OpenApiResponse(response=SourceCandidateSerializer(many=True), description="Matches.")},
        summary="Search PostHog sources",
        description="Search dashboards, insights and other PostHog entities. Returns nothing without a query or kinds.",
    )
    @action(detail=False, methods=["get"], url_path="sources/posthog", required_scopes=["hogs:read", "insight:read"])
    def posthog_sources(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        query = request.validated_query_data["q"]
        kinds = [kind for kind in request.validated_query_data["kinds"].split(",") if kind]
        if not query.strip() and not kinds:
            return Response([])
        entities = {
            entity
            for entity in api.posthog_search_entities(kinds)
            if not scopes_caller_lacks(request, [f"{entity}:read"])
        }
        if not entities:
            return Response([])
        results, _, _ = search_entities(
            entities,
            query.strip() or None,
            self.team.project_id,
            self,
            {
                **ENTITY_MAP,
                "insight": {
                    **ENTITY_MAP["insight"],
                    "filters": {"saved": True, "deleted": False},
                    "extra_fields": ["name", "derived_name"],
                },
            },
            limit=SOURCE_SEARCH_LIMIT,
            include_counts=False,
        )
        return Response(SourceCandidateSerializer(api.posthog_candidates(results), many=True).data)

    @validated_request(
        operation_id="hogs_v1_sources_providers",
        responses={200: OpenApiResponse(response=SourceProviderSerializer(many=True), description="Integrations.")},
        summary="List source integrations",
    )
    @action(detail=False, methods=["get"], url_path="sources/providers", required_scopes=["hogs:read", "project:read"])
    def source_providers(self, request: Request, **kwargs: Any) -> Response:
        return Response(SourceProviderSerializer(api.source_providers(self.team_id), many=True).data)

    @validated_request(
        operation_id="hogs_v1_sources_servers",
        responses={200: OpenApiResponse(response=SourceServerSerializer(many=True), description="Connected apps.")},
        summary="List connected apps",
    )
    @action(detail=False, methods=["get"], url_path="sources/servers", required_scopes=["hogs:read", "project:read"])
    def source_servers(self, request: Request, **kwargs: Any) -> Response:
        return Response(SourceServerSerializer(api.source_servers(self.team_id, request.user.pk), many=True).data)

    @validated_request(
        operation_id="hogs_v1_sources_server_search",
        query_serializer=HogSourceSearchQuerySerializer,
        responses={200: OpenApiResponse(response=ServerSearchSerializer, description="Search result.")},
        summary="Search a connected app",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"sources/servers/(?P<host>[a-z0-9.-]{1,253})",
        required_scopes=["hogs:read", "project:read"],
    )
    def server_sources(self, request: ValidatedRequest, host: str, **kwargs: Any) -> Response:
        query = request.validated_query_data["q"]
        return Response(ServerSearchSerializer(api.search_server(self.team_id, request.user.pk, host, query)).data)

    @validated_request(
        operation_id="hogs_v1_sources_provider",
        responses={200: OpenApiResponse(response=SourceCandidateSerializer(many=True), description="Sources.")},
        summary="List the sources of an integration",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"sources/providers/(?P<integration_id>[0-9]+)",
        required_scopes=["hogs:read", "project:read"],
    )
    def provider_sources(self, request: Request, integration_id: str, **kwargs: Any) -> Response:
        candidates = api.provider_candidates(self.team_id, int(integration_id))
        return Response(SourceCandidateSerializer(candidates, many=True).data)

    @validated_request(
        operation_id="hogs_v1_artifacts",
        responses={
            200: OpenApiResponse(response=HogArtifactSerializer(many=True), description="Files from task runs."),
            404: _NOT_FOUND,
        },
        summary="List task files",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/artifacts",
        required_scopes=["hogs:read"],
    )
    def topic_artifacts(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.topic_artifacts(self.team_id, request.user.pk, topic_id))

    @extend_schema(
        operation_id="hogs_v1_artifact_read",
        responses={
            (200, "*/*"): OpenApiResponse(response=OpenApiTypes.BINARY, description="File contents."),
            404: _NOT_FOUND,
            413: OpenApiResponse(description="The file is larger than 5 MiB."),
        },
        summary="Download a task file",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=(
            r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/artifacts/(?P<item_id>[0-9a-fA-F-]{36})"
            r"/(?P<run_id>[0-9a-fA-F-]{36})/(?P<artifact_id>[0-9a-fA-F]+)"
        ),
        required_scopes=["hogs:read"],
    )
    def topic_artifact(
        self, request: Request, topic_id: UUID, item_id: UUID, run_id: UUID, artifact_id: str, **kwargs: Any
    ) -> HttpResponse:
        limit = 5 * 1024 * 1024
        found = api.read_topic_artifact(self.team_id, request.user.pk, topic_id, item_id, run_id, artifact_id, limit)
        if found is None:
            return HttpResponse(status=413)
        data, content_type = found
        return HttpResponse(data, content_type=content_type, headers={"Content-Disposition": "attachment"})
