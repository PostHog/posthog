from uuid import UUID

from django.http import Http404

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.pagination import offset_page_links
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action
from posthog.models import User
from posthog.permissions import request_subject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.notebooks.backend.facade.widgets import (
    WidgetConflictError,
    WidgetError,
    WidgetRateLimitError,
    discard_reusable_widget_version,
    get_reusable_widget,
    get_reusable_widget_status,
    list_reusable_widget_versions,
    list_reusable_widgets,
    read_reusable_widget_demo_frame,
    read_reusable_widget_source,
    restore_reusable_widget_version,
    save_reusable_widget_version,
    start_reusable_widget_generation,
    update_reusable_widget_demo_data,
)
from products.notebooks.backend.presentation.app_serializers import notebook_app_builder_enabled
from products.notebooks.backend.presentation.reusable_widget_serializers import (
    ReusableWidgetCatalogQuerySerializer,
    ReusableWidgetDemoDataRequestSerializer,
    ReusableWidgetDetailSerializer,
    ReusableWidgetGenerateRequestSerializer,
    ReusableWidgetPageSerializer,
    ReusableWidgetRestoreRequestSerializer,
    ReusableWidgetReviewRequestSerializer,
    ReusableWidgetVersionPageSerializer,
)
from products.notebooks.backend.presentation.widget_analytics import reusable_widget_origin
from products.notebooks.backend.presentation.widget_serializers import (
    WidgetErrorSerializer,
    WidgetFrameSerializer,
    WidgetSourceQuerySerializer,
    WidgetSourceSerializer,
    WidgetStatusSerializer,
    WidgetVersionQuerySerializer,
)


class ReusableWidgetViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "notebook"
    required_scopes = ["notebook:read"]
    requires_resource_level_access = True

    def _require_query_access(self) -> None:
        if not authorization.check(
            resource=Resource(type=ResourceType.QUERY, project_id=self.team.pk),
            action=Action.VIEW,
            subject=request_subject(self.request),
        ):
            raise PermissionDenied("You need query access to read or edit widget demo data.")

    def _require_user(self) -> None:
        user = self.request.user
        if not isinstance(user, User):
            raise Http404()

    def _widget_id(self) -> UUID:
        try:
            return UUID(self.kwargs["pk"])
        except (KeyError, TypeError, ValueError) as error:
            raise Http404() from error

    def _error_response(self, error: WidgetError) -> Response:
        if isinstance(error, WidgetRateLimitError):
            status = 429
        elif isinstance(error, WidgetConflictError):
            status = 409
        elif error.code in {"widget_not_found", "frame_not_found"}:
            status = 404
        elif error.code == "ai_data_processing_not_approved":
            status = 403
        else:
            status = 400
        return Response(WidgetErrorSerializer({"code": error.code, "detail": error.detail}).data, status=status)

    @extend_schema(
        operation_id="reusable_widgets_list",
        responses={200: ReusableWidgetPageSerializer},
        parameters=[
            OpenApiParameter("search", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("offset", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("limit", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
        ],
    )
    def list(self, request: Request, **kwargs) -> Response:
        self._require_user()
        query = ReusableWidgetCatalogQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        offset = query.validated_data["offset"]
        limit = query.validated_data["limit"]
        result = list_reusable_widgets(
            team_id=self.team_id,
            search=query.validated_data["search"],
            offset=offset,
            limit=limit,
        )
        data = ReusableWidgetPageSerializer(result).data
        data.update(offset_page_links(request, offset=offset, limit=limit, next_offset=result.next_offset))
        return Response(data)

    @extend_schema(
        operation_id="reusable_widgets_retrieve",
        responses={200: ReusableWidgetDetailSerializer, 404: WidgetErrorSerializer},
    )
    def retrieve(self, request: Request, **kwargs) -> Response:
        self._require_user()
        try:
            result = get_reusable_widget(team_id=self.team_id, widget_id=self._widget_id())
        except WidgetError as error:
            return self._error_response(error)
        return Response(ReusableWidgetDetailSerializer(result).data)

    @extend_schema(
        operation_id="reusable_widgets_versions",
        responses={200: ReusableWidgetVersionPageSerializer, 400: WidgetErrorSerializer, 404: WidgetErrorSerializer},
        parameters=[WidgetVersionQuerySerializer],
    )
    @action(methods=["GET"], detail=True, required_scopes=["notebook:read"])
    def versions(self, request: Request, **kwargs) -> Response:
        self._require_user()
        query = WidgetVersionQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        offset = query.validated_data["offset"]
        limit = query.validated_data["limit"]
        try:
            result = list_reusable_widget_versions(
                team_id=self.team_id,
                widget_id=self._widget_id(),
                offset=offset,
                limit=limit,
            )
        except WidgetError as error:
            return self._error_response(error)
        data = ReusableWidgetVersionPageSerializer(result).data
        data.update(offset_page_links(request, offset=offset, limit=limit, next_offset=result.next_offset))
        return Response(data)

    @extend_schema(
        operation_id="reusable_widgets_restore",
        request=ReusableWidgetRestoreRequestSerializer,
        responses={
            200: ReusableWidgetDetailSerializer,
            400: WidgetErrorSerializer,
            404: WidgetErrorSerializer,
            409: WidgetErrorSerializer,
            429: WidgetErrorSerializer,
        },
    )
    @action(methods=["POST"], detail=True, required_scopes=["notebook:write"])
    def restore(self, request: Request, **kwargs) -> Response:
        self._require_user()
        if not isinstance(request.user, User):
            raise PermissionDenied("A user is required to make a reusable widget version latest.")
        serializer = ReusableWidgetRestoreRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = restore_reusable_widget_version(
                team_id=self.team_id,
                origin=reusable_widget_origin(request),
                widget_id=self._widget_id(),
                version_id=serializer.validated_data["version_id"],
                expected_current_version_id=serializer.validated_data["expected_current_version_id"],
                user_id=request.user.id,
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(ReusableWidgetDetailSerializer(result).data)

    @extend_schema(
        operation_id="reusable_widgets_demo_frame",
        responses={200: WidgetFrameSerializer, 404: WidgetErrorSerializer},
        parameters=[
            OpenApiParameter(
                "frame_name",
                OpenApiTypes.STR,
                OpenApiParameter.PATH,
                description="Logical dataframe slot requested by the widget demo.",
            ),
            OpenApiParameter(
                "version_id",
                OpenApiTypes.UUID,
                OpenApiParameter.QUERY,
                required=False,
                description="Immutable version whose saved demo data should be returned.",
            ),
        ],
    )
    @action(
        methods=["GET"],
        detail=True,
        url_path="frames/(?P<frame_name>[^/.]+)",
        required_scopes=["notebook:read", "query:read"],
    )
    def demo_frame(self, request: Request, frame_name: str | None = None, **kwargs) -> Response:
        self._require_user()
        self._require_query_access()
        if frame_name is None:
            raise Http404()
        query = WidgetSourceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        try:
            result = read_reusable_widget_demo_frame(
                team_id=self.team_id,
                widget_id=self._widget_id(),
                frame_name=frame_name,
                version_id=query.validated_data.get("version_id"),
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(WidgetFrameSerializer(result.frame).data)

    @extend_schema(
        operation_id="reusable_widgets_update_demo_data",
        request=ReusableWidgetDemoDataRequestSerializer,
        responses={
            200: WidgetFrameSerializer,
            400: WidgetErrorSerializer,
            404: WidgetErrorSerializer,
            409: WidgetErrorSerializer,
        },
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["POST"], detail=True, url_path="demo-data", required_scopes=["notebook:write", "query:read"])
    def update_demo_data(self, request: Request, **kwargs) -> Response:
        self._require_user()
        self._require_query_access()
        serializer = ReusableWidgetDemoDataRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = update_reusable_widget_demo_data(
                team_id=self.team_id,
                user_id=request.user.id if isinstance(request.user, User) else None,
                origin=reusable_widget_origin(request),
                widget_id=self._widget_id(),
                **serializer.validated_data,
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(WidgetFrameSerializer(result.frame).data)

    @extend_schema(
        operation_id="reusable_widgets_source",
        responses={200: WidgetSourceSerializer, 400: WidgetErrorSerializer, 404: WidgetErrorSerializer},
        parameters=[
            OpenApiParameter(
                "version_id",
                OpenApiTypes.UUID,
                OpenApiParameter.QUERY,
                required=False,
                description="Immutable reusable widget version whose source should be returned.",
            )
        ],
    )
    @action(methods=["GET"], detail=True, required_scopes=["notebook:read"])
    def source(self, request: Request, **kwargs) -> Response:
        self._require_user()
        query = WidgetSourceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        try:
            source = read_reusable_widget_source(
                team_id=self.team_id,
                widget_id=self._widget_id(),
                version_id=query.validated_data.get("version_id"),
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(WidgetSourceSerializer({"source": source}).data)

    @extend_schema(
        operation_id="reusable_widgets_generate",
        request=ReusableWidgetGenerateRequestSerializer,
        responses={
            202: WidgetStatusSerializer,
            400: WidgetErrorSerializer,
            403: WidgetErrorSerializer,
            404: WidgetErrorSerializer,
            409: WidgetErrorSerializer,
            429: WidgetErrorSerializer,
        },
    )
    @action(methods=["POST"], detail=True, required_scopes=["notebook:write"])
    def generate(self, request: Request, **kwargs) -> Response:
        self._require_user()
        user = request.user
        if not isinstance(user, User):
            raise PermissionDenied("A user is required to change a reusable widget.")
        serializer = ReusableWidgetGenerateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data["model"] == "claude-opus-5-5" and not notebook_app_builder_enabled(
            user, self.team
        ):
            raise PermissionDenied("This model requires access to the notebook app builder.")
        if serializer.validated_data["generation_operation"] == "initial":
            return self._error_response(
                WidgetError("Reusable widgets can only be improved or regenerated.", "operation_invalid")
            )
        expected_current_version_id = serializer.validated_data.get("expected_current_version_id")
        if expected_current_version_id is None:
            return self._error_response(
                WidgetError("Reload the reusable widget before updating it.", "generation_conflict")
            )
        try:
            result = start_reusable_widget_generation(
                team_id=self.team_id,
                origin=reusable_widget_origin(request),
                widget_id=self._widget_id(),
                prompt=serializer.validated_data["prompt"],
                model=serializer.validated_data["model"],
                generation_id=serializer.validated_data["generation_id"],
                operation=serializer.validated_data["generation_operation"],
                expected_current_version_id=expected_current_version_id,
                user_id=user.id,
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(WidgetStatusSerializer(result).data, status=202)

    @extend_schema(
        operation_id="reusable_widgets_save_version",
        request=ReusableWidgetReviewRequestSerializer,
        responses={
            200: ReusableWidgetDetailSerializer,
            400: WidgetErrorSerializer,
            404: WidgetErrorSerializer,
            409: WidgetErrorSerializer,
        },
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["POST"], detail=True, url_path="save-version", required_scopes=["notebook:write"])
    def save_version(self, request: Request, **kwargs) -> Response:
        self._require_user()
        user = request.user
        if not isinstance(user, User):
            raise PermissionDenied("A user is required to save a reusable widget version.")
        serializer = ReusableWidgetReviewRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = save_reusable_widget_version(
                team_id=self.team_id,
                origin=reusable_widget_origin(request),
                widget_id=self._widget_id(),
                pending_version_id=serializer.validated_data["pending_version_id"],
                expected_current_version_id=serializer.validated_data["expected_current_version_id"],
                user_id=user.id,
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(ReusableWidgetDetailSerializer(result).data)

    @extend_schema(
        operation_id="reusable_widgets_discard_version",
        request=ReusableWidgetReviewRequestSerializer,
        responses={
            200: ReusableWidgetDetailSerializer,
            404: WidgetErrorSerializer,
            409: WidgetErrorSerializer,
        },
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["POST"], detail=True, url_path="discard-version", required_scopes=["notebook:write"])
    def discard_version(self, request: Request, **kwargs) -> Response:
        self._require_user()
        if not isinstance(request.user, User):
            raise PermissionDenied("A user is required to discard a reusable widget draft.")
        serializer = ReusableWidgetReviewRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = discard_reusable_widget_version(
                team_id=self.team_id,
                user_id=request.user.id if isinstance(request.user, User) else None,
                origin=reusable_widget_origin(request),
                widget_id=self._widget_id(),
                pending_version_id=serializer.validated_data["pending_version_id"],
                expected_current_version_id=serializer.validated_data["expected_current_version_id"],
            )
        except WidgetError as error:
            return self._error_response(error)
        return Response(ReusableWidgetDetailSerializer(result).data)

    @extend_schema(
        operation_id="reusable_widgets_status",
        responses={200: WidgetStatusSerializer, 404: WidgetErrorSerializer, 409: WidgetErrorSerializer},
    )
    @action(methods=["GET"], detail=True, required_scopes=["notebook:read"])
    def status(self, request: Request, **kwargs) -> Response:
        self._require_user()
        try:
            result = get_reusable_widget_status(team_id=self.team_id, widget_id=self._widget_id())
        except WidgetError as error:
            return self._error_response(error)
        return Response(WidgetStatusSerializer(result).data)
