from collections.abc import Callable
from typing import Any, cast

from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_field
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import PathParameter, TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.utils import action
from posthog.exceptions import Conflict
from posthog.models.file_system.file_system_view_log import FileSystemViewLog
from posthog.models.user import User
from posthog.permissions import dashboard_v2_enabled, is_service_auth

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.board_specs.backend.facade.contracts import MAX_BOARD_SPEC_BYTES, BoardSpecInvalid
from products.dashboards.backend.facade import api
from products.dashboards.backend.facade.contracts import (
    BoardDetail,
    BoardListAccess,
    BoardNotFound,
    BoardPanelAccessDenied,
    BoardReadOnly,
    BoardSummary,
    BoardUidTaken,
    BoardVersionConflict,
    BoardVersionNotFound,
)
from products.dashboards.backend.facade.enums import BoardManagedBy


@extend_schema_field({"type": "object", "additionalProperties": True})
class BoardSpecField(serializers.JSONField):
    """A `dashboard-v2` document: `{version: 2, title, tabs: [...]}`. Stored as sent."""

    def to_internal_value(self, data: Any) -> Any:
        if not isinstance(data, dict):
            raise serializers.ValidationError("The board document must be a JSON object.")
        # Before `JSONField`, whose recursive `json.dumps` would crash on a deeply nested document.
        try:
            api.check_board_spec(data)
        except BoardSpecInvalid as error:
            raise serializers.ValidationError(str(error))
        return super().to_internal_value(data)


BOARD_VIEW_TYPE = "dashboard_v2"


def _last_viewed(context: dict[str, Any], board_ids: list[Any]) -> dict[str, Any]:
    request = context.get("request")
    if request is None or not isinstance(request.user, User) or not board_ids:
        return {}
    views = FileSystemViewLog.objects.filter(
        team_id=context["team_id"],
        user_id=request.user.id,
        type=BOARD_VIEW_TYPE,
        ref__in=[str(board_id) for board_id in board_ids],
    )
    return dict(views.values_list("ref", "viewed_at"))


class _BoardListSerializer(serializers.ListSerializer):
    def to_representation(self, data: Any) -> list[Any]:
        rows = list(data)
        # One query for the page's creators, not one per row.
        creator_ids = {row.created_by_id for row in rows if row.created_by_id is not None}
        self.context["creators"] = {user.id: user for user in User.objects.filter(id__in=creator_ids)}
        self.context["last_viewed"] = _last_viewed(self.context, [row.id for row in rows])
        return super().to_representation(rows)


class BoardSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The board's row id. Object access rules on the `dashboard` resource use it.")
    uid = serializers.CharField(help_text="Identifier of the board in URLs. Unique among the project's live boards.")
    title = serializers.CharField(help_text="The document's `title` when it was last saved.")
    tags = serializers.ListField(
        child=serializers.CharField(), help_text="The document's `tags` when it was last saved."
    )
    folder = serializers.CharField(
        allow_blank=True, help_text="The document's `folder`: folder titles separated by `/`. Empty for the top level."
    )
    version = serializers.IntegerField(
        help_text=(
            "Counts saves: starts at 1, and each save adds 1. Send it as `base_version` to refuse a save over a "
            "newer one. Not the document's schema version, which is `spec.version`."
        )
    )
    managed_by = serializers.ChoiceField(
        choices=BoardManagedBy.choices,
        help_text="`native` boards are saved through this API. Other boards are read-only here.",
    )
    template_id = serializers.CharField(allow_null=True, help_text="The template the board was made from, or null.")
    template_version = serializers.IntegerField(
        allow_null=True, help_text="The version of `template_id` the board was made from, or null."
    )
    created_at = serializers.DateTimeField(help_text="When the board was first saved.")
    created_by_id = serializers.IntegerField(allow_null=True, help_text="ID of the user who created the board.")
    last_modified_at = serializers.DateTimeField(help_text="When the board was last saved.")
    last_modified_by_id = serializers.IntegerField(
        allow_null=True, help_text="ID of the user who last saved the board."
    )


class BoardListItemSerializer(BoardSummarySerializer):
    created_by = serializers.SerializerMethodField(help_text="The user who created the board, or null.")
    last_viewed_at = serializers.SerializerMethodField(
        help_text="When the requesting user last opened the board, or null if never."
    )

    class Meta:
        list_serializer_class = _BoardListSerializer

    @extend_schema_field(UserBasicSerializer(allow_null=True))
    def get_created_by(self, board: BoardSummary) -> dict[str, Any] | None:
        user = self.context.get("creators", {}).get(board.created_by_id)
        return UserBasicSerializer(user).data if user else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_viewed_at(self, board: BoardSummary) -> str | None:
        viewed_at = self.context.get("last_viewed", {}).get(str(board.id))
        return serializers.DateTimeField().to_representation(viewed_at) if viewed_at else None


class BoardDetailSerializer(BoardSummarySerializer):
    spec = BoardSpecField(help_text="The whole board document, upgraded to the current schema version.")


