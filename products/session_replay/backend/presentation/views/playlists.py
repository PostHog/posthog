from collections.abc import Callable
from typing import Any, cast

from django.utils.timezone import now

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from opentelemetry import trace
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import RecordingOrder

from posthog.api.documentation import extend_schema
from posthog.api.file_system.file_system_logging import log_api_file_system_view
from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.utils import action
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.enums import LabeledStrEnum
from posthog.event_usage import report_user_action
from posthog.helpers.impersonation import is_impersonated
from posthog.models import User
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.permissions import is_service_auth
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import ObjectIds, Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.session_replay.backend.facade import api, contracts
from products.session_replay.backend.presentation.views import recording_serializers

tracer = trace.get_tracer(__name__)

# Hard cap on the list endpoint's page size to bound memory/CPU cost of the
# batched recordings_counts precompute. Chosen well above typical UI pagination
# (30) so we don't surprise existing callers.
PLAYLIST_LIST_MAX_LIMIT = 500

# Built-in (synthetic) collections have no DB row and derive their contents per request,
# so recordings cannot be pinned to them. Guard the write paths with a clear message.
SYNTHETIC_PLAYLIST_ADD_ERROR = (
    "This is a built-in collection, so you can't add recordings to it. Create your own collection to save recordings."
)

_WRITE_FIELDS = frozenset({"name", "derived_name", "description", "pinned", "deleted", "filters", "type"})


class PlaylistCreationMethod(LabeledStrEnum):
    NEW = "new", "new"
    PIN = "pin", "pin"
    DUPLICATE = "duplicate", "duplicate"


class SessionRecordingPlaylistPagination(FacadeLimitOffsetPagination):
    default_limit = 100
    max_limit = PLAYLIST_LIST_MAX_LIMIT


class SessionRecordingPlaylistSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    short_id = serializers.CharField(read_only=True)
    name = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Human-readable name for the playlist.",
    )
    derived_name = serializers.CharField(max_length=400, required=False, allow_null=True, allow_blank=True)
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional description of the playlist's purpose or contents.",
    )
    pinned = serializers.BooleanField(
        required=False,
        help_text="Whether this playlist is pinned to the top of the list.",
    )
    created_at = serializers.DateTimeField(read_only=True)
    created_by = UserBasicSerializer(read_only=True)
    deleted = serializers.BooleanField(
        required=False,
        help_text="Set to true to soft-delete the playlist.",
    )
    filters = serializers.JSONField(
        required=False,
        help_text="JSON object with recording filter criteria. Only used when type is 'filters'. Defines which recordings match this saved filter view. When updating a filters-type playlist, you must include the existing filters alongside any other changes — omitting filters will be treated as removing them.",
    )
    last_modified_at = serializers.DateTimeField(read_only=True)
    last_modified_by = UserBasicSerializer(read_only=True)
    recordings_counts = serializers.SerializerMethodField()
    type = serializers.ChoiceField(
        choices=contracts.PlaylistType.choices,
        required=False,
        allow_null=True,
        help_text="Playlist type: 'collection' for manually curated recordings, 'filters' for saved filter views. Required on create, cannot be changed after.",
    )
    is_synthetic = serializers.SerializerMethodField()
    _create_in_folder = serializers.CharField(required=False, allow_blank=True, write_only=True)
    # Not a model column.
    creation_method = serializers.ChoiceField(
        choices=PlaylistCreationMethod.choices,
        required=False,
        write_only=True,
        help_text="How the PostHog app created the playlist, for product analytics. Not stored.",
    )

    def get_is_synthetic(self, playlist: contracts.Playlist) -> bool:
        """Return whether this is a synthetic playlist"""
        return playlist.is_synthetic

    def get_recordings_counts(self, playlist: contracts.PlaylistWithCounts) -> dict[str, dict[str, int | bool | None]]:
        return playlist.recordings_counts

    def validate_filters(self, value: Any) -> Any:
        # The counting job reads saved filters as an object, so any other JSON fails on every run it is picked for.
        if not isinstance(value, dict):
            raise ValidationError("Filters must be an object.")
        order = value.get("order")
        # Saved filters are parsed into a RecordingsQuery on every server-side read, so an order it rejects breaks the playlist.
        if order is not None and (not isinstance(order, str) or order not in {o.value for o in RecordingOrder}):
            raise ValidationError(f"{order!r} is not a sort order recordings support.")
        experiment_exposure = value.get("experiment_exposure")
        experiment_id = experiment_exposure.get("experiment_id") if isinstance(experiment_exposure, dict) else None
        if isinstance(experiment_id, int):
            # Deferred: the experiments facade package imports posthog.api on init, which
            # circles back into this module through the API router registration.
            from products.experiments.backend.facade.replay import validate_experiment_exposure_access  # noqa: PLC0415

            try:
                validate_experiment_exposure_access(
                    self.context["get_team"](), self.context["request"].user, experiment_id
                )
            except UserAccessControlError:
                raise ValidationError(
                    "These filters reference an experiment you don't have access to. "
                    "Ask for access to the experiment to save them."
                )
        return value

    def to_write(self) -> contracts.PlaylistWrite:
        data = {field: value for field, value in self.validated_data.items() if field in _WRITE_FIELDS}
        if "_create_in_folder" in self.validated_data:
            data["create_in_folder"] = self.validated_data["_create_in_folder"]
        if data.get("type") is not None:
            data["type"] = contracts.PlaylistType(data["type"])
        return contracts.PlaylistWrite(fields_set=frozenset(data), **data)


class SessionRecordingPlaylistListQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        default=SessionRecordingPlaylistPagination.default_limit,
        min_value=0,
        help_text=f"Number of playlists to return. Defaults to 100, also for 0. Values above {PLAYLIST_LIST_MAX_LIMIT} are capped.",
    )
    offset = serializers.IntegerField(
        required=False, default=0, min_value=0, help_text="Number of playlists to skip. Defaults to 0."
    )


class SessionRecordingPlaylistRecordingsQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False, default=50, min_value=1, help_text="Number of recordings to return. Defaults to 50."
    )
    offset = serializers.IntegerField(
        required=False, default=0, min_value=0, help_text="Number of recordings to skip. Defaults to 0."
    )


def _list_filters(params: dict[str, str]) -> contracts.PlaylistListFilters:
    return contracts.PlaylistListFilters(
        order=params.get("order") or None,
        created_by_viewer="user" in params,
        created_by=int(params["created_by"]) if "created_by" in params else None,
        type=params.get("type"),
        collection_type=params.get("collection_type"),
        pinned="pinned" in params,
        date_from=params.get("date_from"),
        date_to=params.get("date_to"),
        search=params.get("search"),
        session_recording_id=params.get("session_recording_id"),
    )


def _session_recording_ids(request: Request) -> list[str]:
    session_recording_ids = request.data.get("session_recording_ids", [])

    if not session_recording_ids or not isinstance(session_recording_ids, list):
        raise ValidationError("session_recording_ids must be provided as a non-empty array")

    if len(session_recording_ids) > 20:
        raise ValidationError("Cannot process more than 20 recordings at once")

    # The ids reach one Postgres query together, so a single id Postgres can't store would fail the whole batch.
    # CharField refuses what the column can't hold: blanks, over-long values, NUL and lone surrogates.
    session_id_field = serializers.CharField(max_length=200)
    try:
        return [session_id_field.run_validation(session_id) for session_id in session_recording_ids]
    except serializers.ValidationError:
        raise ValidationError("session_recording_ids must contain only session ids")


