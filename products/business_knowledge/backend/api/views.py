"""DRF views for business_knowledge."""

from typing import Any, cast
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import QuerySet

import structlog
import posthoganalytics
from asgiref.sync import async_to_sync
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle

from posthog.api.pagination import BoundedLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import ProjectSecretAPIKeyAuthentication
from posthog.event_usage import groups
from posthog.models.user import User
from posthog.permissions import APIScopePermission, get_authenticator_client, request_subject
from posthog.rate_limit import BurstRateThrottle, SustainedRateThrottle
from posthog.temporal.common.client import sync_connect

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType

from .. import libraries, logic
from ..constants import (
    BK_DRILLDOWN_DEFAULT_RADIUS,
    BK_DRILLDOWN_MAX_RADIUS,
    BK_RERANK_REQUEST_MAX_RETRIES,
    BK_RERANK_REQUEST_TIMEOUT,
    BK_SEARCH_DEFAULT_LIMIT,
    BK_SEARCH_MAX_LIMIT,
    BK_SEARCH_MAX_QUERY_CHARS,
    MAX_URLS_PER_SOURCE,
)
from ..file_parse import FileParseError
from ..github_repos import connection_status
from ..key_libraries import key_library_id, readable_library_id
from ..libraries import LibraryNotFound
from ..llm_telemetry import RetrievalTrace
from ..models import AddedBy, GapStatus, KnowledgeDocument, KnowledgeGapSuggestion, KnowledgeSource, SourceType
from ..models.constants import CrawlMode
from ..temporal.coordinator import IngestSourceInputs, RefreshSourceInputs
from ..usage import attach_source_citations, knowledge_usage
from .notion_serializers import CreateNotionSourceSerializer
from .serializers import (
    AggregatedGapSerializer,
    CreateCrawlSourceSerializer,
    CreateFileSourceSerializer,
    CreateTextSourceSerializer,
    CreateUrlSourceSerializer,
    GapActionSerializer,
    GapTopicActionResultSerializer,
    GapTopicActionSerializer,
    KnowledgeAvailabilitySerializer,
    KnowledgeDocumentWindowSerializer,
    KnowledgeGapSuggestionSerializer,
    KnowledgeSearchRequestSerializer,
    KnowledgeSearchResultSerializer,
    KnowledgeSourceDocumentSerializer,
    KnowledgeSourceSerializer,
    KnowledgeUsageQuerySerializer,
    KnowledgeUsageSerializer,
    UpdateTextSourceSerializer,
    UpdateUrlSourceSerializer,
)
from .settings import CanonicalTeamTokenPermission
from .throttles import KNOWLEDGE_THROTTLES, NotionSourceCreateThrottle

logger = structlog.get_logger(__name__)


def _ensure_user_managed_source(source: KnowledgeSource) -> None:
    if source.is_generated:
        raise exceptions.PermissionDenied(detail="Generated sources are read-only.")


def _can_read_knowledge(
    view: TeamAndOrgViewSetMixin, request: Request, *, require_resource_access: bool = False
) -> bool:
    subject = request_subject(request)
    if require_resource_access and not authorization.check(
        resource=Resource(type=ResourceType.BUSINESS_KNOWLEDGE, project_id=view.team_id),
        action=Action.VIEW,
        subject=subject,
    ):
        return False
    # Sources live on the parent project, so a child environment's own token scope and grant are not enough.
    return not view.team.parent_team_id or (
        CanonicalTeamTokenPermission().has_permission(request, view)
        and authorization.check(
            resource=Resource(type=ResourceType.BUSINESS_KNOWLEDGE, project_id=view.team.parent_team_id),
            action=Action.VIEW,
            subject=subject,
        )
    )


def _requested_library_ids(team_id: int, request: Request) -> list[UUID] | None:
    if "library_ids" not in request.data:
        return None
    raw_ids = request.data.get("library_ids")
    if not isinstance(raw_ids, list):
        raise exceptions.ValidationError({"library_ids": "Must be a list of library ids."})
    parsed: list[UUID] = []
    for raw in raw_ids:
        try:
            parsed.append(UUID(str(raw)))
        except (ValueError, DjangoValidationError):
            raise exceptions.ValidationError({"library_ids": "Must be a list of library ids."})
    try:
        libraries.require_libraries(team_id, parsed)
    except libraries.LibraryRejected as exc:
        raise exceptions.ValidationError(exc.errors) from None
    return parsed


class SourceDocumentsPagination(BoundedLimitOffsetPagination):
    # The frontend reads a source's whole document list in one request, and a crawl stops at this many URLs.
    max_limit = MAX_URLS_PER_SOURCE


class _ConflictError(exceptions.APIException):
    # 409 is the right semantics for "resource is currently busy / in a
    # state that conflicts with the request". DRF has no first-class helper
    # for it, hence the tiny subclass.
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Resource is busy."
    default_code = "conflict"


class KnowledgeSourceViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "business_knowledge"
    queryset = KnowledgeSource.objects.unscoped()
    serializer_class = KnowledgeSourceSerializer
    permission_classes = [IsAuthenticated, APIScopePermission]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    throttle_classes = [BurstRateThrottle, SustainedRateThrottle]

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(team_id=self.team_id)

    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        if self.action == "create" and self.request.data.get("crawl_mode") == CrawlMode.NOTION.value:
            throttles.append(NotionSourceCreateThrottle())
        return throttles

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Case-insensitive substring match against the source name and URL.",
            ),
            OpenApiParameter(
                "source_type",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[choice.value for choice in SourceType],
                description="Filter to a single source type (text, url, or file).",
            ),
            OpenApiParameter(
                "added_by",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[choice.value for choice in AddedBy],
                description="Filter by who added the source: human (you added it) or learned (from a resolved support ticket).",
            ),
            OpenApiParameter(
                "library_id",
                OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Return only sources in this library. Do not combine with unfiled.",
            ),
            OpenApiParameter(
                "unfiled",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description="When true, return only sources that are in no library. Do not combine with library_id.",
            ),
        ],
        responses={200: KnowledgeSourceSerializer(many=True)},
    )
    def list(self, request: Request, **kwargs) -> Response:
        source_type = request.query_params.get("source_type") or None
        if source_type is not None and source_type not in SourceType.values:
            raise exceptions.ValidationError({"source_type": "Must be one of: text, url, file."})
        added_by = request.query_params.get("added_by") or None
        if added_by is not None and added_by not in AddedBy.values:
            raise exceptions.ValidationError({"added_by": "Must be one of: human, learned."})
        library_id, unfiled = self._library_list_filter(request)
        sources = logic.list_for_team(
            self.team_id,
            search=request.query_params.get("search") or None,
            source_type=source_type,
            added_by=added_by,
            library_id=library_id,
            unfiled=unfiled,
        )
        page = self.paginate_queryset(sources)
        attach_source_citations(self.team_id, page if page is not None else sources)
        if page is not None:
            return self.get_paginated_response(KnowledgeSourceSerializer(instance=page, many=True).data)
        return Response(KnowledgeSourceSerializer(instance=sources, many=True).data)

    @extend_schema(
        request=CreateTextSourceSerializer,
        responses={201: KnowledgeSourceSerializer},
    )
    def create(self, request: Request, **kwargs) -> Response:
        source_type = request.data.get("source_type", SourceType.TEXT.value)
        if str(request.data.get("is_generated", "")).lower() in {"1", "true"}:
            raise exceptions.ValidationError({"is_generated": "Generated sources are created automatically."})
        if source_type == SourceType.FILE.value:
            return self._create_file_source(request)
        if source_type == SourceType.URL.value:
            crawl_mode = request.data.get("crawl_mode")
            if crawl_mode == CrawlMode.NOTION.value:
                return self._create_notion_source(request)
            if crawl_mode and crawl_mode != CrawlMode.SINGLE.value:
                return self._create_crawl_source(request)
            return self._create_url_source(request)
        return self._create_text_source(request)

    def _create_text_source(self, request: Request) -> Response:
        serializer = CreateTextSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        try:
            source = logic.create_text_source(
                team_id=self.team_id,
                created_by_id=user.id,
                name=serializer.validated_data["name"],
                text=serializer.validated_data["text"],
                always_include=serializer.validated_data.get("always_include", False),
            )
        except logic.TextTooLargeError:
            raise exceptions.ValidationError({"text": "Text exceeds the maximum allowed size."})
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        return Response(KnowledgeSourceSerializer(instance=source).data, status=status.HTTP_201_CREATED)

    def _create_url_source(self, request: Request) -> Response:
        serializer = CreateUrlSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        try:
            source = logic.claim_url_source(
                team_id=self.team_id,
                created_by_id=user.id,
                name=serializer.validated_data["name"],
                url=serializer.validated_data["url"],
                refresh_interval=serializer.validated_data.get("refresh_interval"),
                always_include=serializer.validated_data.get("always_include", False),
            )
        except logic.SourceBusyError:
            raise _ConflictError("Another source is already being processed. Please wait and try again.")
        except logic.InvalidUrlError:
            raise exceptions.ValidationError({"url": "URL is not reachable."})
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        return self._respond_claimed(source)

    def _create_crawl_source(self, request: Request) -> Response:
        serializer = CreateCrawlSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        try:
            source = logic.claim_url_source(
                team_id=self.team_id,
                created_by_id=user.id,
                name=serializer.validated_data["name"],
                url=serializer.validated_data["url"],
                crawl_mode=serializer.validated_data["crawl_mode"],
                crawl_config=serializer.validated_data["crawl_config"],
                refresh_interval=serializer.validated_data.get("refresh_interval"),
                always_include=serializer.validated_data.get("always_include", False),
            )
        except logic.SourceBusyError:
            raise _ConflictError("Another source is already being processed. Please wait and try again.")
        except logic.InvalidUrlError:
            raise exceptions.ValidationError({"url": "URL is not reachable."})
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        return self._respond_claimed(source)

    def _create_notion_source(self, request: Request) -> Response:
        serializer = CreateNotionSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        try:
            source = logic.claim_notion_source(
                team_id=self.team_id,
                created_by_id=user.id,
                name=serializer.validated_data["name"],
                token=serializer.validated_data["notion_token"],
                max_pages=serializer.validated_data["max_pages"],
                refresh_interval=serializer.validated_data.get("refresh_interval"),
                always_include=serializer.validated_data.get("always_include", False),
            )
        except logic.InvalidNotionTokenError as exc:
            raise exceptions.ValidationError({"notion_token": str(exc)})
        except logic.SourceBusyError:
            raise _ConflictError("Another source is already being processed. Please wait and try again.")
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        return self._respond_claimed(source)

    def _respond_claimed(self, source: KnowledgeSource) -> Response:
        """
        Kick off background ingestion and return the just-claimed PROCESSING
        source so the UI unblocks immediately and polls for completion.
        """
        self._start_background_ingest(source)
        fresh = logic.get_for_team(source.id, self.team_id) or source
        return Response(KnowledgeSourceSerializer(instance=fresh).data, status=status.HTTP_201_CREATED)

    def _start_background_ingest(self, source: KnowledgeSource) -> None:
        """
        Hand fetch + index to a background Temporal workflow so the request
        returns right away. If the workflow can't be started (e.g. Temporal is
        unreachable) we fall back to ingesting inline so the source never hangs
        in PROCESSING — the stale-claim sweep would otherwise only recover it
        after several minutes.
        """
        try:
            client = sync_connect()
            # mypy can't resolve Temporal's start_workflow overloads for string-named workflows.
            async_to_sync(client.start_workflow)(  # type: ignore[misc]
                "business-knowledge-ingest-source",  # type: ignore[arg-type]
                IngestSourceInputs(  # type: ignore[arg-type]
                    team_id=self.team_id,
                    source_id=str(source.id),
                    claim_id=str(source.processing_claim_id) if source.processing_claim_id else None,
                ),
                id=f"business-knowledge-ingest-{source.id}",
                task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            )
        except Exception:
            logger.exception("business_knowledge.ingest.workflow_start_failed", source_id=str(source.id))
            if self._release_notion_claim(source):
                return
            logic.ingest_source(source_id=source.id, team_id=self.team_id)

    def _create_file_source(self, request: Request) -> Response:
        serializer = CreateFileSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)

        uploaded = serializer.validated_data["file"]
        file_data = uploaded.read()

        try:
            source = logic.create_file_source(
                team_id=self.team_id,
                created_by_id=user.id,
                name=serializer.validated_data["name"],
                file_data=file_data,
                original_filename=uploaded.name or "unnamed",
                always_include=serializer.validated_data.get("always_include", False),
            )
        except FileParseError as exc:
            raise exceptions.ValidationError({"file": str(exc) or "Unable to parse the uploaded file."})
        except logic.SourceBusyError:
            raise _ConflictError("Another file is already being processed. Please wait and try again.")
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        return Response(KnowledgeSourceSerializer(instance=source).data, status=status.HTTP_201_CREATED)

    @extend_schema(responses={200: KnowledgeSourceSerializer})
    def retrieve(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            source_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()
        source = logic.get_for_team(source_id, self.team_id)
        if source is None:
            raise exceptions.NotFound()
        return Response(KnowledgeSourceSerializer(instance=source).data)

    @extend_schema(
        request=UpdateTextSourceSerializer,
        responses={200: KnowledgeSourceSerializer},
    )
    def partial_update(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            source_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()

        try:
            source = KnowledgeSource.objects.get(id=source_id, team_id=self.team_id)
        except KnowledgeSource.DoesNotExist:
            raise exceptions.NotFound()

        # Libraries belong to the parent project, so a grant on one source or one environment is not enough.
        if "library_ids" in request.data and not (
            CanonicalTeamTokenPermission().has_permission(request, self)
            and authorization.check(
                resource=Resource(
                    type=ResourceType.BUSINESS_KNOWLEDGE, project_id=self.team.parent_team_id or self.team_id
                ),
                action=Action.EDIT,
                subject=request_subject(self.request),
            )
        ):
            raise exceptions.PermissionDenied(
                detail="You need editor access to business knowledge to change libraries."
            )
        # Validate before the type update runs, so a bad id cannot leave a half-applied PATCH.
        library_ids = _requested_library_ids(self.team_id, request)
        if library_ids is None:
            return self._dispatch_source_update(source, request)
        if not set(request.data.keys()) <= {"library_ids"}:
            self._dispatch_source_update(source, request)
        libraries.replace_source_libraries(self.team_id, source, library_ids, skip_missing=True)
        fresh = logic.get_for_team(source.id, self.team_id) or source
        return Response(KnowledgeSourceSerializer(instance=fresh).data)

    def _library_list_filter(self, request: Request) -> tuple[UUID | None, bool]:
        raw_library = request.query_params.get("library_id") or None
        unfiled = request.query_params.get("unfiled", "").lower() in {"1", "true", "yes"}
        if raw_library and unfiled:
            raise exceptions.ValidationError({"unfiled": "Do not combine library_id and unfiled."})
        if raw_library is None:
            return None, unfiled
        try:
            library_id = UUID(str(raw_library))
        except (ValueError, DjangoValidationError):
            raise exceptions.ValidationError({"library_id": "Must be a UUID."})
        try:
            libraries.get_library(self.team_id, library_id)
        except LibraryNotFound:
            raise exceptions.NotFound()
        return library_id, False

    def _dispatch_source_update(self, source: KnowledgeSource, request: Request) -> Response:
        if source.is_generated:
            if source.source_type != SourceType.TEXT:
                _ensure_user_managed_source(source)
            return self._update_text_or_file_source(source, request)
        if source.source_type == SourceType.URL.value:
            return self._update_url_source(source, request)
        if source.source_type == SourceType.FILE.value:
            return self._update_file_source(source, request)
        return self._update_text_or_file_source(source, request)

    def _update_file_source(self, source: KnowledgeSource, request: Request) -> Response:
        """FILE sources only allow name changes — content comes from the original upload."""
        serializer = UpdateTextSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        if "text" in serializer.validated_data:
            raise exceptions.ValidationError(
                {"text": "File sources cannot have their text replaced. Re-upload instead."}
            )
        try:
            updated = logic.update_text_source(
                source_id=source.id,
                team_id=self.team_id,
                name=serializer.validated_data.get("name"),
                text=None,
                always_include=serializer.validated_data.get("always_include"),
            )
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        except logic.GeneratedSourceReadOnlyError:
            raise exceptions.PermissionDenied(detail="Generated sources are read-only.")
        if updated is None:
            raise exceptions.NotFound()
        return Response(KnowledgeSourceSerializer(instance=updated).data)

    def _update_text_or_file_source(self, source: KnowledgeSource, request: Request) -> Response:
        serializer = UpdateTextSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        try:
            updated = logic.update_text_source(
                source_id=source.id,
                team_id=self.team_id,
                name=serializer.validated_data.get("name"),
                text=serializer.validated_data.get("text"),
                always_include=serializer.validated_data.get("always_include"),
            )
        except logic.TextTooLargeError:
            raise exceptions.ValidationError({"text": "Text exceeds the maximum allowed size."})
        except logic.GeneratedSourceHasMultipleDocuments:
            raise exceptions.ValidationError(logic.GENERATED_SOURCE_MULTIPLE_DOCUMENTS_MESSAGE)
        except logic.InvalidGeneratedKnowledgeDocument:
            raise exceptions.ValidationError("Couldn't save this learned source. Refresh the page and try again.")
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        except logic.GeneratedSourceReadOnlyError:
            raise exceptions.PermissionDenied(detail="Generated sources are read-only.")
        if updated is None:
            raise exceptions.NotFound()
        return Response(KnowledgeSourceSerializer(instance=updated).data)

    def _update_url_source(self, source: KnowledgeSource, request: Request) -> Response:
        serializer = UpdateUrlSourceSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        try:
            updated = logic.update_url_source(
                source_id=source.id,
                team_id=self.team_id,
                name=serializer.validated_data.get("name"),
                url=serializer.validated_data.get("url"),
                crawl_mode=serializer.validated_data.get("crawl_mode"),
                crawl_config=serializer.validated_data.get("crawl_config"),
                refresh_interval=serializer.validated_data.get("refresh_interval"),
                always_include=serializer.validated_data.get("always_include"),
            )
            if updated is not None and updated.is_refresh_claimed:
                self._start_background_refresh(updated.source)
        except logic.InvalidUrlError:
            raise exceptions.ValidationError({"url": "URL is not reachable."})
        except (logic.UrlFetchFailedError, logic.EmptyContentError):
            raise exceptions.ValidationError({"url": "Could not fetch the URL."})
        except logic.SourceBusyError:
            raise _ConflictError("A refresh is already in progress for this source.")
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        except logic.GeneratedSourceReadOnlyError:
            raise exceptions.PermissionDenied(detail="Generated sources are read-only.")
        if updated is None:
            raise exceptions.NotFound()
        fresh = logic.get_for_team(updated.source.id, self.team_id) or updated.source
        return Response(KnowledgeSourceSerializer(instance=fresh).data)

    @extend_schema(
        responses={200: KnowledgeAvailabilitySerializer},
        summary="Check whether business knowledge has content",
        description="Whether the project has any source and whether this environment has any selected GitHub repository.",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="availability",
        pagination_class=None,
        required_scopes=["business_knowledge:read"],
    )
    def availability(self, request: Request, **kwargs) -> Response:
        # A grant on one source passes this viewset's permissions, but these flags describe the whole resource.
        if not _can_read_knowledge(self, request, require_resource_access=True):
            raise exceptions.PermissionDenied(detail="You need access to business knowledge in this project.")
        return Response(
            KnowledgeAvailabilitySerializer(
                {
                    "has_sources": logic.has_sources(self.team_id),
                    "has_repositories": bool(connection_status(self.team)["repos"]),
                }
            ).data
        )

    @extend_schema(
        parameters=[KnowledgeUsageQuerySerializer],
        responses={200: KnowledgeUsageSerializer},
        description=(
            "Usage of the project's knowledge over a period: chunks ingested, searches, and how often "
            "support agent runs cited the sources."
        ),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="usage",
        pagination_class=None,
        required_scopes=["business_knowledge:read"],
    )
    def usage(self, request: Request, **kwargs) -> Response:
        # A grant on one source passes this viewset's permissions, but usage describes the whole resource.
        if not _can_read_knowledge(self, request, require_resource_access=True):
            raise exceptions.PermissionDenied(detail="You need access to business knowledge in this project.")
        query = KnowledgeUsageQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(KnowledgeUsageSerializer(knowledge_usage(self.team_id, days=query.validated_data["days"])).data)

    @extend_schema(responses={200: KnowledgeSourceDocumentSerializer(many=True)})
    @action(
        detail=True,
        methods=["get"],
        url_path="documents",
        required_scopes=["business_knowledge:read"],
        pagination_class=SourceDocumentsPagination,
    )
    def documents(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            source_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()
        documents = logic.list_live_documents_for_source(source_id, self.team_id)
        if documents is None:
            raise exceptions.NotFound()
        page = self.paginate_queryset(documents)
        serializer = KnowledgeSourceDocumentSerializer(
            instance=page if page is not None else documents,
            many=True,
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(responses={200: {"type": "object", "properties": {"text": {"type": "string"}}}})
    @action(detail=True, methods=["get"], url_path="text")
    def text(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            source_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()
        try:
            content = logic.get_source_text_for_team(source_id, self.team_id)
        except logic.GeneratedSourceHasMultipleDocuments:
            raise exceptions.ValidationError(logic.GENERATED_SOURCE_MULTIPLE_DOCUMENTS_MESSAGE)
        except logic.InvalidGeneratedKnowledgeDocument:
            raise exceptions.ValidationError("Couldn't load this learned source. Refresh the page and try again.")
        except logic.GeneratedSourceReadOnlyError:
            raise exceptions.PermissionDenied(detail="Generated sources must be read through document windows.")
        if content is None:
            raise exceptions.NotFound()
        return Response({"text": content})

    @extend_schema(responses={200: KnowledgeSourceSerializer})
    @action(detail=True, methods=["post"], url_path="refresh")
    def refresh(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            source_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()
        try:
            source = logic.claim_refresh_source(source_id=source_id, team_id=self.team_id)
        except KnowledgeSource.DoesNotExist:
            raise exceptions.NotFound()
        except logic.SourceBusyError:
            raise _ConflictError("A refresh is already in progress for this source.")
        except logic.InvalidUrlError:
            raise exceptions.ValidationError({"url": "Only URL sources can be refreshed."})
        except logic.QuotaExceededError:
            raise exceptions.PermissionDenied(detail="Knowledge source quota exceeded for this project.")
        except logic.GeneratedSourceReadOnlyError:
            raise exceptions.PermissionDenied(detail="Generated sources are read-only.")
        self._start_background_refresh(source)
        fresh = logic.get_for_team(source.id, self.team_id) or source
        return Response(KnowledgeSourceSerializer(instance=fresh).data)

    def _start_background_refresh(self, source: KnowledgeSource) -> None:
        """
        Hand fetch + rebuild to a background Temporal workflow so the request
        returns right away. Falls back to inline refresh if Temporal is
        unreachable.
        """
        try:
            client = sync_connect()
            async_to_sync(client.start_workflow)(  # type: ignore[misc]
                "business-knowledge-refresh-source",  # type: ignore[arg-type]
                RefreshSourceInputs(  # type: ignore[arg-type]
                    team_id=self.team_id,
                    source_id=str(source.id),
                    claim_id=str(source.processing_claim_id) if source.processing_claim_id else None,
                ),
                id=f"business-knowledge-refresh-{source.id}-{source.processing_claim_id}",
                task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            )
        except Exception:
            logger.exception("business_knowledge.refresh.workflow_start_failed", source_id=str(source.id))
            if self._release_notion_claim(source):
                return
            logic.execute_refresh_source(source_id=source.id, team_id=self.team_id)

    def _release_notion_claim(self, source: KnowledgeSource) -> bool:
        """
        A Notion sync waits on Notion's rate limit for minutes, so it never runs inside a request.
        Without a worker to hand it to, the claim is released and the user retries with a refresh.
        """
        if source.crawl_mode != CrawlMode.NOTION:
            return False
        logic.release_failed_source(
            source_id=source.id, team_id=self.team_id, claim_id=source.processing_claim_id, discard_documents=False
        )
        return True

    @extend_schema(responses={204: None})
    def destroy(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            source_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()
        try:
            deleted = logic.delete_source(source_id, self.team_id)
        except logic.GeneratedSourceReadOnlyError:
            raise exceptions.PermissionDenied(detail="Generated sources are read-only.")
        if not deleted:
            raise exceptions.NotFound()
        return Response(status=status.HTTP_204_NO_CONTENT)


class KnowledgeDocumentViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """
    Read-only access to parsed knowledge documents. Exposes hybrid search
    (``search``) and a drill-down window (``window``) so an agent (PHAI or
    MCP) can find and explore business knowledge chunks.
    """

    scope_object = "business_knowledge"
    queryset = KnowledgeDocument.objects.unscoped()
    serializer_class = KnowledgeDocumentWindowSerializer
    authentication_classes = [ProjectSecretAPIKeyAuthentication]
    # Every action listed here must apply the key's library limit from `key_libraries`.
    psak_allowed_actions = ["search", "window"]
    permission_classes = [IsAuthenticated, APIScopePermission]
    throttle_classes = KNOWLEDGE_THROTTLES

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(team_id=self.team_id)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "around_ordinal",
                OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Zero-based chunk ordinal to center the window on (from a search result).",
            ),
            OpenApiParameter(
                "radius",
                OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    f"Number of chunks before and after the center to include. "
                    f"Defaults to {BK_DRILLDOWN_DEFAULT_RADIUS}, clamped to [0, {BK_DRILLDOWN_MAX_RADIUS}]."
                ),
            ),
        ],
        responses={200: KnowledgeDocumentWindowSerializer(many=True)},
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="window",
        pagination_class=None,
        # Custom actions aren't in APIScopePermission's default read list, so
        # programmatic tokens (personal API key / OAuth — how MCP authenticates)
        # would otherwise be rejected as "does not support personal API key access".
        required_scopes=["business_knowledge:read"],
    )
    def window(self, request: Request, pk: str, **kwargs) -> Response:
        try:
            document_id = UUID(pk)
        except (ValueError, DjangoValidationError):
            raise exceptions.NotFound()

        # 404 for unknown / cross-team docs before touching the chunk window so
        # an attacker can't probe doc existence. `.unscoped()` + explicit
        # team_id filter mirrors the source viewset (the manager needs an
        # explicit team scope otherwise).
        # Before the document lookup, so a key whose library is gone gets one answer for every document id.
        library_id = key_library_id(request)
        source_ids = list(
            KnowledgeDocument.objects.unscoped()
            .filter(id=document_id, team_id=self.team_id)
            .values_list("source_id", flat=True)[:1]
        )
        if not source_ids:
            raise exceptions.NotFound()
        if library_id is not None and not libraries.library_has_source(self.team_id, library_id, source_ids[0]):
            raise exceptions.NotFound()

        around_ordinal = self._parse_int_param(request, "around_ordinal", required=True)
        radius = self._parse_int_param(request, "radius", required=False, default=BK_DRILLDOWN_DEFAULT_RADIUS)

        results = logic.get_document_window(
            self.team_id, document_id, around_ordinal, radius=radius, library_id=library_id
        )
        return Response(KnowledgeDocumentWindowSerializer(instance=results, many=True).data)

    @extend_schema(
        methods=["POST"],
        summary="Search business knowledge with the query in the request body",
        description=(
            "The same search as the GET form. The query travels in the request body, so it does not appear in "
            "request URLs or in the logs that record them."
        ),
        request=KnowledgeSearchRequestSerializer,
        responses={200: KnowledgeSearchResultSerializer(many=True)},
    )
    @extend_schema(
        methods=["GET"],
        parameters=[
            OpenApiParameter(
                "query",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description=(
                    "Natural-language search query. Runs hybrid (semantic + full-text) retrieval over all SAFE, "
                    f"READY knowledge chunks in this project. At most {BK_SEARCH_MAX_QUERY_CHARS} characters."
                ),
            ),
            OpenApiParameter(
                "limit",
                OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    f"Maximum number of ranked chunks to return. "
                    f"Defaults to {BK_SEARCH_DEFAULT_LIMIT}, capped at {BK_SEARCH_MAX_LIMIT}."
                ),
            ),
            OpenApiParameter(
                "rerank",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "When true, rerank search results with a listwise LLM pass for better relevance. "
                    "Defaults to false (RRF order only). Falls back to RRF order on rerank failure."
                ),
            ),
            OpenApiParameter(
                "library_id",
                OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Limit retrieval to sources in this library. "
                    "Pass the same id to repository search and file read. Omit to search every ready source."
                ),
            ),
        ],
        responses={200: KnowledgeSearchResultSerializer(many=True)},
    )
    @action(
        detail=False,
        methods=["get", "post"],
        url_path="search",
        pagination_class=None,
        required_scopes=["business_knowledge:read"],
    )
    def search(self, request: Request, **kwargs) -> Response:
        requested_library: UUID | None
        if request.method == "POST":
            body = KnowledgeSearchRequestSerializer(data=request.data)
            body.is_valid(raise_exception=True)
            query = body.validated_data["query"]
            limit = body.validated_data["limit"]
            rerank = body.validated_data["rerank"]
            requested_library = body.validated_data["library_id"]
        else:
            query = request.query_params.get("query")
            limit = self._parse_int_param(request, "limit", required=False, default=BK_SEARCH_DEFAULT_LIMIT)
            rerank = self._parse_bool_param(request, "rerank", default=False)
            requested_library = self._library_id_param(request)
        if not query or not query.strip():
            raise exceptions.ValidationError({"query": "This query parameter is required."})
        if len(query) > BK_SEARCH_MAX_QUERY_CHARS:
            raise exceptions.ValidationError(
                {"query": f"Ensure this field has no more than {BK_SEARCH_MAX_QUERY_CHARS} characters."}
            )
        limit = max(1, min(limit, BK_SEARCH_MAX_LIMIT))
        if not _can_read_knowledge(
            self,
            request,
            require_resource_access=not isinstance(request.successful_authenticator, ProjectSecretAPIKeyAuthentication),
        ):
            raise exceptions.PermissionDenied(
                detail="You need access to business knowledge in this project to search it."
            )
        library_id = self._search_library_id(request, requested_library)
        search_limit = limit * 2 if rerank else limit
        trace = RetrievalTrace(surface="api")
        results = logic.search_knowledge_for_team(
            self.team, query.strip(), limit=search_limit, trace=trace, library_id=library_id
        )
        if rerank:
            results = logic.rerank_chunks(
                self.team,
                query.strip(),
                results,
                top_k=limit,
                trace=trace,
                timeout=BK_RERANK_REQUEST_TIMEOUT,
                max_retries=BK_RERANK_REQUEST_MAX_RETRIES,
            )
        # `search_knowledge` expands each anchor with its ordinal neighbours, so it
        # can return up to ~3x the anchor limit. Trim to honor the requested bound.
        results = results[:limit]
        try:
            posthoganalytics.capture(
                distinct_id=str(self.team.uuid),
                event="business knowledge searched",
                properties={
                    "result_count": len(results),
                    "surface": "api",
                    "library_scoped": library_id is not None,
                    "credential_type": get_authenticator_client(request.successful_authenticator)["credential_type"],
                },
                groups=groups(team=self.team),
            )
        except Exception:
            logger.warning("business_knowledge_search_capture_failed", team_id=self.team_id, exc_info=True)
        return Response(KnowledgeSearchResultSerializer(instance=results, many=True).data)

    def _library_id_param(self, request: Request) -> UUID | None:
        raw = request.query_params.get("library_id")
        if not raw:
            return None
        try:
            return UUID(raw)
        except (ValueError, DjangoValidationError):
            raise exceptions.ValidationError({"library_id": "Must be a library id."}) from None

    def _search_library_id(self, request: Request, requested: UUID | None) -> UUID | None:
        library_id = readable_library_id(request, requested)
        if library_id is None:
            return None
        try:
            libraries.get_library(self.team_id, library_id)
        except LibraryNotFound:
            raise exceptions.NotFound() from None
        return library_id

    def _parse_bool_param(self, request: Request, name: str, *, default: bool) -> bool:
        raw = request.query_params.get(name)
        if raw is None:
            return default
        return raw.lower() in ("true", "1", "yes")

    def _parse_int_param(self, request: Request, name: str, *, required: bool, default: int | None = None) -> int:
        raw = request.query_params.get(name)
        if raw is None:
            if required:
                raise exceptions.ValidationError({name: "This query parameter is required."})
            if default is None:
                raise ValueError(f"Non-required param {name!r} must have a non-None default")
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise exceptions.ValidationError({name: "Must be an integer."})


class KnowledgeGapSuggestionViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Surfaces topics the support AI couldn't answer from the knowledge base.

    Two list shapes controlled by the ``ticket_id`` query param:
    - **per-ticket** (``?ticket_id=<uuid>``): individual gap rows for that ticket.
    - **aggregated** (no ``ticket_id``): gaps grouped by normalized topic with counts,
      for the Business knowledge suggestions panel.
    """

    scope_object = "business_knowledge"
    queryset = KnowledgeGapSuggestion.objects.unscoped()
    serializer_class = KnowledgeGapSuggestionSerializer
    permission_classes = [IsAuthenticated, APIScopePermission]
    throttle_classes = [BurstRateThrottle, SustainedRateThrottle]

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(team_id=self.team_id)

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Any path that exposes data derived from a specific support ticket (topic, status,
        # outcome, ticket type, ticket id) must also require `ticket:read` — `business_knowledge`
        # alone must not be a backdoor to ticket data. This covers the per-ticket list path
        # (`?ticket_id=`) and the single-row `accept`/`dismiss` actions, whose responses serialize
        # the ticket-linked fields. Only applies to token auth; session users are gated by team
        # membership (and already have ticket access via the ticket API). The topic-level
        # `accept_topic`/`dismiss_topic` actions and the aggregated list expose no ticket data, so
        # they fall through to the default `business_knowledge` scope.
        if self.action == "list" and request.query_params.get("ticket_id"):
            return ["business_knowledge:read", "ticket:read"]
        if self.action in ("accept", "dismiss"):
            return ["business_knowledge:write", "ticket:read"]
        return None

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="ticket_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description="When provided, returns per-ticket gap rows instead of aggregated view. "
                "Requires `ticket:read` scope in addition to `business_knowledge:read`.",
            ),
        ],
        responses={200: KnowledgeGapSuggestionSerializer(many=True)},
    )
    def list(self, request: Request, **kwargs) -> Response:
        ticket_id = request.query_params.get("ticket_id")
        if ticket_id:
            try:
                UUID(ticket_id)
            except ValueError:
                raise exceptions.ValidationError({"ticket_id": "Must be a valid UUID."})
            suggestions = logic.list_gap_suggestions_for_ticket(self.team_id, ticket_id)
            page = self.paginate_queryset(suggestions)
            if page is not None:
                return self.get_paginated_response(KnowledgeGapSuggestionSerializer(instance=page, many=True).data)
            return Response(KnowledgeGapSuggestionSerializer(instance=suggestions, many=True).data)

        aggregated = logic.aggregate_gap_suggestions(self.team_id)
        return Response(AggregatedGapSerializer(instance=aggregated, many=True).data)

    @extend_schema(
        request=GapActionSerializer,
        responses={200: KnowledgeGapSuggestionSerializer},
    )
    @action(detail=True, methods=["post"], url_path="accept")
    def accept(self, request: Request, **kwargs) -> Response:
        suggestion = self.get_object()
        ser = GapActionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        logic.set_gap_status(
            self.team_id,
            suggestion_id=suggestion.id,
            status=GapStatus.ACCEPTED,
            resolved_source_id=ser.validated_data.get("resolved_source_id"),
        )
        suggestion.refresh_from_db()
        return Response(KnowledgeGapSuggestionSerializer(instance=suggestion).data)

    @extend_schema(
        request=None,
        responses={200: KnowledgeGapSuggestionSerializer},
    )
    @action(detail=True, methods=["post"], url_path="dismiss")
    def dismiss(self, request: Request, **kwargs) -> Response:
        suggestion = self.get_object()
        logic.set_gap_status(
            self.team_id,
            suggestion_id=suggestion.id,
            status=GapStatus.DISMISSED,
        )
        suggestion.refresh_from_db()
        return Response(KnowledgeGapSuggestionSerializer(instance=suggestion).data)

    @extend_schema(
        request=GapTopicActionSerializer,
        responses={200: GapTopicActionResultSerializer},
    )
    @action(detail=False, methods=["post"], url_path="accept_topic")
    def accept_topic(self, request: Request, **kwargs) -> Response:
        """Accept all pending suggestions for a normalized topic cluster."""
        ser = GapTopicActionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        normalized_topic = ser.validated_data["normalized_topic"]
        updated = logic.set_gap_status(
            self.team_id,
            normalized_topic=normalized_topic,
            status=GapStatus.ACCEPTED,
            resolved_source_id=ser.validated_data.get("resolved_source_id"),
            only_pending=True,
        )
        if updated == 0:
            raise exceptions.NotFound("No actionable suggestions found for this topic.")
        return Response({"normalized_topic": normalized_topic, "updated": updated})

    @extend_schema(
        request=GapTopicActionSerializer,
        responses={200: GapTopicActionResultSerializer},
    )
    @action(detail=False, methods=["post"], url_path="dismiss_topic")
    def dismiss_topic(self, request: Request, **kwargs) -> Response:
        """Dismiss all pending suggestions for a normalized topic cluster."""
        ser = GapTopicActionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        normalized_topic = ser.validated_data["normalized_topic"]
        updated = logic.set_gap_status(
            self.team_id,
            normalized_topic=normalized_topic,
            status=GapStatus.DISMISSED,
            only_pending=True,
        )
        if updated == 0:
            raise exceptions.NotFound("No actionable suggestions found for this topic.")
        return Response({"normalized_topic": normalized_topic, "updated": updated})