class BoardCreateSerializer(serializers.Serializer):
    spec = BoardSpecField(
        help_text=(
            "The board document, at most "
            f"{MAX_BOARD_SPEC_BYTES} bytes. `version` is its schema version, currently 2. It is upgraded to the "
            "current schema version before it is saved. Tiles are not checked, so a broken tile shows as an error "
            "tile, and unknown fields are kept."
        )
    )


class BoardVersionSerializer(serializers.Serializer):
    version = serializers.IntegerField(help_text="The board's `version` after this save.")
    message = serializers.CharField(allow_blank=True, help_text="A note on what the save changed. Often empty.")
    created_at = serializers.DateTimeField(help_text="When this version was saved.")
    created_by_id = serializers.IntegerField(allow_null=True, help_text="ID of the user who saved this version.")


class BoardRestoreSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1, help_text="The saved version whose document to restore.")
    base_version = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="The `version` this restore is based on. A board at another version answers 409.",
    )


class BoardUpdateSerializer(BoardCreateSerializer):
    message = serializers.CharField(
        required=False, allow_blank=True, max_length=1000, help_text="A note on what changed, kept in the history."
    )
    base_version = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text=(
            "The `version` this save is based on. When the board is at another version, nothing is saved and the "
            "response is a 409. Leave it out to save over any version."
        ),
    )


_NOT_FOUND = OpenApiResponse(description="No live board in this project has this uid, or dashboards v2 is off.")
_INVALID = OpenApiResponse(description="The document's schema version is unknown, or it is over the size limit.")
_NO_PRODUCT_ACCESS = OpenApiResponse(description="The document adds or changes a tile of a product you can't view.")
_READ_ONLY = OpenApiResponse(description="The board is built in or managed from code, so it cannot change here.")


def _can_access(team_id: int, user_id: int) -> Callable[[str, int | None], bool]:
    return lambda resource, project: authorization.check(
        resource=Resource(type=ResourceType(resource), project_id=project or team_id),
        action=Action.VIEW,
        subject=Subject(user_id=user_id),
    )


def _panel_denied(error: BoardPanelAccessDenied) -> exceptions.PermissionDenied:
    return exceptions.PermissionDenied(error.message)


def _conflict(error: BoardVersionConflict) -> Conflict:
    return Conflict(
        f"The board is at version {error.current_version}, and this save is based on version "
        f"{error.base_version}. Load the board again and redo the change.",
        code="version_conflict",
    )


