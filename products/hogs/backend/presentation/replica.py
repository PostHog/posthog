from typing import Any
from uuid import UUID, uuid4

from django.http import HttpResponse

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import BaseParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework_dataclasses.serializers import DataclassSerializer

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.search import ENTITY_MAP, search_entities
from posthog.oauth_provenance import is_sandbox_oauth_request

from products.hogs.backend.facade import api
from products.hogs.backend.facade.contracts import (
    RoutineDetails,
    ServerSearch,
    SourceCandidate,
    SourceProvider,
    SourceServer,
)
from products.hogs.backend.presentation.scout_access import show_scouts


class FileParser(BaseParser):
    media_type = "application/octet-stream"

    def parse(self, stream: Any, media_type: str | None = None, parser_context: dict | None = None) -> dict:
        limit = 16 * 1024 * 1024
        contents = stream.read(limit + 1)
        if len(contents) > limit:
            raise serializers.ValidationError("Files must be at most 16 MiB.")
        return {"contents": contents}


class HealthSerializer(serializers.Serializer):
    owner_id = serializers.UUIDField()
    version = serializers.CharField(default="1")
    cursor = serializers.IntegerField()
    posthog = serializers.BooleanField(default=True)


class ConnectionsSerializer(serializers.Serializer):
    connections = serializers.ListField(child=serializers.DictField())


class RoutineDetailsSerializer(DataclassSerializer):
    runs = serializers.ListField(read_only=True, default=list)

    class Meta:
        dataclass = RoutineDetails


class EnvelopeSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    topic = serializers.UUIDField()
    command = serializers.DictField()
    steer = serializers.BooleanField(
        required=False,
        default=False,
        help_text="For a Chat command sent while the Hog is answering: deliver it to the running reply now instead of waiting for the reply to finish.",
    )


class TaskMessageSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=32000)
    model = serializers.CharField(max_length=255, required=False, allow_null=True)


SOURCE_SEARCH_LIMIT = 40


class SourceCandidateSerializer(DataclassSerializer):
    class Meta:
        dataclass = SourceCandidate


class SourceProviderSerializer(DataclassSerializer):
    class Meta:
        dataclass = SourceProvider


class SourceServerSerializer(DataclassSerializer):
    class Meta:
        dataclass = SourceServer


class ServerSearchSerializer(DataclassSerializer):
    class Meta:
        dataclass = ServerSearch