@extend_schema(tags=["replay"])
class SessionRecordingPlaylistViewSet(
    TeamAndOrgViewSetMixin, AccessControlViewSetMixin, ForbidDestroyModel, viewsets.GenericViewSet
):
    scope_object = "session_recording_playlist"
    scope_object_read_actions = ["list", "retrieve", "recordings"]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "modify_recordings",
        "bulk_add_recordings",
        "bulk_delete_recordings",
    ]
    # The facade reads playlists; the viewset holds no queryset.
    queryset = None
    path_parameters = {"short_id": str}
    serializer_class = SessionRecordingPlaylistSerializer
    throttle_classes = [ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle]
    pagination_class = SessionRecordingPlaylistPagination
    lookup_field = "short_id"

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Scope parity with the recordings list: a filters playlist's recordings action parses
        # the same query params into a RecordingsQuery, so the experiment_exposure filter reads
        # experiment data here too. The result replaces the default, so both are listed.
        if getattr(view, "action", None) == "recordings" and request.query_params.get("experiment_exposure"):
            return ["session_recording_playlist:read", "experiment:read"]
        return None

    def read_object(self) -> contracts.Playlist | None:
        try:
            return api.get_playlist(
                team_id=self.team_id,
                short_id=self.kwargs[self.lookup_field],
                # Soft-deleted playlists can be brought back with a PATCH request
                include_deleted=self.action.endswith("update"),
            )
        except contracts.PlaylistNotFoundError:
            return None

    def object_access_ref(self, record: contracts.Playlist) -> ObjectAccessRef:
        return ObjectAccessRef(
            resource="session_recording_playlist",
            id=str(record.id),
            team_id=self.team_id,
            created_by_id=record.created_by_id,
        )

    def _list_access(self) -> ObjectIds | None:
        """The access control narrowing a queryset list gets from TeamAndOrgViewSetMixin, with the same gates."""
        if is_service_auth(self.request):
            return None
        include_all_if_admin = self.request.GET.get("admin_include_all") == "true"
        return authorization.list_objects(
            resource=Resource(type=ResourceType.SESSION_RECORDING_PLAYLIST, project_id=self.team.id),
            # QUERY is the list filter with every row for an org admin, which is what `admin_include_all` asks for.
            action=Action.QUERY if include_all_if_admin else Action.VIEW,
            creator_exempt=True,
        )

    def _write(self, write: Callable[[], contracts.PlaylistWithCounts]) -> contracts.PlaylistWithCounts:
        try:
            return write()
        except contracts.PlaylistWriteRejectedError as rejected:
            raise ValidationError(str(rejected))

    # The docstring is the operation's published description, and the parameters keep the documented filters.
    @extend_schema(
        parameters=[
            OpenApiParameter("created_by", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("short_id", OpenApiTypes.STR, OpenApiParameter.QUERY),
        ]
    )
    @tracer.start_as_current_span("session_recording_playlists_list")
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Override list to include synthetic playlists.

        Synthetics have no DB row, so we compute each one's position in the merged
        sort and split the requested page between synthetics and a DB queryset slice.
        The merge/rank/sort is all in-memory, so each phase is wrapped in a span and
        the input sizes are recorded as span attributes — a slow response on a team
        with many playlists then shows up as a wide span against a large db_count.
        """
        # Bad paging input answers 400 rather than a silent fall back to the first page.
        SessionRecordingPlaylistListQuerySerializer(data=request.GET).is_valid(raise_exception=True)
        filters = _list_filters(request.GET.dict())
        access = self._list_access()
        return facade_page_response(
            self,
            lambda page: api.list_playlists(
                team=self.team, user=cast(User, request.user), filters=filters, access=access, page=page
            ),
        )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        playlist = api.playlist_with_counts(team=self.team, user=cast(User, request.user), playlist=self.get_object())
        return Response(self.get_serializer(playlist).data)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = SessionRecordingPlaylistSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        playlist = self._write(
            lambda: api.create_playlist(
                team=self.team, user=user, was_impersonated=is_impersonated(request), write=serializer.to_write()
            )
        )
        report_user_action(
            user=user,
            event="recording playlist created",
            properties={
                "playlist_id": playlist.short_id,
                "playlist_type": playlist.type,
                "creation_method": serializer.validated_data.get("creation_method"),
            },
            team=self.team,
            request=request,
        )
        return Response(self.get_serializer(playlist).data, status=status.HTTP_201_CREATED)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._update(request, partial=False)

    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._update(request, partial=True)

    def _update(self, request: Request, *, partial: bool) -> Response:
        current = self.get_object()
        serializer = SessionRecordingPlaylistSerializer(
            data=request.data, partial=partial, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        playlist = self._write(
            lambda: api.update_playlist(
                team=self.team,
                user=user,
                was_impersonated=is_impersonated(request),
                playlist=current,
                write=serializer.to_write(),
            )
        )
        report_user_action(
            user=user,
            event="recording playlist updated",
            properties={
                "playlist_id": playlist.short_id,
                "playlist_type": playlist.type,
                "updated_fields": sorted(serializer.validated_data.keys() - {"type", "creation_method"}),
            },
            team=self.team,
            request=request,
        )
        return Response(self.get_serializer(playlist).data)

    # As of now, you can only "update" a session recording by adding or removing a recording from a static playlist
    @action(methods=["GET"], detail=True, url_path="recordings")
    def recordings(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(team_id=self.team.id, product=Product.REPLAY, feature=Feature.QUERY)
        playlist = self.get_object()

        paging = SessionRecordingPlaylistRecordingsQuerySerializer(data=request.GET)
        paging.is_valid(raise_exception=True)

        page = api.playlist_recordings(
            team=self.team,
            user=cast(User, request.user),
            playlist=playlist,
            params=request.GET.dict(),
            limit=paging.validated_data["limit"],
            offset=paging.validated_data["offset"],
        )
        # No list-view marker in the context, so each recording loads its linked issues.
        team = self.team
        return recording_serializers.list_recordings_response(page, context={"get_team": lambda: team})

    # As of now, you can only "update" a session recording by adding or removing a recording from a static playlist
    @extend_schema(parameters=[OpenApiParameter("session_recording_id", OpenApiTypes.STR, OpenApiParameter.PATH)])
    @action(
        methods=["POST", "DELETE"],
        detail=True,
        url_path="recordings/(?P<session_recording_id>[^/.]+)",
    )
    def modify_recordings(
        self,
        request: Request,
        session_recording_id: str,
        *args: Any,
        **kwargs: Any,
    ) -> Response:
        playlist = self.get_object()

        if playlist.is_synthetic:
            raise ValidationError(SYNTHETIC_PLAYLIST_ADD_ERROR)

        # TODO: Maybe we need to save the created_at date here properly to help with filtering
        if request.method == "POST":
            if playlist.type == contracts.PlaylistType.FILTERS:
                raise ValidationError("Cannot add recordings to a playlist that is type 'filters'.")
            try:
                api.add_recording_to_playlist(team_id=self.team.id, playlist=playlist, session_id=session_recording_id)
            except contracts.RecordingNotFoundError:
                raise NotFound("Recording not found.")
            return Response({"success": True})

        api.remove_recording_from_playlist(team_id=self.team.id, playlist=playlist, session_id=session_recording_id)
        return Response({"success": True})

    @extend_schema(exclude=True)
    @action(
        methods=["POST"],
        detail=True,
        url_path="recordings/bulk_add",
    )
    def bulk_add_recordings(
        self,
        request: Request,
        *args: Any,
        **kwargs: Any,
    ) -> Response:
        playlist = self.get_object()

        if playlist.is_synthetic:
            raise ValidationError(SYNTHETIC_PLAYLIST_ADD_ERROR)

        session_recording_ids = _session_recording_ids(request)

        if playlist.type == contracts.PlaylistType.FILTERS:
            raise ValidationError("Cannot add recordings to a playlist that is type 'filters'.")

        added_count = api.add_recordings_to_playlist(
            team_id=self.team.id, playlist=playlist, session_ids=session_recording_ids
        )
        return Response({"success": True, "added_count": added_count, "total_requested": len(session_recording_ids)})

    @extend_schema(exclude=True)
    @action(
        methods=["POST"],
        detail=True,
        url_path="recordings/bulk_delete",
    )
    def bulk_delete_recordings(
        self,
        request: Request,
        *args: Any,
        **kwargs: Any,
    ) -> Response:
        playlist = self.get_object()
        session_recording_ids = _session_recording_ids(request)
        deleted_count = api.remove_recordings_from_playlist(
            team_id=self.team.id, playlist=playlist, session_ids=session_recording_ids
        )
        return Response(
            {"success": True, "deleted_count": deleted_count, "total_requested": len(session_recording_ids)}
        )

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=True)
    def playlist_viewed(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        playlist = self.get_object()

        if request.user.is_anonymous:
            raise ValidationError("Only authenticated users can mark a playlist as viewed.")

        viewed_at = now()
        file_system_entry = api.mark_playlist_viewed(
            team_id=self.team.id, user_id=cast(User, request.user).id, playlist=playlist, viewed_at=viewed_at
        )
        log_api_file_system_view(
            request,
            FileSystemRepresentation(
                base_folder=file_system_entry.base_folder,
                type=file_system_entry.type,
                ref=file_system_entry.ref,
                name=file_system_entry.name,
                href=file_system_entry.href,
                meta=file_system_entry.meta,
                should_delete=file_system_entry.should_delete,
                surface=file_system_entry.surface,
            ),
            viewed_at=viewed_at,
            team_id=self.team.id,
        )

        return Response({"success": True})