class DashboardV2BoardViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Saved `dashboard-v2` boards. Each board is one JSON document."""

    # Boards share the `dashboard` resource: resource-level access to dashboards covers boards too, and an object
    # rule names a board by its row UUID, which never equals a classic dashboard's integer id.
    scope_object = "dashboard"
    scope_object_read_actions = ["list", "retrieve", "versions"]
    scope_object_write_actions = ["create", "update", "destroy", "restore", "undelete"]
    pagination_class = FacadeLimitOffsetPagination
    serializer_class = BoardDetailSerializer
    lookup_field = "uid"
    path_parameters = {"uid": PathParameter(type=str, description="The `uid` of the board.")}

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        # 404, not 403, so a project without the flag cannot tell the endpoint exists.
        if not dashboard_v2_enabled(self.team, request.user):
            raise exceptions.NotFound()
        # Boards belong to the project's root team. A child environment would check its own rules but
        # read and write the root team's rows, so it gets a 404 too.
        if self.team.pk != self.team.project_id:
            raise exceptions.NotFound()

    def read_object(self) -> BoardDetail | None:
        try:
            if self.action == "undelete":
                return api.get_deleted_board(self.team_id, self.kwargs["uid"])
            return api.get_board(self.team_id, self.kwargs["uid"])
        except BoardNotFound:
            return None

    def object_access_ref(self, record: BoardSummary) -> ObjectAccessRef:
        return ObjectAccessRef(
            resource="dashboard", id=str(record.id), team_id=record.team_id, created_by_id=record.created_by_id
        )

    def _list_access(self) -> BoardListAccess | None:
        if is_service_auth(self.request):
            return None
        # Org admins have implicit access to every dashboard, so the list must match retrieve, as for classic ones.
        access = self.user_access_control.list_access_filter("dashboard", include_all_if_admin=True)
        if access is None:
            return None
        return BoardListAccess(
            viewer_id=cast(User, self.request.user).id,
            only_allowed=access.only_allowed,
            allowed_ids=access.allowed_ids,
            blocked_ids=access.blocked_ids,
        )

    @extend_schema(responses={200: BoardListItemSerializer(many=True), 404: _NOT_FOUND})
    def list(self, request: Request, **kwargs: Any) -> Response:
        """List the project's boards, the most recently saved first. Rows leave out the document."""
        return facade_page_response(
            self,
            lambda page: api.list_boards(self.team_id, page, self._list_access()),
            serializer_class=BoardListItemSerializer,
        )

    @validated_request(
        request_serializer=BoardCreateSerializer,
        responses={
            201: OpenApiResponse(response=BoardDetailSerializer),
            400: _INVALID,
            403: _NO_PRODUCT_ACCESS,
            404: _NOT_FOUND,
        },
    )
    def create(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        """Save a document as a new board at version 1."""
        try:
            board = api.create_board(
                self.team_id,
                cast(User, request.user).id,
                request.validated_data["spec"],
                can_access=_can_access(self.team_id, cast(User, request.user).id),
            )
        except BoardSpecInvalid as error:
            raise exceptions.ValidationError({"spec": str(error)}, code="invalid_spec")
        except BoardPanelAccessDenied as error:
            raise _panel_denied(error)
        return Response(BoardDetailSerializer(board).data, status=status.HTTP_201_CREATED)

    @extend_schema(responses={200: BoardDetailSerializer, 404: _NOT_FOUND})
    def retrieve(self, request: Request, uid: str, **kwargs: Any) -> Response:
        """Get a board with its document."""
        return Response(BoardDetailSerializer(self.get_object()).data)

    @validated_request(
        request_serializer=BoardUpdateSerializer,
        responses={
            200: OpenApiResponse(response=BoardDetailSerializer),
            400: _INVALID,
            403: _READ_ONLY,
            404: _NOT_FOUND,
            409: OpenApiResponse(description="The board is not at `base_version`. Nothing was saved."),
        },
    )
    def update(self, request: ValidatedRequest, uid: str, **kwargs: Any) -> Response:
        """Replace a board's document and add 1 to its version."""
        self.get_object()
        try:
            board = api.update_board(
                self.team_id,
                uid,
                cast(User, request.user).id,
                request.validated_data["spec"],
                request.validated_data.get("base_version"),
                request.validated_data.get("message", ""),
                can_access=_can_access(self.team_id, cast(User, request.user).id),
            )
        except BoardSpecInvalid as error:
            raise exceptions.ValidationError({"spec": str(error)}, code="invalid_spec")
        except BoardPanelAccessDenied as error:
            raise _panel_denied(error)
        except BoardNotFound:
            raise exceptions.NotFound()
        except BoardReadOnly:
            raise exceptions.PermissionDenied("This board is read-only.")
        except BoardVersionConflict as error:
            raise _conflict(error)
        return Response(BoardDetailSerializer(board).data)

    @extend_schema(responses={200: BoardVersionSerializer(many=True), 404: _NOT_FOUND})
    @action(methods=["GET"], detail=True)
    def versions(self, request: Request, uid: str, **kwargs: Any) -> Response:
        """List a board's saved versions, newest first. Every save adds one, and the 50 newest are kept."""
        self.get_object()
        try:
            return facade_page_response(
                self,
                lambda page: api.list_board_versions(self.team_id, uid, page),
                serializer_class=BoardVersionSerializer,
            )
        except BoardNotFound:
            raise exceptions.NotFound()

    @validated_request(
        request_serializer=BoardRestoreSerializer,
        responses={
            200: OpenApiResponse(response=BoardDetailSerializer),
            403: _READ_ONLY,
            404: _NOT_FOUND,
            409: OpenApiResponse(description="The board is not at `base_version`. Nothing was saved."),
        },
    )
    @action(methods=["POST"], detail=True)
    def restore(self, request: ValidatedRequest, uid: str, **kwargs: Any) -> Response:
        """Save an earlier version's document as the board's next version. History is never rewritten."""
        self.get_object()
        try:
            board = api.restore_board(
                self.team_id,
                uid,
                cast(User, request.user).id,
                request.validated_data["version"],
                request.validated_data.get("base_version"),
                can_access=_can_access(self.team_id, cast(User, request.user).id),
            )
        except (BoardNotFound, BoardVersionNotFound):
            raise exceptions.NotFound()
        except BoardPanelAccessDenied as error:
            raise _panel_denied(error)
        except BoardReadOnly:
            raise exceptions.PermissionDenied("This board is read-only.")
        except BoardVersionConflict as error:
            raise _conflict(error)
        return Response(BoardDetailSerializer(board).data)

    @extend_schema(responses={204: None, 403: _READ_ONLY, 404: _NOT_FOUND})
    def destroy(self, request: Request, uid: str, **kwargs: Any) -> Response:
        """Delete a board. Its uid can then be reused. `undelete` brings it back."""
        self.get_object()
        try:
            api.delete_board(self.team_id, uid, cast(User, request.user).id)
        except BoardNotFound:
            raise exceptions.NotFound()
        except BoardReadOnly:
            raise exceptions.PermissionDenied("This board is read-only.")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        responses={
            200: BoardDetailSerializer,
            404: OpenApiResponse(description="No deleted board in this project has this uid."),
            409: OpenApiResponse(description="A live board already has this uid. Nothing was changed."),
        },
    )
    @action(methods=["POST"], detail=True)
    def undelete(self, request: Request, uid: str, **kwargs: Any) -> Response:
        """Bring back the most recently deleted board with this uid, with its document and history."""
        checked = self.get_object()
        try:
            board = api.undelete_board(self.team_id, uid, checked.id, cast(User, request.user).id)
        except BoardNotFound:
            raise exceptions.NotFound()
        except BoardUidTaken:
            raise Conflict("A live board already has this uid.", code="uid_taken")
        return Response(BoardDetailSerializer(board).data)
