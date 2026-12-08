import json
import hashlib
from collections import Counter
from collections.abc import Sequence
from typing import Any, cast
from uuid import UUID

from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase
from django.utils.cache import get_conditional_response
from django.views.decorators.clickjacking import xframe_options_exempt

import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle, SimpleRateThrottle
from rest_framework.utils.urls import replace_query_param

from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import PathParameter, TeamAndOrgViewSetMixin
from posthog.auth import OAuthAccessTokenAuthentication, SessionAuthentication, WorkloadAccessTokenAuthentication
from posthog.event_usage import report_user_action
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, log_activity
from posthog.models.user import User
from posthog.oauth_provenance import is_sandbox_oauth_request
from posthog.permissions import AccessControlPermission, APIScopePermission, TeamMemberAccessPermission, is_service_auth
from posthog.storage.object_storage import ObjectStorageError

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.facade.user_access_control import AccessControlLevel
from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.canvas.backend.facade import api as canvas_api
from products.canvas.backend.facade.api import (
    apply_layout_ops,
    apply_source_edits,
    blocks_session_action,
    canvas_actions_disabled,
    canvas_connectors_enabled,
    connector_listings,
    create_canvas_sandbox_document_url,
    has_errors,
    native_connector_listings,
    render_canvas_artifact,
    render_canvas_sandbox_document,
    subtract_preexisting_diagnostics,
    validate_layout,
    validate_layout_references,
    validate_source_project,
)
from products.canvas.backend.facade.contracts import (
    CanvasBuildCapacityExceeded,
    CanvasBuildNotFoundError,
    CanvasCapabilityWideningDenied,
    CanvasFieldChange,
    CanvasNotFoundError,
    CanvasPinnedVersionDenied,
    CanvasRecord,
    CanvasRequestRejected,
    CanvasStateNotFoundError,
    CanvasVersionConflict,
    CanvasVersionNotFoundError,
    CanvasViewer,
)
from products.canvas.backend.facade.enums import CANVAS_BUILD_STATUS_READY, CANVAS_KIND_GRID, CANVAS_KINDS, CanvasAccess
from products.canvas.backend.presentation.serializers import (
    CanvasActionInvokeSerializer,
    CanvasActionResultSerializer,
    CanvasActionsResponseSerializer,
    CanvasAgentRequestResultSerializer,
    CanvasAgentRequestSerializer,
    CanvasBuildActionSerializer,
    CanvasBuildSerializer,
    CanvasBuildsResponseSerializer,
    CanvasCommentDetailQuerySerializer,
    CanvasCommentDetailSerializer,
    CanvasCommentsQuerySerializer,
    CanvasCommentsResponseSerializer,
    CanvasConnectorCallResultSerializer,
    CanvasConnectorCallSerializer,
    CanvasConnectorsResponseSerializer,
    CanvasCreateSerializer,
    CanvasCreatorRequiredCode,
    CanvasCreatorRequiredSerializer,
    CanvasDraftSerializer,
    CanvasErrorReportResultSerializer,
    CanvasFixRequestResultSerializer,
    CanvasLayoutPatchSerializer,
    CanvasLayoutPublishResponseSerializer,
    CanvasLayoutPublishSerializer,
    CanvasLayoutWithComponentsResponseSerializer,
    CanvasPromoteSerializer,
    CanvasPublishConflictSerializer,
    CanvasPublishCurrentVersionSerializer,
    CanvasReportErrorSerializer,
    CanvasRequestFixSerializer,
    CanvasRevertSerializer,
    CanvasSerializer,
    CanvasSourceDraftResponseSerializer,
    CanvasSourceDraftSerializer,
    CanvasSourceEditOp,
    CanvasSourceEditSerializer,
    CanvasSourceInvalidSerializer,
    CanvasSourcePublishResponseSerializer,
    CanvasSourcePublishSerializer,
    CanvasSourceResponseSerializer,
    CanvasStateEntrySerializer,
    CanvasStateQuerySerializer,
    CanvasStateResponseSerializer,
    CanvasStateSetSerializer,
    CanvasStateValueQuerySerializer,
    CanvasStateValueResponseSerializer,
    CanvasSummarySerializer,
    CanvasToolInvokeSerializer,
    CanvasToolResultSerializer,
    CanvasUpdateSerializer,
    CanvasValidateRequestSerializer,
    CanvasValidateResponseSerializer,
    CanvasVersionSerializer,
    CanvasViewResponseSerializer,
    canvas_url,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.access import code_access_required_response

logger = structlog.get_logger(__name__)


@xframe_options_exempt
def canvas_artifact(request: HttpRequest, token: str, artifact_path: str) -> HttpResponse:
    result = render_canvas_artifact(
        host=request.get_host(),
        token=token,
        artifact_path=artifact_path,
        if_none_match=request.headers.get("If-None-Match"),
    )
    response = HttpResponse(result.body, status=result.status_code)
    for name, value in result.headers.items():
        response[name] = value
    return response


@xframe_options_exempt
def canvas_sandbox_document(request: HttpRequest, content_hash: str) -> HttpResponse:
    result = render_canvas_sandbox_document(host=request.get_host(), content_hash=content_hash)
    if result is None:
        raise Http404
    response = HttpResponse(result.body, status=result.status_code)
    for name, value in result.headers.items():
        response[name] = value
    return response


def _capacity_response() -> Response:
    return Response(
        {"detail": "Canvas build capacity is temporarily exhausted. Try again shortly."},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


def _edit_operation_properties(operations: Sequence[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(operation["op"] for operation in operations)
    return {
        "operation_count": len(operations),
        **{f"{op}_operation_count": counts[op] for op in CanvasSourceEditOp.values},
    }


def _conflict_response(error: CanvasVersionConflict) -> Response:
    return Response(
        {
            "detail": "The canvas changed since it was read (a concurrent publish or a revert). "
            "Re-fetch the canvas source, re-apply the edits, and publish again.",
            "code": "version_conflict",
            "current_version_id": error.current_version_id,
        },
        status=status.HTTP_409_CONFLICT,
    )


def _widening_denied_response(error: CanvasCapabilityWideningDenied) -> Response:
    return Response(
        {
            "detail": "Only the canvas creator can add capabilities. Ask the creator to publish this change, "
            "or publish it without the added capabilities.",
            "code": CanvasCreatorRequiredCode.CAPABILITY_WIDENING,
            "capability_widening": error.widening,
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _pinned_version_denied_response(error: CanvasPinnedVersionDenied) -> Response:
    return Response(
        {
            "detail": "Only a component's creator can pin a version other than its live version. "
            'Place these components on "latest" or their live version.',
            "code": CanvasCreatorRequiredCode.PINNED_VERSION,
            "components": error.component_ids,
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _invalid_response(diagnostics: list[dict[str, Any]]) -> Response:
    return Response(
        {
            "detail": "The source project failed validation; fix the error diagnostics and publish again.",
            "code": "invalid_source_project",
            "diagnostics": diagnostics,
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


def _state_rejection() -> Response:
    return Response(
        {"detail": "Canvas state is a viewer surface; sandbox tokens cannot use it."},
        status=status.HTTP_403_FORBIDDEN,
    )


def _grid_rejection(canvas: CanvasRecord) -> Response | None:
    """Reject file-source reads/writes on a grid canvas, whose source is a layout document."""
    if canvas.kind != CANVAS_KIND_GRID:
        return None
    return _wrong_kind_response(
        "Grid canvases are compositions of components; use the layout endpoints, not file source."
    )


def _layout_diagnostics(team_id: int, user_id: int | None, layout: dict[str, Any]) -> list[dict[str, Any]]:
    diagnostics = validate_layout(layout)
    if has_errors(diagnostics):
        return diagnostics
    return [*diagnostics, *validate_layout_references(team_id, user_id, layout)]


def _non_grid_rejection(canvas: CanvasRecord) -> Response | None:
    """Reject layout reads/writes on canvases whose source is a file project."""
    if canvas.kind == CANVAS_KIND_GRID:
        return None
    return _wrong_kind_response(
        "Only grid canvases have a layout; freeform and component canvases publish source projects."
    )


def _canvas_etag(*parts: Any) -> str:
    seed = "|".join("" if part is None else str(part) for part in parts)
    return '"' + hashlib.sha256(seed.encode()).hexdigest() + '"'


def _with_revalidation_headers(response: HttpResponseBase, etag: str) -> HttpResponseBase:
    # no-cache means "store, but revalidate every time": polling clients that
    # send If-None-Match pay a hash comparison instead of a full body.
    response["ETag"] = etag
    response["Cache-Control"] = "private, no-cache"
    return response


def _conditional_response(request: Request, payload: dict[str, Any]) -> HttpResponseBase:
    """The payload with a content ETag, or 304 when the client already has it.

    get_conditional_response (not a string compare) matches weak validators
    too, so a proxy or middleware that weakens the ETag cannot silently break
    the 304 path."""
    etag = _canvas_etag(json.dumps(payload, sort_keys=True, default=str))
    not_modified = get_conditional_response(request._request, etag=etag)
    if not_modified is not None:
        return _with_revalidation_headers(not_modified, etag)
    return _with_revalidation_headers(Response(payload), etag)


def _activity_changes(changes: list[CanvasFieldChange]) -> list[Change]:
    return [
        Change(type="Canvas", action="changed", field=change.field, before=change.before, after=change.after)
        for change in changes
    ]


def _wrong_kind_response(detail: str) -> Response:
    return Response({"detail": detail, "code": "wrong_canvas_kind"}, status=status.HTTP_400_BAD_REQUEST)


def _authoring_task_rejection(outcome: str) -> Response | None:
    if outcome == "not_found":
        return Response(
            {"detail": "The authoring task for this canvas no longer exists."},
            status=status.HTTP_409_CONFLICT,
        )
    if outcome == "organization_deactivated":
        return Response(
            {
                "detail": "Your organization has been deactivated. Contact PostHog support if you think this is a mistake."
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    if outcome == "quota_exhausted":
        return Response(
            {"detail": "The team's compute quota is exhausted; retry later."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    if outcome == "task_done":
        return Response({"detail": str(tasks_facade.TaskDoneError())}, status=status.HTTP_409_CONFLICT)
    if outcome == "run_in_progress":
        return Response({"detail": str(tasks_facade.TaskRunAlreadyLiveError())}, status=status.HTTP_409_CONFLICT)
    return None


class CanvasStateWriteThrottle(SimpleRateThrottle):
    """Per viewer per canvas. State writes are interaction-driven app data, so
    the ceiling is generous — it exists to stop a canvas render loop from
    hammering the table, not to meter normal use."""

    scope = "canvas_state_write"
    rate = "240/min"

    def get_cache_key(self, request: Request, view: Any) -> str:
        ident = request.user.pk if request.user and request.user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": f"{ident}:{view.kwargs.get('pk')}"}


class CanvasActionInvokeThrottle(CanvasStateWriteThrottle):
    """Tighter than state writes: every invocation is a real PostHog write."""

    scope = "canvas_action_invoke"
    rate = "60/min"


class CanvasToolInvokeThrottle(CanvasStateWriteThrottle):
    """Shares the action ceiling: a tool call is a real PostHog read or write as the viewer."""

    scope = "canvas_tool_invoke"
    rate = "60/min"


class CanvasConnectorCallThrottle(CanvasStateWriteThrottle):
    scope = "canvas_connector_call"
    rate = "120/min"


class CanvasAccessMixin(TeamAndOrgViewSetMixin):
    """Team, channel, and sandbox visibility rules shared by every canvas-like resource."""

    def _viewer(self) -> CanvasViewer:
        user = self._request_user()
        return CanvasViewer(
            team_id=self.team_id,
            user_id=user.id if user else None,
            sandboxed=self._is_sandbox_authenticated(self.request),
            sandbox_task_id=self._sandbox_task_id(self.request),
        )

    def _request_user(self) -> User | None:
        """The requesting real user, or None for anonymous/service principals."""
        user = self.request.user
        return user if isinstance(user, User) else None

    def _request_user_id(self) -> int | None:
        user = self._request_user()
        return user.id if user else None

    @staticmethod
    def _request_task_id(request: Request) -> UUID | None:
        """The publishing task's id, when the sandbox stamped one on the call."""
        raw_task_id = (request.headers.get("X-PostHog-Task-Id") or "").strip()
        try:
            return UUID(raw_task_id)
        except ValueError:
            return None

    def _sandbox_task_id(self, request: Request) -> UUID | None:
        """Return the calling sandbox's task when its header matches the OAuth binding."""
        task_id = self._request_task_id(request)
        if task_id is None or not self._is_sandbox_authenticated(request):
            return None
        authenticator = cast(OAuthAccessTokenAuthentication, request.successful_authenticator)
        if authenticator.access_token.sandbox_task_id != task_id:
            return None
        return task_id if tasks_facade.task_exists(task_id, self.team_id) else None

    @staticmethod
    def _is_sandbox_authenticated(request: Request) -> bool:
        return is_sandbox_oauth_request(request)

    def _validate_sandbox_channel(self, channel_id: UUID, task_id: UUID | None) -> None:
        if not self._is_sandbox_authenticated(self.request):
            return
        task_channel_id = tasks_facade.task_channel_id(task_id, self.team_id) if task_id else None
        if task_channel_id != channel_id:
            # Naming the right channel lets the agent recover in one step
            # and tell the user where the canvas will actually land.
            hint = f' Use the task\'s channel "{task_channel_id}".' if task_channel_id else ""
            raise PermissionDenied(f"This sandbox can file canvases only in its task's space.{hint}")


CANVAS_LIST_ORDERINGS = ["-created_at", "-updated_at"]


def _state_page_links(request: Request, query: dict[str, Any], result: dict[str, Any]) -> dict[str, str | None]:
    """The `next` and `previous` URLs of one canvas state page."""
    url = request.build_absolute_uri()
    next_link = None
    if query.get("cursor") is not None and result["next_cursor"] is not None:
        next_link = replace_query_param(url, "cursor", result["next_cursor"])
    elif result["next_offset"] is not None:
        next_link = replace_query_param(url, "offset", result["next_offset"])
    limit = query.get("limit")
    offset = query["offset"]
    previous_link = None
    if query.get("cursor") is None and limit is not None and offset > 0:
        previous_link = replace_query_param(url, "offset", max(0, offset - limit))
    return {"next": next_link, "previous": previous_link}


class CanvasViewerAccessPermission(AccessControlPermission):
    """Viewer access for the calls a canvas makes while someone uses it, which the canvas:write
    scope would otherwise map to editor."""

    def _get_required_access_level(self, request: Request, view: Any) -> AccessControlLevel:
        return "viewer"


class CanvasViewSet(CanvasAccessMixin, AccessControlViewSetMixin, viewsets.GenericViewSet):
    """Canvases: agent-built sandboxed browser apps, filed into channels.

    Source is versioned per publish and built server-side; the canvas app
    renders the published build's artifact from the isolated artifact origin.
    """

    scope_object = "canvas"
    # The facade reads canvases; the viewset holds no queryset.
    queryset = None
    path_parameters = {
        "pk": PathParameter(type=UUID, description="A UUID string identifying this canvas."),
        "root_comment_id": UUID,
    }
    serializer_class = CanvasSerializer
    pagination_class = FacadeLimitOffsetPagination
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]
    scope_object_read_actions = [
        "list",
        "retrieve",
        "source",
        "versions",
        "drafts",
        "builds",
        "validate",
        "state",
        "state_value",
        "send_access",
        "layout",
        "connectors",
        "view",
        "comments",
        "comment",
    ]
    scope_object_write_actions = [
        "create",
        "partial_update",
        "destroy",
        "publish",
        "publish_current_version",
        "edit",
        "draft",
        "promote",
        "revert",
        "build_action",
        "report_error",
        "request_fix",
        "set_state",
        "invoke_action",
        "invoke_tool",
        "call_connector",
        "request_agent",
        "publish_layout",
        "patch_layout",
        "home",
    ]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if (
            isinstance(request.successful_authenticator, SessionAuthentication)
            and isinstance(request.user, User)
            and blocks_session_action(self.action, request.data if self.action == "partial_update" else None)
        ):
            raise PermissionDenied("Create and edit canvases through the PostHog MCP server.")

    def get_throttles(self) -> list[BaseThrottle]:
        # On top of the defaults, not instead of them: the per-canvas key must
        # not let a caller rotate canvases past the project-wide limits.
        if self.action == "set_state":
            return [*super().get_throttles(), CanvasStateWriteThrottle()]
        if self.action == "invoke_action":
            return [*super().get_throttles(), CanvasActionInvokeThrottle()]
        if self.action == "invoke_tool":
            return [*super().get_throttles(), CanvasToolInvokeThrottle()]
        if self.action == "call_connector":
            return [*super().get_throttles(), CanvasConnectorCallThrottle()]
        return super().get_throttles()

    # Writes a viewer makes while using the app, not changes to the canvas itself. A canvas
    # made view-only must keep working for its viewers, so these need viewer access to it.
    # Each action still runs its own checks: declared capabilities, the viewer's scopes on the
    # target resource, and request_fix's authoring-task owner.
    _VIEWER_WRITE_ACTIONS = {
        "set_state",
        "invoke_action",
        "invoke_tool",
        "call_connector",
        "report_error",
        "request_fix",
        "request_agent",
    }

    def dangerously_get_permissions(self) -> list[BasePermission]:
        if self.action not in self._VIEWER_WRITE_ACTIONS:
            raise NotImplementedError()
        return [
            IsAuthenticated(),
            APIScopePermission(),
            CanvasViewerAccessPermission(),
            TeamMemberAccessPermission(),
        ]

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Invoking a verb writes the target resource, so a scoped credential
        # must hold that resource's scope — canvas:write alone is not consent
        # to create tasks or annotations.
        action = getattr(view, "action", None)
        if action == "invoke_tool":
            tool = request.data.get("tool") if isinstance(request.data, dict) else None
            return canvas_api.tool_required_scopes(tool) if isinstance(tool, str) else None
        if action != "invoke_action":
            return super().dangerously_get_required_scopes(request, view)
        verb = request.data.get("verb") if isinstance(request.data, dict) else None
        return canvas_api.action_required_scopes(verb) if isinstance(verb, str) else None

    # Content writes. Every member who can see a canvas in a public space may
    # publish a new version of it, unless the canvas's access rules give them
    # viewer access only (AccessControlPermission maps these to editor). In a
    # private space it takes the creator or an editor grant on the canvas. A canvas
    # in a personal space is only visible to its owner, so the creator rule is
    # implied there. partial_update is in
    # this set because a member must record their own generation task on the
    # canvas; every other metadata field stays creator-only (see partial_update).
    _EDITOR_ACTIONS = {
        "partial_update",
        "publish",
        "publish_current_version",
        "edit",
        "draft",
        "promote",
        "revert",
        "build_action",
        "publish_layout",
        "patch_layout",
    }
    _CREATOR_ONLY_ACTIONS = {"destroy"}
    _NON_CREATOR_UPDATE_FIELDS = {"generation_task_id"}

    def _access(self) -> CanvasAccess:
        """The access mode of the current action, which decides the canvases it may reach."""
        if self.action in self.scope_object_read_actions:
            return CanvasAccess.READ
        if self.action == "set_state":
            return CanvasAccess.STATE
        if self.action in self._EDITOR_ACTIONS:
            return CanvasAccess.EDIT
        if self.action in self._CREATOR_ONLY_ACTIONS:
            return CanvasAccess.DELETE
        return CanvasAccess.WRITE

    def read_object(self) -> CanvasRecord | None:
        try:
            return canvas_api.get_canvas(self._viewer(), self._access(), self.kwargs["pk"])
        except CanvasNotFoundError:
            return None

    def object_access_ref(self, record: CanvasRecord) -> ObjectAccessRef:
        return ObjectAccessRef(
            resource="canvas", id=str(record.id), team_id=record.team_id, created_by_id=record.created_by_id
        )

    def _canvas(self) -> CanvasRecord:
        """The canvas in the URL, or 404 when the current action may not reach it, or 403 below the required level."""
        return self.get_object()

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "channel", OpenApiTypes.UUID, required=False, description="Only return canvases in this channel."
            ),
            OpenApiParameter(
                "kind",
                OpenApiTypes.STR,
                required=False,
                enum=CANVAS_KINDS,
                description="Only return canvases of this kind. kind=component lists the component store.",
            ),
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                required=False,
                description="Only return canvases whose name or description contains this text (case-insensitive).",
            ),
            OpenApiParameter(
                "created_by",
                OpenApiTypes.UUID,
                required=False,
                description="Only return canvases created by the user with this UUID.",
            ),
            OpenApiParameter(
                "ordering",
                OpenApiTypes.STR,
                required=False,
                enum=CANVAS_LIST_ORDERINGS,
                description="Sort order. -created_at (default) puts the newest canvases first. "
                "-updated_at puts the most recently changed canvases first.",
            ),
        ]
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        viewer = self._viewer()
        filters: dict[str, Any] = {
            "channel_id": request.query_params.get("channel"),
            "kind": request.query_params.get("kind"),
            "search": request.query_params.get("search"),
            "created_by": request.query_params.get("created_by"),
            # Service credentials skip access-control filtering, as the model viewset list did.
            "user_access_control": None if is_service_auth(request) else self.user_access_control,
            "include_all_if_admin": request.query_params.get("admin_include_all") == "true",
        }
        requested_ordering = request.query_params.get("ordering")
        ordering = requested_ordering if requested_ordering in CANVAS_LIST_ORDERINGS else None
        return facade_page_response(
            self,
            lambda page: canvas_api.list_canvases(viewer, page=page, ordering=ordering, **filters),
            serializer_class=CanvasSerializer,
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(CanvasSerializer(self._canvas(), context=self.get_serializer_context()).data)

    @extend_schema(
        operation_id="canvases_create",
        request=CanvasCreateSerializer,
        responses={
            201: CanvasSerializer,
            403: OpenApiResponse(description="The sandbox token is not bound to this task or space."),
        },
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Create a new, empty canvas in a channel; give it source by publishing a project."""
        payload = CanvasCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        channel_id = payload.validated_data["channel_id"]
        user = self._request_user()
        # The facade's visibility rule, not a bare team filter: filing into
        # someone else's personal channel must be refused here too.
        if not tasks_facade.channel_exists(self.team_id, channel_id, user.id if user else None):
            return Response({"detail": "Channel not found in this team."}, status=status.HTTP_400_BAD_REQUEST)
        sandbox_task_id = self._sandbox_task_id(request)
        self._validate_sandbox_channel(channel_id, sandbox_task_id)
        canvas = canvas_api.create_canvas(
            team_id=self.team_id,
            user_id=user.id if user else None,
            channel_id=channel_id,
            name=payload.validated_data["name"],
            kind=payload.validated_data["kind"],
            description=payload.validated_data["description"],
            template_id=payload.validated_data["template_id"],
            # A sandbox-created canvas is its task's deliverable: bind
            # the two at birth so the client can show the run on the
            # canvas and nest the task under it — composer-initiated
            # generations have no client-side create to record it.
            generation_task_id=sandbox_task_id,
        )
        self._log_canvas_activity(canvas, "created", Detail(name=canvas.name))
        self._report_canvas_action(
            "canvas created",
            canvas,
            kind=canvas.kind,
            template_id=canvas.template_id,
            is_sandbox_created=canvas.generation_task_id is not None,
        )
        return Response(
            CanvasSerializer(canvas, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(
        operation_id="canvases_partial_update",
        request=CanvasUpdateSerializer,
        responses={
            200: CanvasSerializer,
            403: OpenApiResponse(
                description="Only the canvas creator can change the name, description, space, or pin state."
            ),
        },
    )
    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Update canvas metadata, including the space it belongs to."""
        canvas = self._canvas()
        payload = CanvasUpdateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        requester = self._request_user()
        is_creator = requester is not None and canvas.created_by_id == requester.id
        if not is_creator and set(data) - self._NON_CREATOR_UPDATE_FIELDS:
            return Response(
                {"detail": "Only the canvas creator can rename, move, pin, or describe it."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if "channel_id" in data:
            channel_id = data["channel_id"]
            if not tasks_facade.channel_exists(self.team_id, channel_id, requester.id if requester else None):
                return Response({"detail": "Channel not found in this team."}, status=status.HTTP_400_BAD_REQUEST)
            self._validate_sandbox_channel(channel_id, self._sandbox_task_id(request))
        if "generation_task_id" in data:
            task_id = data["generation_task_id"]
            if task_id is not None and (
                requester is None or not tasks_facade.task_owned_by_user(task_id, self.team_id, requester.id)
            ):
                return Response({"detail": "Task not found in this team."}, status=status.HTTP_400_BAD_REQUEST)
        result = canvas_api.update_canvas(self.team_id, canvas.id, dict(data))
        if result.changes:
            self._log_canvas_activity(
                result.canvas, "updated", Detail(name=result.canvas.name, changes=_activity_changes(result.changes))
            )
        return Response(CanvasSerializer(result.canvas, context=self.get_serializer_context()).data)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        canvas = canvas_api.delete_canvas(self.team_id, self._canvas().id)
        self._log_canvas_activity(canvas, "deleted", Detail(name=canvas.name))
        self._report_canvas_action("canvas deleted", canvas)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        operation_id="canvases_source_retrieve",
        responses={200: CanvasSourceResponseSerializer},
        request=None,
        parameters=[
            OpenApiParameter(
                name="version_id",
                type=str,
                required=False,
                description="Read this historical source version instead of the head (for version browsing).",
            )
        ],
    )
    @action(methods=["GET"], detail=True)
    def source(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Read the canvas's source project and its `current_version_id`.

        Always call this before editing: edit the returned files, then publish
        the complete project passing the returned version id as
        `expected_current_version_id` so concurrent edits are not overwritten.
        `?version_id=` reads a historical version instead of the head.
        """
        canvas = self._canvas()
        rejection = _grid_rejection(canvas)
        if rejection is not None:
            return rejection
        try:
            project = canvas_api.read_source(self.team_id, canvas.id, request.query_params.get("version_id"))
        except CanvasVersionNotFoundError:
            return Response({"detail": "Version not found for this canvas."}, status=status.HTTP_404_NOT_FOUND)
        except ObjectStorageError:
            return Response(
                {"detail": "The canvas's source is temporarily unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        response = {
            "canvas": CanvasSummarySerializer(canvas).data,
            "project": project,
            "current_version_id": (str(canvas.current_source_version_id) if canvas.current_source_version_id else None),
        }
        return Response(response)

    @extend_schema(
        operation_id="canvases_view_retrieve",
        responses={
            200: CanvasViewResponseSerializer,
            304: OpenApiResponse(description="Not modified — the client's cached view payload is current."),
        },
        request=None,
    )
    @action(methods=["GET"], detail=True)
    def view(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """Everything needed to open the canvas, in one round trip.

        Returns the record, the live build (with its signed artifact URL), and —
        only when there is nothing built to render — the head source project
        (freeform/component) or the layout document (grid). Send the response's
        ETag back as If-None-Match to revalidate without a body.
        """
        # Check access before open_canvas reads object storage.
        canvas = self._canvas()
        try:
            opened = canvas_api.open_canvas(self._viewer(), canvas.id)
        except CanvasNotFoundError:
            raise NotFound()
        instance: dict[str, Any] = {
            "canvas": opened.canvas,
            "published_build": opened.published_build,
            "current_version_id": opened.current_version_id,
            "has_active_build": opened.has_active_build,
            "source": opened.source,
            "layout": opened.layout,
            "sandbox_document_url": create_canvas_sandbox_document_url(),
        }
        if opened.component_lifecycles is not None:
            instance["component_lifecycles"] = opened.component_lifecycles
        payload = CanvasViewResponseSerializer(instance=instance, context=self.get_serializer_context()).data
        if opened.degraded:
            # A payload missing its source/layout must not revalidate as
            # current after storage recovers: no validator, no caching.
            response = Response(payload)
            response["Cache-Control"] = "private, no-store"
            return response
        return _conditional_response(request, payload)

    @extend_schema(
        operation_id="canvases_versions_retrieve",
        responses={200: CanvasVersionSerializer(many=True)},
        request=None,
    )
    @action(methods=["GET"], detail=True)
    def versions(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """The canvas's published source-version history, newest first (metadata only).

        Drafts are excluded: they are staged versions that have never been the
        head, so they are not part of the undo/revert timeline. Fetch a draft's
        files with `source?version_id=` to preview it before promoting.
        """
        versions = canvas_api.list_versions(self.team_id, self._canvas().id)
        page = self.paginate_queryset(versions)
        if page is not None:
            return self.get_paginated_response(CanvasVersionSerializer(page, many=True).data)
        return Response(CanvasVersionSerializer(versions, many=True).data)

    @extend_schema(
        operation_id="canvases_comments_list",
        parameters=[CanvasCommentsQuerySerializer],
        responses=CanvasCommentsResponseSerializer,
    )
    @action(methods=["GET"], detail=True, url_path="comments", required_scopes=["canvas:read", "comment:read"])
    def comments(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """The comment threads on this canvas, newest first. Open threads only unless include_resolved is set."""
        params = CanvasCommentsQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        canvas = self._canvas()
        try:
            page = tasks_facade.list_canvas_comments(
                team_id=self.team_id,
                canvas_id=canvas.id,
                canvas_name=canvas.name,
                include_resolved=params.validated_data["include_resolved"],
                limit=params.validated_data["limit"],
                cursor=params.validated_data.get("cursor"),
            )
        except ValueError:
            raise ValidationError({"cursor": "Invalid cursor."}) from None
        return Response(CanvasCommentsResponseSerializer(page).data)

    @extend_schema(
        operation_id="canvases_comments_retrieve",
        parameters=[CanvasCommentDetailQuerySerializer],
        responses=CanvasCommentDetailSerializer,
    )
    @action(
        methods=["GET"],
        detail=True,
        url_path=r"comments/(?P<root_comment_id>[^/.]+)",
        required_scopes=["canvas:read", "comment:read"],
    )
    def comment(self, request: Request, *args: Any, root_comment_id: UUID, **kwargs: Any) -> Response:
        """One comment thread on this canvas: the root comment and its replies, oldest first."""
        params = CanvasCommentDetailQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        canvas = self._canvas()
        try:
            thread = tasks_facade.retrieve_canvas_comment(
                team_id=self.team_id,
                canvas_id=canvas.id,
                canvas_name=canvas.name,
                comment_id=root_comment_id,
                limit=params.validated_data["limit"],
                cursor=params.validated_data.get("cursor"),
                content_comment_id=params.validated_data.get("comment_id"),
                content_offset=params.validated_data["content_offset"],
            )
        except ValueError:
            raise ValidationError({"cursor": "Invalid cursor."}) from None
        if thread is None:
            raise NotFound()
        return Response(CanvasCommentDetailSerializer(thread).data)

    @extend_schema(
        operation_id="canvases_validate_create",
        request=CanvasValidateRequestSerializer,
        responses={200: CanvasValidateResponseSerializer},
    )
    @action(methods=["POST"], detail=True)
    def validate(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Validate a candidate source project without publishing it. Side-effect free."""
        canvas = self._canvas()
        payload = CanvasValidateRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        diagnostics = validate_source_project(payload.validated_data["project"], kind=canvas.kind)
        return Response({"valid": not has_errors(diagnostics), "diagnostics": diagnostics})

    @extend_schema(
        operation_id="canvases_publish_current_version_create",
        request=CanvasPublishCurrentVersionSerializer,
        responses={
            200: CanvasBuildSerializer,
            409: OpenApiResponse(
                response=CanvasPublishConflictSerializer,
                description="The canvas moved past expected_current_version_id.",
            ),
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
        },
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["POST"], detail=True, url_path="publish-current-version")
    def publish_current_version(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Queue a build for the current source version without changing source or metadata."""
        canvas = self._canvas()
        rejection = _grid_rejection(canvas)
        if rejection is not None:
            return rejection
        payload = CanvasPublishCurrentVersionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            moved = canvas_api.publish_current_version(
                self.team_id,
                canvas.id,
                payload.validated_data["expected_current_version_id"],
                user_id=self._request_user_id(),
                was_impersonated=is_impersonated(request),
            )
        except CanvasVersionConflict as conflict:
            return _conflict_response(conflict)
        except CanvasBuildCapacityExceeded:
            return _capacity_response()
        self._report_canvas_action(
            "canvas published",
            moved.canvas,
            version_id=str(moved.build.source_version_id),
            first_publish=False,
            is_sandbox_publish=self._sandbox_task_id(request) is not None,
        )
        return Response(CanvasBuildSerializer(moved.build).data)

    @extend_schema(
        operation_id="canvases_publish_create",
        request=CanvasSourcePublishSerializer,
        responses={
            200: CanvasSourcePublishResponseSerializer,
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The caller is not the canvas creator and either supplied a name or added capabilities. "
                "Adding capabilities carries code capability_widening_requires_creator.",
            ),
            400: OpenApiResponse(
                response=CanvasSourceInvalidSerializer,
                description="The source project failed validation.",
            ),
            409: OpenApiResponse(
                response=CanvasPublishConflictSerializer,
                description="The canvas moved past expected_current_version_id (a concurrent publish or a revert).",
            ),
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
        },
    )
    @action(methods=["POST"], detail=True)
    def publish(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Publish a complete source project as the canvas's new head version.

        Validation errors reject the publish (400) and leave the canvas
        untouched; a stale `expected_current_version_id` is rejected with 409.
        A successful publish queues a server-side build.
        """
        canvas = self._canvas()
        rejection = _grid_rejection(canvas)
        if rejection is not None:
            return rejection
        payload = CanvasSourcePublishSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return self._publish(
            request,
            canvas,
            project=payload.validated_data["project"],
            prompt=payload.validated_data.get("prompt"),
            name=payload.validated_data.get("name"),
            has_expected_version="expected_current_version_id" in payload.validated_data,
            expected_version_id=payload.validated_data.get("expected_current_version_id"),
        )

    @extend_schema(
        operation_id="canvases_edit_create",
        request=CanvasSourceEditSerializer,
        responses={
            200: CanvasSourcePublishResponseSerializer,
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The caller is not the canvas creator and either supplied a name or added capabilities. "
                "Adding capabilities carries code capability_widening_requires_creator.",
            ),
            400: OpenApiResponse(
                response=CanvasSourceInvalidSerializer,
                description="An operation did not apply (a missing file, or old_string matched no place or several), or the edited project failed validation.",
            ),
            409: OpenApiResponse(
                response=CanvasPublishConflictSerializer,
                description="The canvas moved past expected_current_version_id (a concurrent publish or a revert).",
            ),
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
        },
    )
    @action(methods=["POST"], detail=True)
    def edit(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Publish file edits against the canvas's current source project.

        Diff-aware alternative to sending the complete project: operations
        replace text inside a file, write, delete, or rename files, applied in
        order to the head the caller read. `expected_current_version_id` is mandatory here —
        relative edits against an unverified base could silently merge into
        someone else's newer work.
        """
        canvas = self._canvas()
        rejection = _grid_rejection(canvas)
        if rejection is not None:
            return rejection
        payload = CanvasSourceEditSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        try:
            project, head_version_id = canvas_api.head_source(self.team_id, canvas.id)
        except ObjectStorageError:
            return Response(
                {"detail": "The canvas's source is temporarily unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if (payload.validated_data["expected_current_version_id"] or None) != head_version_id:
            return _conflict_response(CanvasVersionConflict(head_version_id))
        operations = payload.validated_data["operations"]
        project, diagnostics = apply_source_edits(project, operations)
        if "capabilities" in payload.validated_data:
            project = {**project, "capabilities": payload.validated_data["capabilities"]}
        if diagnostics:
            self._report_canvas_action(
                "canvas edit rejected",
                canvas,
                error_codes=sorted({entry["code"] for entry in diagnostics}),
                **_edit_operation_properties(operations),
            )
            return Response(
                {
                    "detail": "The edit could not be applied to the canvas's current source.",
                    "code": "invalid_source_project",
                    "diagnostics": diagnostics,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return self._publish(
            request,
            canvas,
            project=project,
            prompt=payload.validated_data.get("prompt"),
            name=payload.validated_data.get("name"),
            has_expected_version=True,
            expected_version_id=payload.validated_data["expected_current_version_id"],
            edit_operations=operations,
        )

    def _publish(
        self,
        request: Request,
        canvas: CanvasRecord,
        *,
        project: dict[str, Any],
        prompt: str | None,
        name: str | None,
        has_expected_version: bool,
        expected_version_id: str | None,
        edit_operations: Sequence[dict[str, Any]] | None = None,
    ) -> Response:
        user = self._request_user()
        if name is not None and (user is None or canvas.created_by_id != user.id):
            raise PermissionDenied("Only the canvas creator can rename it.")

        diagnostics = validate_source_project(project, kind=canvas.kind)
        if has_errors(diagnostics):
            return _invalid_response(diagnostics)

        task_id = self._sandbox_task_id(request)
        try:
            published = canvas_api.publish_source(
                self.team_id,
                canvas.id,
                project=project,
                prompt=prompt,
                name=name,
                has_expected_version=has_expected_version,
                expected_version_id=expected_version_id,
                task_id=task_id,
                user_id=user.id if user else None,
                was_impersonated=is_impersonated(request),
            )
        except CanvasVersionConflict as conflict:
            return _conflict_response(conflict)
        except CanvasCapabilityWideningDenied as denied:
            return _widening_denied_response(denied)
        except CanvasBuildCapacityExceeded:
            return _capacity_response()
        except ObjectStorageError:
            return Response(
                {"detail": "Canvas source storage is temporarily unavailable; the publish was not saved."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if published.first_publish:
            self._announce_canvas_created(task_id, user, published.canvas)

        posthog_capabilities = (published.version_capabilities or {}).get("posthog") or {}
        self._report_canvas_action(
            "canvas published",
            published.canvas,
            version_id=str(published.version_id),
            first_publish=published.first_publish,
            file_count=len(project.get("files") or {}),
            source_size_bytes=published.source_size,
            insight_capability_count=len(posthog_capabilities.get("insights") or []),
            capture_event_capability_count=len(posthog_capabilities.get("captureEvents") or []),
            inline_queries_capability=bool(posthog_capabilities.get("inlineQueries")),
            agent_requests_capability=bool(posthog_capabilities.get("agentRequests")),
            is_sandbox_publish=task_id is not None,
            save_method="publish" if edit_operations is None else "edit",
            **(_edit_operation_properties(edit_operations) if edit_operations is not None else {}),
        )

        settled = canvas_api.wait_for_build(self.team_id, canvas.id, published.build.id)
        return Response(
            CanvasSourcePublishResponseSerializer(
                {
                    "canvas": settled.canvas,
                    "current_version_id": str(published.version_id),
                    "diagnostics": diagnostics,
                    "build": settled.build,
                }
            ).data
        )

    @extend_schema(
        operation_id="canvases_drafts_retrieve",
        responses={200: CanvasDraftSerializer(many=True)},
        request=None,
    )
    # The response is a bare list capped at VERSIONS_WINDOW, so the schema must not describe a page.
    @action(methods=["GET"], detail=True, pagination_class=None)
    def drafts(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """The canvas's staged draft versions, newest first, each with its latest build status.

        A draft is a version that was built but never made the head. Preview one
        with `source?version_id=`, then make it live with `promote`.
        """
        drafts = canvas_api.list_drafts(self.team_id, self._canvas().id)
        return Response(CanvasDraftSerializer(drafts, many=True).data)

    @extend_schema(
        operation_id="canvases_draft_create",
        request=CanvasSourceDraftSerializer,
        responses={
            200: CanvasSourceDraftResponseSerializer,
            400: OpenApiResponse(
                response=CanvasSourceInvalidSerializer,
                description="The source project failed validation.",
            ),
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The draft adds capabilities and the caller is not the canvas creator.",
            ),
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
        },
    )
    @action(methods=["POST"], detail=True)
    def draft(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Stage a complete source project as a draft version and build it, without publishing.

        The draft gets the same validation, versioning, and server-side build as
        a publish, but the canvas's head and live build never move, so nothing
        changes for viewers. Promote the version with `promote` to make it live.
        The response reports how the draft's declared capabilities widen the
        current head's, so growth in access can be reviewed before it ships.
        Only the canvas creator can stage a draft that adds capabilities, because
        a draft preview runs with the draft's capabilities.
        No version guard applies: a draft conflicts with nothing.
        """
        canvas = self._canvas()
        rejection = _grid_rejection(canvas)
        if rejection is not None:
            return rejection
        payload = CanvasSourceDraftSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        project = payload.validated_data["project"]
        diagnostics = validate_source_project(project, kind=canvas.kind)
        if has_errors(diagnostics):
            return _invalid_response(diagnostics)
        task_id = self._sandbox_task_id(request)
        try:
            drafted = canvas_api.create_draft(
                self.team_id,
                canvas.id,
                project=project,
                prompt=payload.validated_data.get("prompt"),
                task_id=task_id,
                user_id=self._request_user_id(),
                was_impersonated=is_impersonated(request),
            )
        except CanvasCapabilityWideningDenied as denied:
            return _widening_denied_response(denied)
        except CanvasBuildCapacityExceeded:
            return _capacity_response()
        except ObjectStorageError:
            return Response(
                {"detail": "Canvas source storage is temporarily unavailable; the draft was not saved."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        self._report_canvas_action(
            "canvas draft created",
            canvas,
            version_id=str(drafted.version_id),
            widens_capabilities=drafted.capability_widening.widens,
            is_sandbox_draft=task_id is not None,
        )
        return Response(
            CanvasSourceDraftResponseSerializer(
                instance={
                    "version_id": str(drafted.version_id),
                    "build": drafted.build,
                    "diagnostics": diagnostics,
                    "capability_widening": drafted.capability_widening,
                }
            ).data
        )

    @extend_schema(
        operation_id="canvases_promote_create",
        request=CanvasPromoteSerializer,
        responses={
            200: CanvasBuildSerializer,
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The change adds capabilities and the caller is not the canvas creator.",
            ),
            409: OpenApiResponse(
                response=CanvasPublishConflictSerializer,
                description="The canvas moved past expected_current_version_id (a concurrent publish or a revert).",
            ),
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
        },
    )
    @action(methods=["POST"], detail=True)
    def promote(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Make a draft version the canvas's live head.

        A draft whose build is ready goes live immediately, with no rebuild;
        otherwise a fresh build is queued. Returns that build.
        """
        canvas = self._canvas()
        payload = CanvasPromoteSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            moved = canvas_api.promote_draft(
                self.team_id,
                canvas.id,
                payload.validated_data["version_id"],
                payload.validated_data["expected_current_version_id"],
                user_id=self._request_user_id(),
                was_impersonated=is_impersonated(request),
            )
        except CanvasVersionConflict as conflict:
            return _conflict_response(conflict)
        except CanvasCapabilityWideningDenied as denied:
            return _widening_denied_response(denied)
        except CanvasBuildCapacityExceeded:
            return _capacity_response()
        except CanvasVersionNotFoundError:
            return Response({"detail": "Draft version not found for this canvas."}, status=status.HTTP_404_NOT_FOUND)
        self._report_canvas_action(
            "canvas draft promoted",
            moved.canvas,
            version_id=str(payload.validated_data["version_id"]),
            build_reused=moved.build.status == CANVAS_BUILD_STATUS_READY,
        )
        return Response(CanvasBuildSerializer(moved.build).data)

    @extend_schema(
        operation_id="canvases_revert_create",
        request=CanvasRevertSerializer,
        responses={
            200: CanvasBuildSerializer,
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The change adds capabilities and the caller is not the canvas creator "
                "(capability_widening_requires_creator), or the grid version pins a component version other than "
                "that component's live version and the caller did not create that component "
                "(pinned_version_requires_creator).",
            ),
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
            503: OpenApiResponse(description="Canvas source storage is temporarily unavailable."),
        },
    )
    @action(methods=["POST"], detail=True)
    def revert(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Move the canvas's head back to an existing source version and rebuild it."""
        canvas = self._canvas()
        payload = CanvasRevertSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            moved = canvas_api.revert(
                self.team_id,
                canvas.id,
                payload.validated_data["version_id"],
                payload.validated_data["expected_current_version_id"],
                user_id=self._request_user_id(),
                was_impersonated=is_impersonated(request),
            )
        except CanvasVersionConflict as conflict:
            return _conflict_response(conflict)
        except CanvasCapabilityWideningDenied as denied:
            return _widening_denied_response(denied)
        except CanvasPinnedVersionDenied as pinned:
            return _pinned_version_denied_response(pinned)
        except CanvasBuildCapacityExceeded:
            return _capacity_response()
        except CanvasVersionNotFoundError:
            return Response({"detail": "Version not found for this canvas."}, status=status.HTTP_404_NOT_FOUND)
        except ObjectStorageError:
            return Response(
                {"detail": "Canvas source storage is temporarily unavailable; the canvas was not reverted."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        self._report_canvas_action(
            "canvas reverted", moved.canvas, version_id=str(payload.validated_data["version_id"])
        )
        return Response(CanvasBuildSerializer(moved.build).data)

    @extend_schema(
        operation_id="canvases_builds_retrieve",
        responses={
            200: CanvasBuildsResponseSerializer,
            304: OpenApiResponse(description="Not modified — the client's cached lifecycle is current."),
        },
        request=None,
        parameters=[
            OpenApiParameter(
                name="version_id",
                type=OpenApiTypes.UUID,
                required=False,
                description="Include the retained ready build for this historical source version.",
            ),
            OpenApiParameter(
                name="scope",
                type=OpenApiTypes.STR,
                required=False,
                description=(
                    '"slim" returns only what rendering needs — the live build, the head version\'s builds, '
                    "and anything still in flight — instead of the full recent-build history. Any other value "
                    "(or none) returns the full window."
                ),
            ),
        ],
    )
    @action(methods=["GET"], detail=True)
    def builds(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """Read the canvas's build lifecycle: live pointers plus recent builds.

        A publish queues a build; poll this until it is ready (the live pointer
        advances) or failed (fix the error diagnostics and publish again — the
        last good build stays live). Send the response's ETag back as
        If-None-Match to make the poll revalidate without a body.
        """
        canvas = self._canvas()
        try:
            lifecycle = canvas_api.canvas_builds(
                self.team_id,
                canvas,
                slim=request.query_params.get("scope") == "slim",
                version_id=request.query_params.get("version_id"),
            )
        except CanvasVersionNotFoundError:
            return Response({"detail": "Version not found for this canvas."}, status=status.HTTP_404_NOT_FOUND)
        payload = {
            "published_build_id": lifecycle.published_build_id,
            "current_version_id": lifecycle.current_version_id,
            "builds": CanvasBuildSerializer(lifecycle.builds, many=True).data,
        }
        return _conditional_response(request, payload)

    @extend_schema(
        operation_id="canvases_layout_retrieve",
        responses={
            200: CanvasLayoutWithComponentsResponseSerializer,
            304: OpenApiResponse(description="Not modified — the client's cached layout is current."),
            400: OpenApiResponse(description="The canvas is not a grid canvas."),
        },
        request=None,
        parameters=[
            OpenApiParameter(
                name="version_id",
                type=str,
                required=False,
                description="Read this historical layout version instead of the head (for version browsing).",
            ),
            OpenApiParameter(
                name="include_components",
                type=OpenApiTypes.BOOL,
                required=False,
                description=(
                    "Also return the renderable build (with signed artifact URL) of every component the layout's "
                    "live placements reference, so a grid renders from this one call."
                ),
            ),
        ],
    )
    @action(methods=["GET"], detail=True)
    def layout(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """Read a grid canvas's layout document and its `current_version_id`.

        Always call this before editing: pass the returned version id as
        `expected_current_version_id` on publish/patch so concurrent edits are
        not overwritten. A grid canvas with no versions yet returns the
        default empty layout with a null version id.
        """
        canvas = self._canvas()
        rejection = _non_grid_rejection(canvas)
        if rejection is not None:
            return rejection
        try:
            read = canvas_api.read_layout(
                self._viewer(),
                canvas,
                version_id=request.query_params.get("version_id"),
                include_components=request.query_params.get("include_components") in ("1", "true"),
            )
        except CanvasVersionNotFoundError:
            return Response({"detail": "Version not found for this canvas."}, status=status.HTTP_404_NOT_FOUND)
        except ObjectStorageError:
            return Response(
                {"detail": "The canvas's layout is temporarily unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        instance: dict[str, Any] = {
            "canvas": canvas,
            "layout": read.layout,
            "current_version_id": (str(canvas.current_source_version_id) if canvas.current_source_version_id else None),
        }
        if read.component_lifecycles is not None:
            instance["component_lifecycles"] = read.component_lifecycles
        return _conditional_response(request, CanvasLayoutWithComponentsResponseSerializer(instance=instance).data)

    @extend_schema(
        operation_id="canvases_layout_publish_create",
        request=CanvasLayoutPublishSerializer,
        responses={
            200: CanvasLayoutPublishResponseSerializer,
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The layout newly pins a component version other than that component's live version, "
                "and the caller did not create that component.",
            ),
            400: OpenApiResponse(
                response=CanvasSourceInvalidSerializer,
                description="The canvas is not a grid canvas, or the layout failed validation.",
            ),
            409: OpenApiResponse(
                response=CanvasPublishConflictSerializer,
                description="The canvas moved past expected_current_version_id.",
            ),
        },
    )
    @action(methods=["POST"], detail=True, url_path="layout/publish")
    def publish_layout(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Publish a complete layout document as the grid canvas's new head version.

        Layout is data, not code: the new version is live immediately, with no
        build. Validation errors reject the publish (400) and leave the canvas
        untouched; a stale `expected_current_version_id` is rejected with 409.
        """
        canvas = self._canvas()
        rejection = _non_grid_rejection(canvas)
        if rejection is not None:
            return rejection
        payload = CanvasLayoutPublishSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return self._publish_layout(
            request,
            canvas,
            layout=payload.validated_data["layout"],
            prompt=payload.validated_data.get("prompt"),
            has_expected_version="expected_current_version_id" in payload.validated_data,
            expected_version_id=payload.validated_data.get("expected_current_version_id"),
        )

    @extend_schema(
        operation_id="canvases_layout_patch_create",
        request=CanvasLayoutPatchSerializer,
        responses={
            200: CanvasLayoutPublishResponseSerializer,
            403: OpenApiResponse(
                response=CanvasCreatorRequiredSerializer,
                description="The layout newly pins a component version other than that component's live version, "
                "and the caller did not create that component.",
            ),
            400: OpenApiResponse(
                response=CanvasSourceInvalidSerializer,
                description="An operation targeted a missing placement, or the edited layout failed validation.",
            ),
            409: OpenApiResponse(
                response=CanvasPublishConflictSerializer,
                description="The canvas moved past expected_current_version_id.",
            ),
        },
    )
    @action(methods=["POST"], detail=True, url_path="layout/patch")
    def patch_layout(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Apply surgical operations to the grid canvas's current layout.

        The default write path for both the editor and agents: add, move,
        resize, fill, or remove one placement without resending the layout.
        `expected_current_version_id` is mandatory so an agent filling a box
        and a user rearranging widgets cannot overwrite each other.
        """
        canvas = self._canvas()
        rejection = _non_grid_rejection(canvas)
        if rejection is not None:
            return rejection
        payload = CanvasLayoutPatchSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            current = canvas_api.head_layout(self.team_id, canvas.id)
        except ObjectStorageError:
            return Response(
                {"detail": "The canvas's layout is temporarily unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        layout, diagnostics = apply_layout_ops(current, payload.validated_data["operations"])
        if diagnostics:
            return Response(
                {
                    "detail": "The operations could not be applied to the canvas's current layout.",
                    "code": "invalid_layout",
                    "diagnostics": diagnostics,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._publish_layout(
            request,
            canvas,
            layout=layout,
            prompt=payload.validated_data.get("prompt"),
            has_expected_version=True,
            expected_version_id=payload.validated_data["expected_current_version_id"],
            baseline_layout=current,
        )

    def _publish_layout(
        self,
        request: Request,
        canvas: CanvasRecord,
        *,
        layout: dict[str, Any],
        prompt: str | None,
        has_expected_version: bool,
        expected_version_id: str | None,
        baseline_layout: dict[str, Any] | None = None,
    ) -> Response:
        acting_user = self._request_user()
        acting_user_id = acting_user.id if acting_user else None
        diagnostics = _layout_diagnostics(self.team_id, acting_user_id, layout)
        # Patches (which pass their baseline) answer only for the problems they
        # introduce; publishes replace the whole document and stay strict.
        if baseline_layout is not None and has_errors(diagnostics):
            diagnostics = subtract_preexisting_diagnostics(
                diagnostics, _layout_diagnostics(self.team_id, acting_user_id, baseline_layout)
            )
        if has_errors(diagnostics):
            return Response(
                {
                    "detail": "The layout failed validation; fix the error diagnostics and publish again.",
                    "code": "invalid_layout",
                    "diagnostics": diagnostics,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        task_id = self._sandbox_task_id(request)
        try:
            published = canvas_api.publish_layout(
                self.team_id,
                canvas.id,
                layout=layout,
                prompt=prompt,
                has_expected_version=has_expected_version,
                expected_version_id=expected_version_id,
                task_id=task_id,
                user_id=acting_user_id,
                was_impersonated=is_impersonated(request),
            )
        except CanvasVersionConflict as conflict:
            return _conflict_response(conflict)
        except CanvasPinnedVersionDenied as pinned:
            return _pinned_version_denied_response(pinned)
        except ObjectStorageError:
            return Response(
                {"detail": "Canvas source storage is temporarily unavailable; the layout was not saved."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        self._report_canvas_action(
            "canvas layout published",
            published.canvas,
            version_id=str(published.version_id),
            placement_count=len(layout.get("placements", [])),
            is_sandbox_publish=task_id is not None,
        )
        return Response(
            CanvasLayoutPublishResponseSerializer(
                instance={
                    "canvas": published.canvas,
                    "layout": layout,
                    "current_version_id": str(published.version_id),
                }
            ).data
        )

    @extend_schema(
        operation_id="canvases_home_create",
        request=None,
        responses={
            200: OpenApiResponse(response=CanvasSerializer, description="The caller's existing home canvas."),
            201: OpenApiResponse(
                response=CanvasSerializer, description="A home canvas was provisioned for the caller."
            ),
            403: OpenApiResponse(description="Home is a viewer surface; sandbox tokens cannot provision it."),
        },
    )
    @action(methods=["POST"], detail=False)
    def home(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Get or provision the caller's home canvas.

        Idempotent: returns the user's existing home canvas, or creates a grid
        canvas in their personal channel and points their home preference at
        it. The home surface calls this on open.
        """
        user = self._request_user()
        if user is None or self._is_sandbox_authenticated(request):
            return Response(
                {"detail": "Home is a viewer surface; sandbox tokens cannot provision it."},
                status=status.HTTP_403_FORBIDDEN,
            )
        existing = canvas_api.home_canvas(self.team_id, user.id)
        if existing is not None:
            return Response(CanvasSerializer(existing, context=self.get_serializer_context()).data)
        channel_id = tasks_facade.ensure_personal_channel_id(self.team_id, user.id)
        canvas, created = canvas_api.provision_home_canvas(self.team_id, user.id, channel_id)
        if not created:
            return Response(CanvasSerializer(canvas, context=self.get_serializer_context()).data)
        self._log_canvas_activity(canvas, "created", Detail(name=canvas.name))
        self._report_canvas_action("canvas home provisioned", canvas)
        return Response(
            CanvasSerializer(canvas, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(
        operation_id="canvases_build_action_create",
        request=CanvasBuildActionSerializer,
        responses={
            200: CanvasBuildSerializer,
            429: OpenApiResponse(description="The team's build capacity is exhausted; retry shortly."),
        },
    )
    @action(methods=["POST"], detail=True, url_path="builds/action")
    def build_action(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Apply a lifecycle action (retry, pin, unpin, cancel) to one build."""
        canvas = self._canvas()
        payload = CanvasBuildActionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            build = canvas_api.build_action(
                self.team_id, canvas.id, payload.validated_data["build_id"], payload.validated_data["action"]
            )
        except CanvasBuildNotFoundError:
            return Response({"detail": "Build not found for this canvas."}, status=status.HTTP_404_NOT_FOUND)
        except CanvasBuildCapacityExceeded:
            return _capacity_response()
        except ValueError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        self._log_canvas_activity(
            canvas,
            f"build_{payload.validated_data['action']}",
            Detail(
                name=canvas.name,
                trigger=Trigger(
                    job_type="canvas_build",
                    job_id=str(build.id),
                    payload={"action": payload.validated_data["action"]},
                ),
            ),
        )
        return Response(CanvasBuildSerializer(build).data)

    @extend_schema(
        operation_id="canvases_report_error_create",
        request=CanvasReportErrorSerializer,
        responses={
            202: CanvasErrorReportResultSerializer,
            404: OpenApiResponse(description="Build not found for this canvas."),
        },
    )
    @action(methods=["POST"], detail=True)
    def report_error(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Report a runtime error observed while rendering a canvas build.

        Files the report in the authoring task's thread (deduped per build and
        error type) so the canvas's agent can be asked to fix it. Reports never
        start an agent run by themselves — dispatch is `request_fix`. Only the
        error class crosses the server; full messages and stacks stay
        client-side because rendering sessions can carry viewer data.
        """
        canvas = self._canvas()
        payload = CanvasReportErrorSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            report = canvas_api.report_error(
                self.team_id, canvas.id, payload.validated_data["build_id"], payload.validated_data["error_type"]
            )
        except CanvasBuildNotFoundError:
            raise NotFound("Build not found for this canvas.")
        self._report_canvas_action(
            "canvas runtime error reported",
            canvas,
            build_id=str(report.build_id),
            error_type=report.error_type,
            report_outcome=report.outcome,
        )
        return Response(
            CanvasErrorReportResultSerializer(instance={"report_outcome": report.outcome}).data,
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        operation_id="canvases_request_fix_create",
        request=CanvasRequestFixSerializer,
        responses={
            202: CanvasFixRequestResultSerializer,
            403: OpenApiResponse(
                description=(
                    "The caller is a sandbox (agents stage fixes directly as drafts), or is not the "
                    "authoring task's creator (only the creator can dispatch a run under their credentials)."
                )
            ),
            404: OpenApiResponse(description="Build not found for this canvas."),
            409: OpenApiResponse(
                description="The canvas has no authoring task to route the fix to, or the authoring task is done."
            ),
            429: OpenApiResponse(description="The team's compute quota is exhausted; retry later."),
        },
    )
    # task:write as well: the dispatched fix run executes with the creator's
    # credentials, so canvas:write alone must not be able to start or steer it —
    # consistent with the task-run endpoints themselves.
    @action(methods=["POST"], detail=True, required_scopes=["canvas:write", "task:write"])
    def request_fix(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Wake the canvas's authoring agent to fix a failing build or runtime error.

        Starts (or signals) an agent run on the authoring task, instructed to
        stage the fix as a draft the user reviews and promotes. This is the
        human-initiated dispatch step behind error reports; it spends agent
        compute, so it never fires automatically, and only the authoring
        task's creator may dispatch — the run executes with their credentials.
        """
        canvas = self._canvas()
        if self._is_sandbox_authenticated(request):
            return Response(
                {"detail": "Fix requests are human-initiated; agents stage fixes directly as drafts."},
                status=status.HTTP_403_FORBIDDEN,
            )
        payload = CanvasRequestFixSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            fix = canvas_api.prepare_fix_request(
                self.team_id, canvas.id, payload.validated_data["build_id"], payload.validated_data.get("error_type")
            )
        except CanvasBuildNotFoundError:
            raise NotFound("Build not found for this canvas.")
        if fix.task_id is None:
            return Response(
                {"detail": "This canvas has no authoring task to route the fix to."},
                status=status.HTTP_409_CONFLICT,
            )
        task_id = fix.task_id
        error_type = fix.error_type
        outcome = tasks_facade.request_canvas_fix(
            task_id, self.team_id, prompt=fix.prompt, acting_user_id=self._request_user_id()
        )
        if outcome == "forbidden":
            return Response(
                {"detail": "Only the authoring task's creator can dispatch a fix."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if (rejection := _authoring_task_rejection(outcome)) is not None:
            return rejection
        self._log_canvas_activity(
            canvas,
            "fix_requested",
            Detail(
                name=canvas.name,
                trigger=Trigger(
                    job_type="canvas_fix",
                    job_id=str(fix.build_id),
                    payload={"error_type": error_type, "dispatch_outcome": outcome},
                ),
            ),
        )
        self._report_canvas_action(
            "canvas fix requested",
            canvas,
            build_id=str(fix.build_id),
            error_type=error_type,
            dispatch_outcome=outcome,
        )
        return Response(
            {"dispatch_outcome": outcome, "task_id": str(task_id)},
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        operation_id="canvases_request_agent_create",
        request=CanvasAgentRequestSerializer,
        responses={
            202: CanvasAgentRequestResultSerializer,
            403: OpenApiResponse(description="Agent requests are not declared or the caller is a sandbox."),
            409: OpenApiResponse(description="The canvas has no authoring task, or the authoring task is done."),
            429: OpenApiResponse(
                description=(
                    "The request was denied for compute: the team's quota is exhausted (retry later), "
                    "or the organization is deactivated (not retryable)."
                )
            ),
        },
    )
    # task:write as well: the dispatched run executes with the creator's
    # credentials, so canvas:write alone must not be able to start or steer it —
    # consistent with the task-run endpoints themselves.
    @action(methods=["POST"], detail=True, required_scopes=["canvas:write", "task:write"])
    def request_agent(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Route a viewer-approved change request to the canvas's authoring task."""
        canvas = self._canvas()
        if self._is_sandbox_authenticated(request):
            return Response(
                {"detail": "Agent requests must be approved by a viewer."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not bool(((canvas.head_capabilities or {}).get("posthog") or {}).get("agentRequests")):
            return Response(
                {"detail": "This canvas has not declared agent requests."},
                status=status.HTTP_403_FORBIDDEN,
            )
        viewer = self._request_user()
        if viewer is None or self._isolated(canvas, viewer):
            return Response({"detail": canvas_api.ISOLATED_DETAIL}, status=status.HTTP_403_FORBIDDEN)
        payload = CanvasAgentRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        agent_request = canvas_api.prepare_agent_request(self.team_id, canvas.id, payload.validated_data["prompt"])
        if agent_request.task_id is None:
            return Response(
                {"detail": "This canvas has no authoring task to receive the request."},
                status=status.HTTP_409_CONFLICT,
            )
        task_id = agent_request.task_id
        outcome = tasks_facade.request_canvas_change(
            task_id,
            self.team_id,
            prompt=agent_request.prompt,
            viewer_prompt=payload.validated_data["prompt"],
            acting_user_id=self._request_user_id(),
        )
        if (rejection := _authoring_task_rejection(outcome)) is not None:
            return rejection
        self._log_canvas_activity(
            canvas,
            "agent_requested",
            Detail(
                name=canvas.name,
                trigger=Trigger(
                    job_type="canvas_agent_request",
                    job_id=str(task_id),
                    payload={"request_outcome": outcome},
                ),
            ),
        )
        self._report_canvas_action(
            "canvas agent requested",
            canvas,
            request_outcome=outcome,
        )
        return Response(
            CanvasAgentRequestResultSerializer(instance={"request_outcome": outcome, "task_id": task_id}).data,
            status=status.HTTP_202_ACCEPTED,
        )

    def _isolated(self, canvas: CanvasRecord, viewer: User) -> bool:
        """Whether the canvas runs isolated for this viewer, which closes every way it passes data on."""
        return canvas_api.canvas_is_isolated(self.team, canvas.id, viewer)

    def _state_actor(self, request: Request) -> User | None:
        """The user whose personal state is read or written."""
        return self._request_user()

    def _connector_actor(self, request: Request) -> User | None:
        """The viewer whose third-party connections a connector call may use.
        A sandbox token acts for an agent, not a viewer, so it gets none. A workload token acts as the
        organization owner without the owner minting it, so it gets none either."""
        if self._is_sandbox_authenticated(request) or isinstance(
            request.successful_authenticator, WorkloadAccessTokenAuthentication
        ):
            return None
        return self._request_user()

    @extend_schema(
        operation_id="canvases_actions_retrieve",
        responses={200: CanvasActionsResponseSerializer},
    )
    @action(methods=["GET"], detail=False, url_path="actions")
    def actions(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List the action registry: every verb and PostHog MCP tool a canvas may declare and invoke."""
        return Response(
            CanvasActionsResponseSerializer(
                instance={"actions": canvas_api.list_actions(), "tools": canvas_api.list_tools()}
            ).data
        )

    @extend_schema(
        operation_id="canvases_actions_invoke",
        request=CanvasActionInvokeSerializer,
        responses={
            200: CanvasActionResultSerializer,
            400: OpenApiResponse(description="Unknown verb, or the payload failed the verb's schema."),
            403: OpenApiResponse(
                description="The verb is not declared in the canvas's capabilities, actions are disabled for the "
                "team, or the caller is a sandbox."
            ),
        },
    )
    @action(methods=["POST"], detail=True, url_path="actions/invoke")
    def invoke_action(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Invoke one registered action verb as the viewer.

        The canvas must declare the verb in capabilities.posthog.actions (the
        reviewed permission boundary); the write itself runs with the viewer's
        own permissions, exactly as if they acted in the app.
        """
        canvas = self._canvas()
        user = self._state_actor(request)
        if user is None:
            return Response(
                {"detail": "Canvas actions are invoked by viewers; sandbox tokens cannot use them."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if canvas_actions_disabled(self.team.uuid):
            return Response(
                {"detail": "Canvas actions are disabled for this team."},
                status=status.HTTP_403_FORBIDDEN,
            )
        payload = CanvasActionInvokeSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        verb = payload.validated_data["verb"]
        try:
            verb_payload = canvas_api.validate_action(
                canvas.head_capabilities,
                verb,
                payload.validated_data["payload"],
                isolated=self._isolated(canvas, user),
            )
            if canvas_api.action_starts_cloud_run(verb):
                if access_response := code_access_required_response(request, self.organization):
                    return access_response
            result = canvas_api.execute_action(self.team_id, user.id, canvas.id, verb, verb_payload)
        except CanvasRequestRejected as rejection:
            return Response(rejection.body, status=rejection.status_code)
        except ValueError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        # Every execution is audited: the trigger names the verb, the activity
        # log row names the viewer it ran as.
        self._log_canvas_activity(
            canvas,
            "action_invoked",
            Detail(
                name=canvas.name,
                trigger=Trigger(job_type="canvas_action", job_id=verb, payload={"verb": verb}),
            ),
        )
        self._report_canvas_action("canvas action invoked", canvas, verb=verb)
        return Response(CanvasActionResultSerializer(instance={"verb": verb, "result": result}).data)

    @extend_schema(
        operation_id="canvases_tools_invoke",
        request=CanvasToolInvokeSerializer,
        responses={
            200: CanvasToolResultSerializer,
            400: OpenApiResponse(
                description="Canvases cannot run the tool, or the tool ran and failed. `detail` holds the tool's error."
            ),
            403: OpenApiResponse(
                description="The tool is not declared in the canvas's capabilities, canvas tools are off for the team, "
                "or the caller is a sandbox or an impersonated session."
            ),
            502: OpenApiResponse(description="The PostHog MCP server could not run the tool."),
            504: OpenApiResponse(
                description="A tool that changes data did not answer in time. The change can still apply."
            ),
        },
    )
    @action(methods=["POST"], detail=True, url_path="tools/invoke")
    def invoke_tool(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Run one PostHog MCP tool as the viewer.

        The canvas must declare the tool in capabilities.posthog.tools. The
        tool runs on the MCP server with a token minted for the viewer, so it
        has the viewer's own permissions, exactly as if they called it from
        an MCP client.
        """
        canvas = self._canvas()
        user = self._state_actor(request)
        # A sandbox token authenticates as its user, so the user check alone lets an agent through.
        if user is None or self._is_sandbox_authenticated(request):
            return Response(
                {"detail": "Canvas tools are run by viewers; sandbox tokens cannot use them."},
                status=status.HTTP_403_FORBIDDEN,
            )
        # A minted token would carry the impersonated user's access past the read-only session rules.
        if is_impersonated(request):
            return Response(
                {"detail": "Canvas tools are not available in an impersonated session."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if canvas_actions_disabled(self.team.uuid) or not canvas_api.canvas_mcp_tools_enabled(self.team.uuid):
            return Response(
                {"detail": "Canvas tools are not enabled for this team."},
                status=status.HTTP_403_FORBIDDEN,
            )
        payload = CanvasToolInvokeSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        tool = payload.validated_data["tool"]
        try:
            canvas_api.validate_tool(canvas.head_capabilities, tool, isolated=self._isolated(canvas, user))
            result = canvas_api.call_tool(self.team_id, user.id, tool, payload.validated_data["arguments"])
        except CanvasRequestRejected as rejection:
            self._report_canvas_action(
                "canvas tool invoked", canvas, tool=tool, succeeded=False, status_code=rejection.status_code
            )
            return Response(rejection.body, status=rejection.status_code)
        self._log_canvas_activity(
            canvas,
            "tool_invoked",
            Detail(
                name=canvas.name,
                trigger=Trigger(job_type="canvas_tool", job_id=tool, payload={"tool": tool}),
            ),
        )
        self._report_canvas_action("canvas tool invoked", canvas, tool=tool, succeeded=True, status_code=200)
        return Response(CanvasToolResultSerializer(instance={"tool": tool, "result": result}).data)

    @extend_schema(
        operation_id="canvases_connectors_retrieve",
        parameters=[
            OpenApiParameter(
                "mcp_hosts",
                OpenApiTypes.STR,
                required=False,
                description=(
                    "Comma-separated MCP server hosts to include (e.g. 'mcp.calendly.com'). Defaults to every "
                    "server the caller has connected in the MCP store."
                ),
            )
        ],
        responses={
            200: CanvasConnectorsResponseSerializer,
            403: OpenApiResponse(description="Connectors are not enabled for this team."),
        },
    )
    @action(methods=["GET"], detail=False, url_path="connectors")
    def connectors(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List the connector catalog: every provider and tool a canvas may declare, with the caller's connection state.

        Authoring agents read this to write ph.connectors.call sites and the
        matching capabilities.connectors declarations. Sandbox tokens receive
        only static native tools, with no connection lookup or MCP installation data.
        """
        user = self._connector_actor(request)
        if not canvas_connectors_enabled(self.team.uuid):
            return Response(
                {"detail": "Canvas connectors are not enabled for this team."}, status=status.HTTP_403_FORBIDDEN
            )
        raw_hosts = request.query_params.get("mcp_hosts")
        mcp_hosts = [host.strip() for host in raw_hosts.split(",") if host.strip()] if raw_hosts else None
        listings = native_connector_listings() if user is None else connector_listings(self.team_id, user.id, mcp_hosts)
        return Response(CanvasConnectorsResponseSerializer(instance={"connectors": listings}).data)

    @extend_schema(
        operation_id="canvases_connectors_call",
        request=CanvasConnectorCallSerializer,
        responses={
            200: CanvasConnectorCallResultSerializer,
            400: OpenApiResponse(description="The arguments failed the tool's schema."),
            403: OpenApiResponse(
                description="The provider or tool is not declared in the canvas's capabilities, connectors are "
                "not enabled for the team, or the caller is a sandbox."
            ),
        },
    )
    @action(methods=["POST"], detail=True, url_path="connectors/call", required_scopes=["canvas:write", "user:read"])
    def call_connector(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Call one declared connector tool as the viewer.

        The canvas must declare the provider and tool in capabilities.connectors
        (the reviewed permission boundary); the call runs with the viewer's own
        connection, so two viewers of the same canvas see their own data.
        """
        canvas = self._canvas()
        user = self._connector_actor(request)
        if user is None:
            return Response(
                {"detail": "Connector calls are made by viewers; sandbox and workload tokens cannot use them."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not canvas_connectors_enabled(self.team.uuid):
            return Response(
                {"detail": "Canvas connectors are not enabled for this team."}, status=status.HTTP_403_FORBIDDEN
            )
        payload = CanvasConnectorCallSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        provider = payload.validated_data["provider"]
        tool = payload.validated_data["tool"]
        try:
            result = canvas_api.call_connector(
                self.team_id,
                user.id,
                actor_label=user.email or "",
                canvas_id=canvas.id,
                head_version_id=canvas.current_source_version_id,
                capabilities=canvas.head_capabilities,
                provider=provider,
                tool=tool,
                arguments=payload.validated_data["arguments"],
                approval_token=payload.validated_data["approval_token"],
            )
        except CanvasRequestRejected as rejection:
            return Response(rejection.body, status=rejection.status_code)
        # Every call is audited: the trigger names the tool, the activity log
        # row names the viewer whose connection it used. Never the arguments.
        self._log_canvas_activity(
            canvas,
            "connector_tool_called",
            Detail(
                name=canvas.name,
                trigger=Trigger(
                    job_type="canvas_connector",
                    job_id=f"{provider}/{tool}",
                    payload={"provider": provider, "tool": tool, "status": str(result.status)},
                ),
            ),
        )
        self._report_canvas_action(
            "canvas connector tool called", canvas, provider=provider, tool=tool, status=str(result.status)
        )
        return Response(CanvasConnectorCallResultSerializer(instance=result).data)

    @extend_schema(
        operation_id="canvases_state_retrieve",
        parameters=[CanvasStateQuerySerializer],
        responses={
            200: CanvasStateResponseSerializer,
            400: OpenApiResponse(description="Invalid query, or a malformed cursor."),
            403: OpenApiResponse(description="Canvas state requires an authenticated user."),
        },
    )
    @action(methods=["GET"], detail=True)
    def state(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Read the canvas's runtime key-value state (the ph.state store).

        Returns shared entries plus the authenticated user's own user-scoped
        entries — never another user's.
        """
        canvas = self._canvas()
        user = self._state_actor(request)
        if user is None:
            return _state_rejection()
        query = CanvasStateQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        try:
            result = canvas_api.read_state(
                self.team_id,
                user.id,
                canvas.id,
                canvas.head_capabilities,
                isolated=self._isolated(canvas, user),
                **query.validated_data,
            )
        except CanvasRequestRejected as rejection:
            return Response(rejection.body, status=rejection.status_code)
        links = _state_page_links(request, query.validated_data, result)
        return Response(CanvasStateResponseSerializer({**result, **links}).data)

    @extend_schema(
        operation_id="canvases_state_value_retrieve",
        parameters=[CanvasStateValueQuerySerializer],
        responses={
            200: CanvasStateValueResponseSerializer,
            400: OpenApiResponse(description="Invalid query, or the offset exceeds the value length."),
            404: OpenApiResponse(description="No readable value for this scope and key."),
            409: OpenApiResponse(description="The value changed. Restart from offset zero."),
        },
    )
    @action(methods=["GET"], detail=True, url_path="state/value")
    def state_value(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        canvas = self._canvas()
        user = self._state_actor(request)
        if user is None:
            return _state_rejection()
        query = CanvasStateValueQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        try:
            result = canvas_api.read_state_value(
                self.team_id,
                user.id,
                canvas.id,
                canvas.head_capabilities,
                isolated=self._isolated(canvas, user),
                scope=params["scope"],
                key=params["key"],
                offset=params["offset"],
                limit=params["limit"],
            )
        except CanvasStateNotFoundError:
            raise NotFound("No readable value for this scope and key. Read the key inventory first.")
        if params.get("revision") and params["revision"] != result["revision"]:
            return Response(
                {"detail": "The value changed. Read again from offset zero."}, status=status.HTTP_409_CONFLICT
            )
        if params["offset"] > result["total_length"]:
            return Response(
                {"detail": "Offset exceeds the value length. Read again from offset zero."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(CanvasStateValueResponseSerializer(result).data)

    @extend_schema(
        operation_id="canvases_state_set",
        request=CanvasStateSetSerializer,
        responses={
            200: CanvasStateEntrySerializer,
            204: OpenApiResponse(description="The key was deleted (value was null)."),
            400: OpenApiResponse(description="The value or the scope's key count exceeds the state bounds."),
            403: OpenApiResponse(
                description="The scope is not declared in the canvas's capabilities, or the caller is a sandbox."
            ),
        },
    )
    @action(methods=["POST"], detail=True, url_path="state/set")
    def set_state(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Write one key of the canvas's runtime state, or delete it with a null value."""
        canvas = self._canvas()
        user = self._state_actor(request)
        if user is None:
            return _state_rejection()
        payload = CanvasStateSetSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            entry = canvas_api.set_state(
                self.team_id,
                user.id,
                canvas.id,
                canvas.head_capabilities,
                isolated=self._isolated(canvas, user),
                scope=payload.validated_data["scope"],
                key=payload.validated_data["key"],
                value=payload.validated_data["value"],
            )
        except CanvasRequestRejected as rejection:
            return Response(rejection.body, status=rejection.status_code)
        if entry is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(CanvasStateEntrySerializer(entry).data)

    @extend_schema(
        operation_id="canvases_send_access_check",
        request=None,
        responses={
            204: OpenApiResponse(description="The canvas may capture events for this viewer."),
            403: OpenApiResponse(
                description="The canvas is isolated for this viewer, or the caller is a sandbox. "
                "It can still read data and keep the viewer's own state."
            ),
        },
    )
    @action(methods=["GET"], detail=True)
    def send_access(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Check, before the canvas host captures an event, that the canvas may pass data on for this viewer.

        The host captures events itself, so it asks here first. State, actions, tools and agent
        requests apply the same rule on their own endpoints.
        """
        canvas = self._canvas()
        user = self._state_actor(request)
        if user is None:
            return _state_rejection()
        if self._isolated(canvas, user):
            return Response({"detail": canvas_api.ISOLATED_DETAIL}, status=status.HTTP_403_FORBIDDEN)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _log_canvas_activity(self, canvas: CanvasRecord, activity: str, detail: Detail) -> None:
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self._request_user(),
            was_impersonated=is_impersonated(self.request),
            item_id=canvas.id,
            scope="Canvas",
            activity=activity,
            detail=detail,
        )

    def _report_canvas_action(self, event: str, canvas: CanvasRecord, **extra: Any) -> None:
        user = self._request_user()
        if user:
            report_user_action(
                user,
                event,
                {
                    "canvas_id": str(canvas.id),
                    "channel_id": str(canvas.channel_id),
                    "canvas_kind": canvas.kind,
                    **extra,
                },
                team=self.team,
                request=self.request,
            )

    def _announce_canvas_created(self, task_id: UUID | None, user: User | None, canvas: CanvasRecord) -> None:
        """Announce a canvas's first publish in the generating task's thread.

        ``task_id`` is the sandbox-bound id from ``_sandbox_task_id``; None (a
        human or app save) means no announcement.
        """
        if task_id is None:
            return
        tasks_facade.post_canvas_created_thread_update(
            task_id,
            self.team_id,
            acting_user_id=user.id if user else None,
            canvas_name=canvas.name or "Canvas",
            canvas_url=canvas_url(canvas),
        )