@extend_schema(exclude=True)
class ReplicaViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    protocol_name = "hogs"
    scope_object = "hogs"
    scope_object_read_actions = ["file_contents", "topic_models"]
    scope_object_write_actions = ["upload_file", "choose_model"]
    permission_classes = [IsAuthenticated]
    path_parameters = {"topic_id": UUID, "view_id": UUID, "item_id": UUID}
    records_have_object_access_rules = False

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if is_sandbox_oauth_request(request):
            raise PermissionDenied("Use the topic tools for this task.")

    @action(detail=False, methods=["get"], required_scopes=["hogs:read"])
    def health(self, request: Request, **kwargs: Any) -> Response:
        return Response(
            HealthSerializer({"owner_id": request.user.uuid, "cursor": api.cursor(self.team_id, request.user.pk)}).data
        )

    @action(detail=False, methods=["post"], required_scopes=["hogs:write", "task:write"])
    def commands(self, request: Request, **kwargs: Any) -> Response:
        envelopes = EnvelopeSerializer(data=request.data.get("commands"), many=True, max_length=64)
        envelopes.is_valid(raise_exception=True)
        results = []
        for envelope in envelopes.validated_data:
            try:
                result = api.command(
                    self.team_id,
                    request.user.pk,
                    envelope["id"],
                    envelope["topic"],
                    envelope["command"],
                    steer=envelope["steer"],
                )
            except serializers.ValidationError as error:
                result = {"status": "rejected", "id": envelope["id"], "reason": str(error.detail)}
            results.append(result)
        return Response({"results": results})

    @action(detail=False, methods=["get"], required_scopes=["hogs:read"])
    def changes(self, request: Request, **kwargs: Any) -> Response:
        cursor = serializers.IntegerField(min_value=0, max_value=2**63 - 1).run_validation(
            request.query_params.get("cursor", 0)
        )
        return Response(api.changes(self.team_id, request.user.pk, cursor, include_scouts=show_scouts(self)))

    @action(
        detail=False, methods=["get"], url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})", required_scopes=["hogs:read"]
    )
    def topic_snapshot(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.topic_snapshot(self.team_id, request.user.pk, topic_id, include_scouts=show_scouts(self)))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/tasks/(?P<item_id>[0-9a-fA-F-]{36})/conversation",
        required_scopes=["hogs:read", "task:read"],
    )
    def task_conversation(self, request: Request, topic_id: UUID, item_id: UUID, **kwargs: Any) -> Response:
        return Response(api.task_conversation(self.team_id, request.user.pk, topic_id, item_id))

    @action(
        detail=False,
        methods=["post"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/tasks/(?P<item_id>[0-9a-fA-F-]{36})/messages",
        required_scopes=["hogs:write", "task:write"],
    )
    def task_messages(self, request: Request, topic_id: UUID, item_id: UUID, **kwargs: Any) -> HttpResponse:
        message = TaskMessageSerializer(data=request.data)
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

    @action(detail=False, methods=["get"], required_scopes=["hogs:read"])
    def connections(self, request: Request, **kwargs: Any) -> Response:
        return Response(ConnectionsSerializer({"connections": [self._connection()]}).data)

    def _connection(self) -> dict[str, Any]:
        return {
            "id": "posthog",
            "kind": "posthog",
            "label": "PostHog",
            "account": self.team.name,
            "health": "ok",
            "summary": "Signed in to PostHog",
            "grants": api.grants(self.team_id, self.request.user.pk),
        }

    @action(
        detail=False,
        methods=["put"],
        url_path=r"connections/posthog/topics/(?P<topic_id>[0-9a-fA-F-]{36})",
        required_scopes=["hogs:write"],
    )
    def grant(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        api.topic_snapshot(self.team_id, request.user.pk, topic_id)
        return Response(self._connection())

    @action(detail=False, methods=["get"], required_scopes=["hogs:read"])
    def views(self, request: Request, **kwargs: Any) -> Response:
        return Response(api.views(self.team_id, request.user.pk))

    @action(detail=False, methods=["post"], url_path="views/commands", required_scopes=["hogs:write", "task:write"])
    def view_commands(self, request: Request, **kwargs: Any) -> Response:
        view_id = serializers.UUIDField().run_validation(request.data.get("view"))
        cmd_id = serializers.UUIDField().run_validation(request.data.get("id"))
        return Response(api.edit_view(self.team_id, request.user.pk, view_id, cmd_id, request.data))

    @action(detail=False, methods=["post"], url_path="deletions/ack", required_scopes=["hogs:write"])
    def ack(self, request: Request, **kwargs: Any) -> HttpResponse:
        replica = serializers.UUIDField().run_validation(request.data.get("replica"))
        topics = serializers.DictField(child=serializers.IntegerField(min_value=1)).run_validation(
            request.data.get("topics")
        )
        api.acknowledge(
            self.team_id,
            request.user.pk,
            replica,
            {serializers.UUIDField().run_validation(k): v for k, v in topics.items()},
        )
        return HttpResponse("null", content_type="application/json")

    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/files",
        required_scopes=["hogs:read"],
    )
    def file_list(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.files(self.team_id, request.user.pk, topic_id))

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
            headers={f"x-{self.protocol_name}-revision": str(file.revision)},
        )

    @file_contents.mapping.put
    def upload_file(self, request: Request, topic_id: UUID, path: str, **kwargs: Any) -> HttpResponse:
        if not path or len(path.encode()) > 1024 or any(part in ("", ".", "..") for part in path.split("/")):
            raise serializers.ValidationError("Invalid file path.")
        key = serializers.UUIDField().run_validation(request.headers.get("Idempotency-Key", uuid4()))
        base = request.headers.get(f"x-{self.protocol_name}-base-revision")
        base = serializers.IntegerField(min_value=0).run_validation(base) if base is not None else None
        file = api.upload(self.team_id, request.user.pk, topic_id, path, request.data["contents"], key, base)
        response = HttpResponse(
            bytes(file.contents),
            content_type="application/octet-stream",
            headers={f"x-{self.protocol_name}-revision": str(file.revision)},
        )
        if file.competing_with is not None:
            response[f"x-{self.protocol_name}-conflict-head"] = str(file.competing_with)
        return response

    @action(
        detail=False,
        methods=["put"],
        parser_classes=[FileParser],
        url_path=r"views/(?P<view_id>[0-9a-fA-F-]{36})/files/(?P<name>[^/]+?)",
        required_scopes=["hogs:write"],
    )
    def upload_view_file(self, request: Request, view_id: UUID, name: str, **kwargs: Any) -> Response:
        api.stage_view_file(self.team_id, request.user.pk, view_id, name, request.data.get("contents", b""))
        return Response(status=204)

    @action(detail=False, methods=["get"], url_path="views/models", required_scopes=["hogs:read", "task:read"])
    def view_models(self, request: Request, **kwargs: Any) -> Response:
        return Response(
            api.chat_models(self.team_id, request.user.pk, None, False, None, None, protocol_name=self.protocol_name)
        )

    @action(detail=False, methods=["get"], url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/models")
    def topic_models(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(
            api.chat_models(
                self.team_id, request.user.pk, topic_id, False, None, None, protocol_name=self.protocol_name
            )
        )

    @topic_models.mapping.put
    def choose_model(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        field = serializers.CharField(max_length=255, allow_null=True)
        model = field.run_validation(request.data.get("model"))
        billing = field.run_validation(request.data.get("billing"))
        effort = field.run_validation(request.data.get("effort"))
        return Response(
            api.chat_models(
                self.team_id,
                request.user.pk,
                topic_id,
                True,
                model,
                billing,
                effort,
                protocol_name=self.protocol_name,
            )
        )

    @action(
        detail=False,
        methods=["post"],
        url_path=r"views/(?P<view_id>[0-9a-fA-F-]{36})/sources",
        required_scopes=["hogs:read"],
    )
    def view_source(self, request: Request, view_id: UUID, **kwargs: Any) -> Response:
        if request.data.get("source") != "topics":
            raise serializers.ValidationError("Expected a topic source.")
        args = serializers.DictField().run_validation(request.data.get("arguments"))
        topic_id = serializers.UUIDField().run_validation(args.get("topic"))
        tool = serializers.CharField().run_validation(request.data.get("tool"))
        return Response(api.view_source(self.team_id, request.user.pk, view_id, topic_id, tool, args.get("path")))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"routines/(?P<topic_id>[0-9a-fA-F-]{36})/(?P<routine>[^/]+)",
        required_scopes=["hogs:read"],
    )
    def routine_details(self, request: Request, topic_id: UUID, routine: str, **kwargs: Any) -> Response:
        details = api.routine_details(
            team_id=self.team_id, owner_id=request.user.pk, topic_id=topic_id, routine=routine
        )
        return Response(RoutineDetailsSerializer(details).data)

    @routine_details.mapping.put
    def routine_enable(self, request: Request, topic_id: UUID, routine: str, **kwargs: Any) -> Response:
        raise serializers.ValidationError(
            "Ask the topic chat to turn this routine on. It checks the delivery setup first."
        )

    @action(detail=False, methods=["get"], url_path="sources/posthog", required_scopes=["hogs:read", "insight:read"])
    def posthog_sources(self, request: Request, **kwargs: Any) -> Response:
        query = serializers.CharField(max_length=200, allow_blank=True).run_validation(
            request.query_params.get("q", "")
        )
        kinds = [kind for kind in request.query_params.get("kinds", "").split(",") if kind]
        if not query.strip() and not kinds:
            return Response([])
        results, _, _ = search_entities(
            set(api.posthog_search_entities(kinds)),
            query.strip() or None,
            self.team.project_id,
            self,
            ENTITY_MAP,
            limit=SOURCE_SEARCH_LIMIT,
            include_counts=False,
        )
        return Response(SourceCandidateSerializer(api.posthog_candidates(results), many=True).data)

    @action(detail=False, methods=["get"], url_path="sources/providers", required_scopes=["hogs:read", "project:read"])
    def source_providers(self, request: Request, **kwargs: Any) -> Response:
        return Response(SourceProviderSerializer(api.source_providers(self.team_id), many=True).data)

    @action(detail=False, methods=["get"], url_path="sources/servers", required_scopes=["hogs:read", "project:read"])
    def source_servers(self, request: Request, **kwargs: Any) -> Response:
        return Response(SourceServerSerializer(api.source_servers(self.team_id, request.user.pk), many=True).data)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"sources/servers/(?P<host>[a-z0-9.-]{1,253})",
        required_scopes=["hogs:read", "project:read"],
    )
    def server_sources(self, request: Request, host: str, **kwargs: Any) -> Response:
        query = serializers.CharField(max_length=200, allow_blank=True).run_validation(
            request.query_params.get("q", "")
        )
        return Response(ServerSearchSerializer(api.search_server(self.team_id, request.user.pk, host, query)).data)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"sources/providers/(?P<integration_id>[0-9]+)",
        required_scopes=["hogs:read", "project:read"],
    )
    def provider_sources(self, request: Request, integration_id: str, **kwargs: Any) -> Response:
        candidates = api.provider_candidates(self.team_id, int(integration_id))
        return Response(SourceCandidateSerializer(candidates, many=True).data)

    @action(
        detail=False,
        methods=["get"],
        url_path=r"topics/(?P<topic_id>[0-9a-fA-F-]{36})/artifacts",
        required_scopes=["hogs:read"],
    )
    def topic_artifacts(self, request: Request, topic_id: UUID, **kwargs: Any) -> Response:
        return Response(api.topic_artifacts(self.team_id, request.user.pk, topic_id))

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
        return HttpResponse(data, content_type=content_type)


class LegacyReplicaViewSet(ReplicaViewSet):
    protocol_name = "meep"
    hide_api_docs = True
