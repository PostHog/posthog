from __future__ import annotations

import re
import json
import struct
import asyncio
import builtins
from functools import cached_property
from typing import Any, cast
from urllib.parse import quote, urlparse

from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

import structlog
import posthoganalytics
from clickhouse_driver.errors import ServerException
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_field,
    extend_schema_serializer,
    extend_schema_view,
)
from opentelemetry import trace
from prometheus_client import Counter, Histogram
from rest_framework import exceptions, request, serializers, status, viewsets
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.mixins import UpdateModelMixin
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.utils.encoders import JSONEncoder
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_random_exponential

from posthog.schema import MatchingEventsResponse, ProductIntentContext, ProductKey, RecordingsQuery

from posthog.hogql.errors import ExposedHogQLError

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.person import MinimalPersonSerializer
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import ServerTimingsGathered, action, safe_clickhouse_string
from posthog.auth import (
    ExportRendererAuthentication,
    JwtAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    SessionAuthentication,
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
)
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.dataclasses import frozen
from posthog.errors import ExposedCHQueryError
from posthog.event_usage import report_user_action
from posthog.exceptions import ClickHouseAtCapacity
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Detail, log_activity
from posthog.models.person.missing_person import MissingPerson
from posthog.models.person.person import Person
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.oauth_provenance import get_oauth_access_token
from posthog.permissions import request_subject
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.session_replay.backend.facade import api as session_replay_api
from products.session_replay.backend.facade.contracts import (
    MAX_CONSOLE_LOGS_PAGE_SIZE,
    MAX_CONSOLE_MESSAGE_LENGTH,
    ConsoleLogLevel,
    Recording,
    RecordingBlock,
    RecordingBlockFetchError,
    RecordingDeletedError,
    RecordingPerson,
    RecordingsPage,
    RegexSuggestionError,
    ReplayBlocksToken,
)
from products.session_replay.backend.presentation import rate_limits
from products.session_replay.backend.presentation.rate_limits import OTEL_PLAYBACK
from products.session_replay.backend.presentation.views.external_references import (
    SessionRecordingExternalReferenceSerializer,
)

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


MAX_RECORDINGS_PER_BULK_ACTION = 20

# Matches recording-api's MAX_DELETE_SESSION_IDS — one downstream call per delete batch.
MAX_RECORDINGS_PER_BULK_DELETE = 100

SNAPSHOTS_BY_PERSONAL_API_KEY_COUNTER = Counter(
    "snapshots_personal_api_key_counter",
    "Requests for recording snapshots per personal api key",
    labelnames=["key_label", "source"],
)

SNAPSHOT_SOURCE_REQUESTED = Counter(
    "session_snapshots_requested_counter",
    "When calling the API and providing a concrete snapshot type to load.",
    labelnames=["source", "is_personal_api_key", "auth_type"],
)

GATHER_RECORDING_SOURCES_HISTOGRAM = Histogram(
    "session_snapshots_gather_recording_sources_histogram",
    "Time taken to gather recording sources",
    labelnames=["blob_version"],
)

STREAM_RESPONSE_TO_CLIENT_HISTOGRAM = Histogram(
    "session_snapshots_stream_response_to_client_histogram",
    "Time taken to stream a session snapshot to the client",
    labelnames=["blob_version", "decompress"],
)

FETCH_BLOCKS_HISTOGRAM = Histogram(
    "session_snapshots_fetch_blocks_seconds",
    "Time taken to fetch recording blocks from storage",
    labelnames=["decompress"],
)

# The replay asset proxy serves only the web player under a login session, a share link, or an export.
# Every OAuth client gets no token, which includes the player in standalone OAuth mode, and so do personal API keys.
_PLAYER_AUTHENTICATION_CLASSES = (
    SessionAuthentication,
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
    ExportRendererAuthentication,
)

# Every blob key in a range becomes a block that recording-api decompresses and holds in memory to serve.
SNAPSHOT_MAX_BLOB_KEYS_PLAYER = 100

SNAPSHOT_MAX_BLOB_KEYS_SCRIPTED = 20


def _max_snapshot_blob_keys(request: Request) -> int:
    authenticator = getattr(request, "successful_authenticator", None)
    if isinstance(authenticator, (*_PLAYER_AUTHENTICATION_CLASSES, JwtAuthentication)):
        return SNAPSHOT_MAX_BLOB_KEYS_PLAYER
    application = getattr(get_oauth_access_token(request), "application", None)
    # Only staff can mark an application first-party, so a client cannot opt itself into the player limit.
    if application is not None and application.is_first_party:
        return SNAPSHOT_MAX_BLOB_KEYS_PLAYER
    return SNAPSHOT_MAX_BLOB_KEYS_SCRIPTED


def _replay_proxy_token_for_player(request: Request, team_id: int) -> str | None:
    if not isinstance(getattr(request, "successful_authenticator", None), _PLAYER_AUTHENTICATION_CLASSES):
        return None
    return session_replay_api.replay_proxy_token(team_id=team_id)


def _replay_blocks_viewer(request) -> str | None:
    """Who the player is watching as, for the block URLs and the per-viewer rate limit. A team's exports share one viewer,
    so an export cannot use up its creator's rate limit, and creating many exports does not add budget. None for any
    caller that is not the player, which keeps reading blocks through Django. Share links also stay on Django, because a
    block token cannot see a share being disabled or its password revoked."""
    authenticator = getattr(request, "successful_authenticator", None)
    if not isinstance(request.user, User):
        return None
    if isinstance(authenticator, ExportRendererAuthentication):
        return f"e{authenticator.team_id}"
    if isinstance(authenticator, SessionAuthentication):
        return f"u{request.user.pk}"
    return None


@frozen
class ReplayBlocksAccess:
    path_prefix: str
    token: ReplayBlocksToken


def _replay_blocks_access_for_player(request: Request, team_id: int, session_id: str) -> ReplayBlocksAccess | None:
    viewer = _replay_blocks_viewer(request)
    if viewer is None:
        return None
    token = session_replay_api.replay_blocks_token(team_id=team_id, session_id=session_id, viewer=viewer)
    if token is None:
        return None
    return ReplayBlocksAccess(
        path_prefix=f"/replay-blocks/{team_id}/{quote(session_id, safe='')}/{viewer}/", token=token
    )


class SurrogatePairSafeJSONEncoder(JSONEncoder):
    def encode(self, o):
        return safe_clickhouse_string(super().encode(o), with_counter=False)


class SurrogatePairSafeJSONRenderer(JSONRenderer):
    """
    Blob snapshots are compressed data which we pass through from blob storage.
    Realtime snapshot API returns "bare" JSON from Redis.
    We can be sure that the "bare" data could contain surrogate pairs
    from the browser's console logs.

    This JSON renderer ensures that the stringified JSON does not have any unescaped surrogate pairs.

    Because it has to override the encoder, it can't use orjson.
    """

    encoder_class = SurrogatePairSafeJSONEncoder


def _person_for_serializer(recording: Recording, person: RecordingPerson | None) -> Person | MissingPerson:
    if person is None:
        return MissingPerson(team_id=recording.team_id, distinct_id=recording.distinct_id or "")
    # MinimalPersonSerializer reads a person model, so the contract fills an unsaved one.
    model = Person(
        id=person.id,
        uuid=person.uuid,
        team_id=recording.team_id,
        properties=person.properties,
        created_at=person.created_at,
        last_seen_at=person.last_seen_at,
    )
    model._distinct_ids = person.distinct_ids
    return model


@extend_schema_field(MinimalPersonSerializer)
class RecordingPersonField(serializers.Field):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(source="*", **kwargs)

    @cached_property
    def _person_serializer(self) -> MinimalPersonSerializer:
        # A listing renders every row through one bound field, so build the person serializer once per page.
        return MinimalPersonSerializer(context=self.context)

    def to_representation(self, value: Recording) -> dict[str, Any]:
        return self._person_serializer.to_representation(_person_for_serializer(value, value.person))


class SessionRecordingSerializer(serializers.Serializer):
    id = serializers.CharField(source="session_id", read_only=True)
    distinct_id = serializers.CharField(read_only=True, allow_null=True)
    viewed = serializers.SerializerMethodField()
    viewers = serializers.SerializerMethodField()
    recording_duration = serializers.IntegerField(source="duration", read_only=True)
    active_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    inactive_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    start_time = serializers.DateTimeField(read_only=True, allow_null=True)
    end_time = serializers.DateTimeField(read_only=True, allow_null=True)
    click_count = serializers.IntegerField(read_only=True, allow_null=True)
    keypress_count = serializers.IntegerField(read_only=True, allow_null=True)
    mouse_activity_count = serializers.IntegerField(read_only=True, allow_null=True)
    console_log_count = serializers.IntegerField(read_only=True, allow_null=True)
    console_warn_count = serializers.IntegerField(read_only=True, allow_null=True)
    console_error_count = serializers.IntegerField(read_only=True, allow_null=True)
    start_url = serializers.CharField(read_only=True, allow_null=True)
    person = RecordingPersonField(required=False)
    retention_period_days = serializers.IntegerField(read_only=True, allow_null=True)
    expiry_time = serializers.DateTimeField(read_only=True, allow_null=True)
    recording_ttl = serializers.IntegerField(read_only=True, allow_null=True)
    snapshot_source = serializers.CharField(read_only=True, allow_null=True)
    snapshot_library = serializers.CharField(read_only=True, allow_null=True)
    ongoing = serializers.SerializerMethodField()
    activity_score = serializers.SerializerMethodField()
    external_references = serializers.SerializerMethodField()
    matches_filters = serializers.SerializerMethodField(
        help_text="Whether this recording matched the filters of the listing query that returned it. "
        "False only when a recording requested via session_recording_id was included despite not matching the filters."
    )
    total_size = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Total stored size of the recording's snapshot data in bytes. "
        "Only populated when the recording's metadata is loaded, e.g. on retrieve; null in list responses.",
    )
    event_count = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Number of captured rrweb events in the recording. "
        "Only populated when the recording's metadata is loaded, e.g. on retrieve; null in list responses.",
    )

    def get_ongoing(self, obj: Recording) -> bool:
        # The schema says bool, but a recording whose metadata was not loaded returns null.
        return cast(bool, obj.ongoing)

    def get_matches_filters(self, obj: Recording) -> bool:
        return obj.matches_filters

    def get_viewed(self, obj: Recording) -> bool:
        return obj.viewed

    def get_viewers(self, obj: Recording) -> list[str]:
        # The schema says a list, but a recording whose viewers were not loaded returns null.
        return cast(list[str], obj.viewers)

    def get_activity_score(self, obj: Recording) -> float | None:
        return obj.activity_score

    def get_external_references(self, obj: Recording) -> list[dict]:
        """Load external references (linked issues) for this recording"""

        # Skip loading in list views to prevent N+1 queries
        view = self.context.get("view")
        if view and getattr(view, "action", None) == "list":
            return []

        references = session_replay_api.list_external_references(team_id=obj.team_id, session_id=obj.session_id)
        return list(SessionRecordingExternalReferenceSerializer(references, many=True).data)


class SessionRecordingSharedSerializer(serializers.Serializer):
    id = serializers.CharField(source="session_id", read_only=True)
    recording_duration = serializers.IntegerField(source="duration", read_only=True)
    start_time = serializers.DateTimeField(read_only=True, allow_null=True)
    end_time = serializers.DateTimeField(read_only=True, allow_null=True)


class SessionRecordingSnapshotsSourceSerializer(serializers.Serializer):
    source = serializers.CharField()  # type: ignore
    start_timestamp = serializers.DateTimeField(allow_null=True)
    end_timestamp = serializers.DateTimeField(allow_null=True)
    blob_key = serializers.CharField(allow_null=True)
    url = serializers.CharField(
        required=False,
        help_text="Same-origin path where the player fetches this block directly, sending block_token as a Bearer token. Absent when the block must be read through this endpoint.",
    )


class SessionRecordingSourcesSerializer(serializers.Serializer):
    sources = serializers.ListField(child=SessionRecordingSnapshotsSourceSerializer(), required=False)
    snapshots = serializers.ListField(required=False)
    replay_proxy_token = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Short-lived token that the player sends to the replay asset proxy with each font or script request. Null when this install has no proxy signing key.",
    )
    block_token = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Short-lived token for the source urls, scoped to this recording. Null when no source has a url.",
    )
    block_token_expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When block_token expires. List the sources again for a new one.",
    )


class SessionRecordingUpdateSerializer(serializers.Serializer):
    viewed = serializers.BooleanField(required=False)
    analyzed = serializers.BooleanField(required=False)
    player_metadata = serializers.JSONField(required=False)

    def validate(self, data):
        if not data.get("viewed") and not data.get("analyzed"):
            raise serializers.ValidationError("At least one of 'viewed' or 'analyzed' must be provided.")

        return data


class SessionRecordingSnapshotsRequestSerializer(serializers.Serializer):
    # shared
    # need to ignore type here because mypy is being weird
    source = serializers.CharField(required=False, allow_null=True)  # type: ignore
    blob_key = serializers.CharField(required=False, allow_blank=True, help_text="Single blob key to fetch")
    decompress = serializers.BooleanField(
        default=True,
        help_text="Whether to decompress blocks server-side (default: True for backward compatibility)",
    )

    # v2
    start_blob_key = serializers.CharField(required=False, allow_blank=True, help_text="Start of blob key range")
    end_blob_key = serializers.CharField(required=False, allow_blank=True, help_text="End of blob key range")

    # v1
    if_none_match = serializers.SerializerMethodField()

    def get_if_none_match(self) -> str | None:
        return self.context.get("if_none_match")

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        source = data.get("source")
        start_blob_key = data.get("start_blob_key")
        end_blob_key = data.get("end_blob_key")
        if source not in ["blob_v2", None]:
            raise exceptions.ValidationError("Invalid source must be one of [blob_v2, None]")

        # Validate blob_v2 parameters
        if source == "blob_v2":
            if not start_blob_key or not end_blob_key:
                raise serializers.ValidationError("Must provide both start blob key and end blob key")

            try:
                data["min_blob_key"] = int(start_blob_key)
                data["max_blob_key"] = int(end_blob_key)
            except (ValueError, TypeError):
                raise serializers.ValidationError("Blob keys must be integers")

            max_blobs_allowed = self.context["max_blob_keys"]
            if int(end_blob_key) - int(start_blob_key) > max_blobs_allowed:
                raise serializers.ValidationError(f"Cannot request more than {max_blobs_allowed} blob keys at once")

        return data


# Schema-only; enforcement stays in the view to preserve the pre-existing error contract.
class SessionRecordingBulkDeleteRequestSerializer(serializers.Serializer):
    session_recording_ids = serializers.ListField(
        child=serializers.CharField(),
        min_length=1,
        max_length=MAX_RECORDINGS_PER_BULK_DELETE,
        help_text=f"Session IDs of the recordings to delete (max {MAX_RECORDINGS_PER_BULK_DELETE} per call).",
    )
    date_from = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Earliest start time of the recordings, as an ISO date or a relative offset like '-30d'. "
        "Providing this narrows the lookup and speeds up the request; defaults to the project's "
        "recording retention period.",
    )


class SessionRecordingBulkDeleteResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(
        help_text="True when no deletion attempt failed. IDs that were not found, or that the caller lacks edit "
        "access to, are skipped rather than failed — compare deleted_count to total_requested to detect skips."
    )
    deleted_count = serializers.IntegerField(help_text="Number of recordings that were deleted.")
    total_requested = serializers.IntegerField(help_text="Number of session recording IDs in the request.")
    failed_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text="Session IDs that were found but could not be deleted. These can be retried.",
    )


class SessionRecordingConsoleLogsRequestSerializer(serializers.Serializer):
    level = serializers.ChoiceField(
        choices=ConsoleLogLevel.choices,
        required=False,
        help_text="Only return entries at this level. Omit to return every level.",
    )
    after = serializers.DateTimeField(
        required=False,
        help_text="Only return entries at or after this ISO 8601 timestamp. "
        "The results never extend outside the recording's own start and end time.",
    )
    before = serializers.DateTimeField(
        required=False,
        help_text="Only return entries at or before this ISO 8601 timestamp. "
        "The results never extend outside the recording's own start and end time.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=MAX_CONSOLE_LOGS_PAGE_SIZE,
        help_text=f"Maximum number of entries to return (1-{MAX_CONSOLE_LOGS_PAGE_SIZE}, default 100).",
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text="Number of entries to skip. Use with `limit` to page through a long recording.",
    )


class SessionRecordingConsoleLogEntrySerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField(help_text="When the browser logged the message.")
    level = serializers.ChoiceField(choices=ConsoleLogLevel.choices, help_text="Console level of the message.")
    message = serializers.CharField(
        help_text=f"The logged text. String arguments are joined with spaces, and non-string arguments are left out. "
        f"Cut to {MAX_CONSOLE_MESSAGE_LENGTH} characters."
    )
    truncated = serializers.BooleanField(help_text="True when the message was cut to fit the length limit.")


class SessionRecordingConsoleLogsResponseSerializer(serializers.Serializer):
    results = SessionRecordingConsoleLogEntrySerializer(
        many=True, help_text="Console log entries in chronological order."
    )
    has_more = serializers.BooleanField(help_text="True when more entries exist after this page.")
    console_log_capture_enabled = serializers.BooleanField(
        help_text="Whether the project captures console logs now. When false, an empty result means that nothing "
        "was captured, not that the session had no console output."
    )
    logs_expired = serializers.BooleanField(
        help_text="True when the recording started longer ago than the console log retention period. "
        "The recording can still exist after its console log entries are deleted. Entries expire one at a time, "
        "so a recording close to the retention period can already miss its earliest entries while this is false."
    )


@extend_schema_serializer(many=False)
class SessionRecordingListResponseSerializer(serializers.Serializer):
    results = SessionRecordingSerializer(many=True, help_text="Recordings on this page.")
    has_next = serializers.BooleanField(help_text="Whether more recordings match the query after this page.")
    version = serializers.IntegerField(help_text="Version of the listing response format.")
    next_cursor = serializers.CharField(
        required=False,
        help_text="Cursor for the next page. Send it back as `after` to load the next page. "
        "Absent when the query does not page by cursor or there is no next page.",
    )


def list_recordings_response(listing_result: RecordingsPage, context: dict[str, Any]) -> Response:
    session_recording_serializer = SessionRecordingSerializer(listing_result.recordings, context=context, many=True)
    results = session_recording_serializer.data

    response_data: dict[str, Any] = {
        "results": results,
        "has_next": listing_result.has_next,
        "version": 4,
    }
    if listing_result.next_cursor is not None:
        response_data["next_cursor"] = listing_result.next_cursor

    response = Response(response_data)
    response.headers["Server-Timing"] = listing_result.timings_header

    return response


class _SessionRecordingListViewShim:
    """Minimal view shim so SessionRecordingSerializer skips list-view N+1 loads."""

    action = "list"


def session_recording_list_serializer_context(team: Team) -> dict[str, Any]:
    return {"view": _SessionRecordingListViewShim(), "get_team": lambda: team}


def run_recordings_list_query(
    query: RecordingsQuery,
    *,
    user: User | None,
    team: Team,
    allow_event_property_expansion: bool = False,
) -> dict[str, Any]:
    """Fetch and serialize recordings the same way as SessionRecordingViewSet.list."""
    listing_result = session_replay_api.list_recordings(
        team=team,
        user=user,
        query=query,
        allow_event_property_expansion=allow_event_property_expansion,
    )
    response = list_recordings_response(listing_result, context=session_recording_list_serializer_context(team))
    return cast(dict[str, Any], response.data)


class SessionRecordingAtCapacity(Throttled):
    wait: int
    default_detail = "ClickHouse is at capacity. Try again later."

    def __init__(self, *, wait: int) -> None:
        # Passing wait to Throttled's constructor also changes the response body.
        super().__init__()
        self.wait = wait


def _length_prefix_blocks(blocks: list[bytes]) -> bytes:
    chunks = []
    for block in blocks:
        chunks.append(struct.pack(">I", len(block)))
        chunks.append(block)
    return b"".join(chunks)


def clean_referer_url(current_url: str | None) -> str:
    try:
        parsed_url = urlparse(current_url)
        path = str(parsed_url.path) if parsed_url.path else "unknown"

        path = re.sub(r"^/?project/\d+", "", path)

        # matches person or persons
        path = re.sub(r"^/?persons?/.*$", "person-page", path)

        path = re.sub(r"^/?insights/[^/]+/edit$", "insight-edit", path)

        path = re.sub(r"^/?insights/[^/]+$", "insight", path)

        path = re.sub(r"^/?data-management/events/[^/]+$", "data-management-events", path)
        path = re.sub(r"^/?data-management/actions/[^/]+$", "data-management-actions", path)

        path = re.sub(r"^/?replay/[a-fA-F0-9-]+$", "replay-direct", path)
        path = re.sub(r"^/?replay/playlists/.+$", "replay-playlists-direct", path)

        # remove leading and trailing slashes
        path = re.sub(r"^/+|/+$", "", path)
        path = re.sub("/", "-", path)
        return path or "unknown"
    except Exception as e:
        capture_exception(e, additional_properties={"current_url": current_url, "function_name": "clean_referer_url"})
        return "unknown"


# NOTE: Could we put the sharing stuff in the shared mixin :thinking:
class ExportRendererRecordingPermission(BasePermission):
    def has_permission(self, request: Request, view: Any) -> bool:
        authenticator = request.successful_authenticator
        if not isinstance(authenticator, ExportRendererAuthentication):
            return True

        recording_id = authenticator.export_context.get("session_recording_id")
        return (
            isinstance(recording_id, str)
            and view.action in {"retrieve", "snapshots"}
            and str(view.kwargs.get("pk")) == recording_id
        )


# The recording id is a session id. The docs keep the type and description the model's primary key gave it.
_RECORDING_ID_PARAMETER = OpenApiParameter(
    "id",
    OpenApiTypes.UUID,
    OpenApiParameter.PATH,
    description="A UUID string identifying this session recording.",
)


@extend_schema(tags=["replay"])
@extend_schema_view(
    retrieve=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    update=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    partial_update=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    destroy=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
    console_logs=extend_schema(parameters=[_RECORDING_ID_PARAMETER]),
)
class SessionRecordingViewSet(
    TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.GenericViewSet, UpdateModelMixin
):
    authentication_classes = [ExportRendererAuthentication]
    permission_classes = [ExportRendererRecordingPermission]
    scope_object = "session_recording"
    scope_object_read_actions = ["list", "retrieve", "snapshots", "console_logs"]
    throttle_classes = [ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle]
    serializer_class = SessionRecordingSerializer
    sharing_enabled_actions = ["retrieve", "snapshots", "snapshot_file"]

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Scope parity with the experiments API: the experiment_exposure filter reads
        # experiment data through the recordings list, so a token needs experiment:read on
        # top of the replay scope. The result replaces the default, so both are listed.
        if getattr(view, "action", None) == "list" and request.query_params.get("experiment_exposure"):
            return ["session_recording:read", "experiment:read"]
        return None

    def get_serializer_class(self) -> type[serializers.Serializer]:
        if isinstance(self.request.successful_authenticator, SharingAccessTokenAuthentication):
            return SessionRecordingSharedSerializer
        else:
            return SessionRecordingSerializer

    def read_object(self) -> Recording:
        recording = session_replay_api.get_recording(team=self.team, session_id=self.kwargs["pk"])
        # Share tokens and access rules trust the route's team, so a record from any other team is not found.
        if recording.team_id != self.team_id:
            raise NotFound("Recording not found")
        return recording

    def object_access_ref(self, record: Recording) -> ObjectAccessRef:
        return ObjectAccessRef(
            resource="session_recording", id=str(record.id), team_id=self.team_id, created_by_id=None
        )

    def get_throttles(self) -> builtins.list[BaseThrottle]:
        if isinstance(
            self.request.successful_authenticator,
            SharingAccessTokenAuthentication | SharingPasswordProtectedAuthentication,
        ):
            # Sharing-token requests get a per-token cap instead of per-IP / per-team.
            return [rate_limits.SharingTokenReplayThrottle()]
        if self.action == "list":
            return [
                *super().get_throttles(),
                rate_limits.ListingBurstRateThrottle(),
                rate_limits.ListingSustainedRateThrottle(),
            ]
        if self.action == "snapshots":
            return [
                *super().get_throttles(),
                rate_limits.SnapshotsBurstRateThrottle(),
                rate_limits.SnapshotsSustainedRateThrottle(),
            ]
        return super().get_throttles()

    @extend_schema(responses={200: SessionRecordingListResponseSerializer(many=False)})
    def list(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        user_distinct_id = cast(User, request.user).distinct_id
        auth_type = rate_limits.request_auth_type(request)

        try:
            with tracer.start_as_current_span("list_recordings", kind=trace.SpanKind.SERVER):
                try:
                    trace.get_current_span().set_attribute("team_id", self.team_id)
                    trace.get_current_span().set_attribute("distinct_id", user_distinct_id or "unknown")
                    trace.get_current_span().set_attribute("auth_type", auth_type)
                except Exception as e:
                    # if this fails, we don't want to fail the request
                    # so we log it and continue
                    posthoganalytics.capture_exception(
                        e, distinct_id=user_distinct_id or "unknown", properties={"while": "setting tracing attributes"}
                    )

                params = request.GET.dict()
                allow_event_property_expansion = params.pop("add_events_to_property_queries", "0") == "1"
                filter_session_ids_by_date = params.pop("filter_session_ids_by_date", "0") == "1"
                with tracer.start_as_current_span("convert_filters"):
                    query = session_replay_api.recordings_query_from_params(params)

                if query.comment_text:
                    with tracer.start_as_current_span("search_comments"):
                        query.session_ids = session_replay_api.commented_session_ids(team=self.team, query=query)

                self._maybe_report_recording_list_filters_changed(request, team=self.team)
                with tracer.start_as_current_span("query_for_recordings"):
                    query_results = session_replay_api.list_recordings(
                        team=self.team,
                        user=cast(User, request.user),
                        query=query,
                        allow_event_property_expansion=allow_event_property_expansion,
                        # Explicit handoffs can include sessions outside the default date window.
                        bypass_date_window_for_session_ids=not filter_session_ids_by_date,
                        allow_combined_event_filters=True,
                    )

                with tracer.start_as_current_span("make_response"):
                    response = list_recordings_response(
                        query_results,
                        context=self.get_serializer_context(),
                    )

                    return response
        except ClickHouseAtCapacity as e:
            rate_limits.count_session_recording_throttled(location="clickhouse_at_capacity", auth_type=auth_type)
            raise SessionRecordingAtCapacity(wait=e.wait) from e
        except (ExposedHogQLError, ExposedCHQueryError) as e:
            # A bad filter or query (e.g. a property referencing a field that doesn't exist on the
            # event) is the caller's problem, not a server error. Surface the actual reason as a 400
            # instead of collapsing it into a generic 500.
            raise exceptions.ValidationError(str(e), getattr(e, "code_name", None))
        except exceptions.APIException:
            # ValidationError, Throttled, and the ClickHouse capacity / timeout / memory-limit
            # exceptions already carry a correct status code and a user-safe message. Let DRF render
            # them as-is rather than masking a well-formed response behind a generic 500.
            raise
        except (ServerException, Exception) as e:
            if isinstance(e, ServerException) and "CHQueryErrorTimeoutExceeded" in str(e):
                rate_limits.count_session_recording_throttled(location="query_timeout_exceeded", auth_type=auth_type)
                raise Throttled(detail="Query timeout exceeded. Try again later.")

            posthoganalytics.capture_exception(
                e,
                distinct_id=user_distinct_id,
                properties={
                    "replay_feature": "listing_recordings",
                    "unfiltered_query": request.GET.dict(),
                    "error_should_alert": True,
                },
            )
            return Response({"error": "An internal server error occurred. Please try again later."}, status=500)

    @extend_schema(
        exclude=True,
        description="""
        Gets a list of event ids that match the given session recording filter.
        The filter must include a single session ID.
        And must include at least one event or action filter.
        This API is intended for internal use and might have unannounced breaking changes.""",
    )
    @action(methods=["GET"], detail=False)
    def matching_events(self, request: request.Request, *args: Any, **kwargs: Any) -> JsonResponse:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        query = session_replay_api.parse_recordings_query(request.GET.dict())

        if not query.session_ids or len(query.session_ids) != 1:
            raise exceptions.ValidationError(
                "Must specify exactly one session_id",
            )

        if not session_replay_api.recordings_query_has_event_filters(query):
            raise exceptions.ValidationError(
                "Must specify at least one event or action filter, or event properties filter",
            )

        matched = session_replay_api.matching_events(team=self.team, query=query)

        response = JsonResponse(data=MatchingEventsResponse(results=matched.events).model_dump())

        response.headers["Server-Timing"] = ServerTimingsGathered().to_header_string(matched.timings)
        return response

    @extend_schema(
        exclude=True,
        description="""
        Returns only viewed metadata about the recording.
        """,
    )
    @action(methods=["GET"], detail=True)
    def viewed(self, request: request.Request, *args: Any, **kwargs: Any) -> JsonResponse:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        recording: Recording = self.get_object()

        if request.user.is_anonymous:
            return JsonResponse({"viewed": False, "other_viewers": 0})

        viewers = session_replay_api.recording_viewers(
            team=self.team, user=cast(User, request.user), session_id=recording.session_id
        )
        return JsonResponse({"viewed": viewers.viewed, "other_viewers": len(viewers.other_viewers or [])})

    @extend_schema(exclude=True)
    @action(methods=["GET"], detail=True, url_path="capture_diagnostics")
    def capture_diagnostics(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Latest event properties for the recording's session, for the capture diagnostics panel."""
        recording = self.get_object()
        try:
            user = request.user if isinstance(request.user, User) else None
            properties = session_replay_api.latest_session_event_properties(
                team=self.team, user=user, session_id=recording.session_id
            )
        except Exception as e:
            # This panel is supplementary - a ClickHouse blip shouldn't 500 the whole endpoint,
            # it should just render empty like a session with no matching event would.
            capture_exception(e)
            properties = None
        # nosemgrep: api-response-must-match-schema -- this endpoint is excluded from the OpenAPI schema
        return Response({"properties": properties})

    @validated_request(
        query_serializer=SessionRecordingConsoleLogsRequestSerializer,
        responses={200: SessionRecordingConsoleLogsResponseSerializer},
        summary="List console logs of a session recording",
        description="Returns the browser console messages captured during a recording, oldest first.",
    )
    @action(methods=["GET"], detail=True, url_path="console_logs", pagination_class=None)
    def console_logs(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        loaded = session_replay_api.recording_with_metadata(team=self.team, recording=self.get_object())
        if loaded is None or loaded.start_time is None or loaded.end_time is None:
            raise exceptions.NotFound("Recording not found")

        params = request.validated_query_data
        page = session_replay_api.console_logs(
            team=self.team,
            user=request.user if isinstance(request.user, User) else None,
            session_id=loaded.session_id,
            recording_start=loaded.start_time,
            recording_end=loaded.end_time,
            now=timezone.now(),
            level=params.get("level"),
            after=params.get("after"),
            before=params.get("before"),
            limit=params["limit"],
            offset=params["offset"],
        )
        serializer = SessionRecordingConsoleLogsResponseSerializer(
            {
                "results": page.results,
                "has_more": page.has_more,
                "console_log_capture_enabled": bool(self.team.capture_console_log_opt_in),
                "logs_expired": page.logs_expired,
            }
        )
        return Response(serializer.data)

    # Returns metadata about the recording
    def retrieve(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)

        with tracer.start_as_current_span("retrieve_recording", kind=trace.SpanKind.SERVER):
            with tracer.start_as_current_span("get_recording_object"):
                recording = session_replay_api.recording_detail(
                    team=self.team,
                    user=None if request.user.is_anonymous else cast(User, request.user),
                    recording=self.get_object(),
                )

            if recording is None:
                raise exceptions.NotFound("Recording not found")

            with tracer.start_as_current_span("serialize_recording"):
                serializer = self.get_serializer(recording)

                return Response(serializer.data)

    def update(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        recording = session_replay_api.recording_with_metadata(team=self.team, recording=self.get_object())

        if recording is None:
            raise exceptions.NotFound("Recording not found")

        serializer = SessionRecordingUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        current_url = request.headers.get("Referer")
        player_metadata = serializer.validated_data.get("player_metadata", {})

        event_properties = {
            "cleaned_replay_path": clean_referer_url(current_url),
            "duration": player_metadata.get("recording_duration"),
            "recording_id": player_metadata.get("id"),
            "start_time": player_metadata.get("start_time"),
            "end_time": player_metadata.get("end_time"),
            # older recordings did not store this and so "null" is equivalent to web
            # but for reporting we want to distinguish between not loaded and no value to load
            "snapshot_source": player_metadata.get("snapshot_source", "unknown"),
            "snapshot_library": player_metadata.get("snapshot_library"),
        }
        user: User | AnonymousUser = cast(User | AnonymousUser, request.user)

        if isinstance(user, User) and not user.is_anonymous:
            if "viewed" in serializer.validated_data:
                session_replay_api.mark_recordings_viewed(
                    team=self.team, user=user, session_ids=[recording.session_id], bulk_viewed=False
                )
                report_user_action(
                    user=user,
                    event="recording viewed",
                    properties=event_properties,
                    team=self.team,
                    request=request,
                )

            if "analyzed" in serializer.validated_data:
                report_user_action(
                    user=user,
                    event="recording analyzed",
                    properties=event_properties,
                    team=self.team,
                    request=request,
                )

        return Response({"success": True})

    def destroy(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        recording = self.get_object()

        deleted_by = cast(User, request.user).email
        failed_ids = session_replay_api.delete_recordings(
            team_id=self.team.id, session_ids=[recording.session_id], deleted_by=deleted_by
        )
        if failed_ids:
            logger.warning(
                "single_delete_recording_api_failure",
                team_id=self.team.id,
                session_id=recording.session_id,
                deleted_by=deleted_by,
            )
            exc = exceptions.APIException(
                "Failed to delete recording via recording-api",
                code="recording_api_failure",
            )
            exc.status_code = 500
            raise exc

        report_user_action(
            user=cast(User, request.user),
            event="recording deleted",
            properties={"recording_id": recording.session_id},
            team=self.team,
            request=request,
        )
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=recording.session_id,
            scope="Replay",
            activity="deleted",
            detail=Detail(name=recording.session_id),
        )
        return Response(status=204)

    @extend_schema(
        description="Delete a batch of session recordings by session ID. Deletion is permanent and cannot be undone. "
        "IDs that don't match an existing recording are skipped and counted in `total_requested` but not "
        "`deleted_count`.",
        request=SessionRecordingBulkDeleteRequestSerializer,
        responses={200: SessionRecordingBulkDeleteResponseSerializer},
    )
    @action(methods=["POST"], detail=False, url_path="bulk_delete")
    def bulk_delete(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Bulk delete recordings via recording-api (crypto-shredding)."""

        session_recording_ids = request.data.get("session_recording_ids", [])
        date_from = request.data.get("date_from", None)

        if not session_recording_ids or not isinstance(session_recording_ids, list):
            raise exceptions.ValidationError("session_recording_ids must be provided as a non-empty array")

        if len(session_recording_ids) > MAX_RECORDINGS_PER_BULK_DELETE:
            raise exceptions.ValidationError(
                f"Cannot process more than {MAX_RECORDINGS_PER_BULK_DELETE} recordings at once"
            )

        if not date_from:
            retention_period = self.team.session_recording_retention_period or "90d"
            date_from = f"-{retention_period}"

        query_data = {
            "session_ids": session_recording_ids,
            "date_from": date_from,
            "date_to": None,
            "kind": "RecordingsQuery",
            # Without an explicit limit the query defaults to 50 rows, silently truncating larger batches.
            "limit": len(session_recording_ids),
        }
        query = RecordingsQuery.model_validate(query_data)
        listing_result = session_replay_api.list_recordings(team=self.team, user=None, query=query)
        # The edit check reads each recording's team while the delete acts on the request's, so they must agree.
        if any(recording.team_id != self.team.id for recording in listing_result.recordings):
            raise NotFound("Recording not found")

        subject = request_subject(request)
        editable = authorization.check(
            [
                CheckRequest(
                    resource=Resource(
                        type=ResourceType.SESSION_RECORDING, id=str(recording.id), project_id=recording.team_id
                    ),
                    action=Action.EDIT,
                    subject=subject,
                )
                for recording in listing_result.recordings
            ]
        )
        accessible_recordings = [
            recording for recording, allowed in zip(listing_result.recordings, editable, strict=True) if allowed
        ]

        session_ids = [r.session_id for r in accessible_recordings]
        deleted_by = cast(User, request.user).email
        failed_ids = (
            session_replay_api.delete_recordings(team_id=self.team.id, session_ids=session_ids, deleted_by=deleted_by)
            if session_ids
            else []
        )
        deleted_count = len(session_ids) - len(failed_ids)

        if failed_ids:
            logger.warning(
                "bulk_delete_recording_api_partial_failure",
                team_id=self.team.id,
                failed_session_ids=failed_ids,
                failed_count=len(failed_ids),
            )

        logger.info(
            "bulk_recordings_deleted",
            team_id=self.team.id,
            deleted_count=deleted_count,
            total_requested=len(session_recording_ids),
        )
        report_user_action(
            user=cast(User, request.user),
            event="recordings bulk deleted",
            properties={"deleted_count": deleted_count, "total_requested": len(session_recording_ids)},
            team=self.team,
            request=request,
        )

        if deleted_count > 0:
            log_activity(
                organization_id=cast(User, request.user).current_organization_id,
                team_id=self.team.id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=None,
                scope="Replay",
                activity="bulk_deleted",
                detail=Detail(
                    name=f"{deleted_count} session recordings",
                    changes=None,
                ),
            )

        success = len(failed_ids) == 0
        return Response(
            {
                "success": success,
                "deleted_count": deleted_count,
                "total_requested": len(session_recording_ids),
                "failed_ids": failed_ids,
            }
        )

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=False, url_path="bulk_viewed")
    def bulk_viewed(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Bulk mark recordings as viewed by providing a list of recording IDs."""

        session_recording_ids = request.data.get("session_recording_ids", [])

        if not session_recording_ids or not isinstance(session_recording_ids, list):
            raise exceptions.ValidationError("session_recording_ids must be provided as a non-empty array")

        if len(session_recording_ids) > MAX_RECORDINGS_PER_BULK_ACTION:
            raise exceptions.ValidationError(
                f"Cannot process more than {MAX_RECORDINGS_PER_BULK_ACTION} recordings at once"
            )

        user = cast(User, request.user)

        viewed_count = session_replay_api.mark_recordings_viewed(
            team=self.team, user=user, session_ids=session_recording_ids, bulk_viewed=True
        )

        logger.info(
            "bulk_recordings_viewed",
            team_id=self.team.id,
            user_id=user.id,
            viewed_count=viewed_count,
            total_requested=len(session_recording_ids),
        )

        return Response({"success": True, "viewed_count": viewed_count, "total_requested": len(session_recording_ids)})

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=False, url_path="bulk_not_viewed")
    def bulk_not_viewed(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Bulk mark recordings as not viewed by providing a list of recording IDs."""

        session_recording_ids = request.data.get("session_recording_ids", [])

        if not session_recording_ids or not isinstance(session_recording_ids, list):
            raise exceptions.ValidationError("session_recording_ids must be provided as a non-empty array")

        if len(session_recording_ids) > MAX_RECORDINGS_PER_BULK_ACTION:
            raise exceptions.ValidationError(
                f"Cannot process more than {MAX_RECORDINGS_PER_BULK_ACTION} recordings at once"
            )

        user = cast(User, request.user)

        deleted_count = session_replay_api.unmark_recordings_viewed(
            team=self.team, user=user, session_ids=session_recording_ids
        )

        logger.info(
            "bulk_recordings_not_viewed",
            team_id=self.team.id,
            user_id=user.id,
            not_viewed_count=deleted_count,
            total_requested=len(session_recording_ids),
        )

        return Response(
            {"success": True, "not_viewed_count": deleted_count, "total_requested": len(session_recording_ids)}
        )

    @extend_schema(exclude=True)
    @action(methods=["POST"], detail=False, url_path="batch_check_exists")
    def batch_check_exists(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        """Batch check which session IDs have recordings.

        Returns a dict mapping session_id -> exists (boolean).
        Only positive results (exists=True) are cached.
        Negative results are not cached since recordings may still be ingesting.
        """
        session_ids = request.data.get("session_ids", [])

        if not session_ids or not isinstance(session_ids, list):
            raise exceptions.ValidationError("session_ids must be provided as a non-empty array")

        if len(session_ids) > 100:
            raise exceptions.ValidationError("Cannot check more than 100 session IDs at once")

        if not all(isinstance(sid, str) for sid in session_ids):
            raise exceptions.ValidationError("session_ids must contain only strings")

        results = session_replay_api.batch_session_exists(self.team, session_ids)
        return Response({"results": results})

    @tracer.start_as_current_span("replay_snapshots_api")
    @extend_schema(exclude=True)
    @action(
        methods=["GET"],
        detail=True,
        renderer_classes=[SurrogatePairSafeJSONRenderer],
    )
    def snapshots(self, request: request.Request, **kwargs: Any) -> HttpResponse:
        """
        Clients need to call this API twice.
        First without a source parameter to get a list of sources supported by the given session.
        And then once for each source in the returned list to get the actual snapshots.
        """

        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)
        timer = ServerTimingsGathered()

        with timer("get_recording"):
            recording: Recording = self.get_object()

        trace.get_current_span().set_attribute("team_id", self.team_id)
        trace.get_current_span().set_attribute("session_id", str(recording.session_id))

        auth_type = rate_limits.request_auth_type(request)
        is_personal_api_key = auth_type == "personal_api_key"
        serializer = SessionRecordingSnapshotsRequestSerializer(
            data=request.GET.dict(),
            context={
                "max_blob_keys": _max_snapshot_blob_keys(request),
                "if_none_match": request.headers.get("If-None-Match"),
            },
        )
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        source = validated_data.get("source")
        source_log_label = source or "listing"

        decompress: bool = validated_data.get("decompress", True)

        if not session_replay_api.recording_exists(team=self.team, session_id=recording.session_id):
            raise exceptions.NotFound("Recording not found")

        SNAPSHOT_SOURCE_REQUESTED.labels(
            source=source_log_label, is_personal_api_key=str(is_personal_api_key).lower(), auth_type=auth_type
        ).inc()

        if is_personal_api_key:
            personal_api_authenticator = cast(PersonalAPIKeyAuthentication, request.successful_authenticator)
            used_key = personal_api_authenticator.personal_api_key
            SNAPSHOTS_BY_PERSONAL_API_KEY_COUNTER.labels(key_label=used_key.label, source=source_log_label).inc()
            # we want to track personal api key usage of this endpoint
            # with better visibility than just the token in a counter
            posthoganalytics.capture(
                distinct_id=self._distinct_id_from_request(request),
                event="snapshots_api_called_with_personal_api_key",
                properties={
                    "key_label": used_key.label,
                    "key_scopes": used_key.scopes,
                    "key_scoped_teams": used_key.scoped_teams,
                    "session_requested": recording.session_id,
                    "recording_start_time": recording.start_time,
                    "source": source_log_label,
                },
            )

        try:
            response: Response | HttpResponse
            if source == "blob_v2" and "min_blob_key" in validated_data:
                # The tier limits cover only personal API keys, so cap browser sessions and OAuth agents here. Exports and
                # ID-JAG tokens also resolve to a real user, but they must not share that user's quota.
                if isinstance(request.successful_authenticator, SessionAuthentication | OAuthAccessTokenAuthentication):
                    for throttle in (
                        rate_limits.SnapshotsUserBurstRateThrottle(),
                        rate_limits.SnapshotsUserSustainedRateThrottle(),
                    ):
                        if not throttle.allow_request(request, self):
                            raise Throttled(wait=throttle.wait())
                response = self._stream_blob_v2_to_client(
                    recording,
                    timer,
                    min_blob_key=validated_data["min_blob_key"],
                    max_blob_key=validated_data["max_blob_key"],
                    decompress=decompress,
                )
            else:
                response = self._gather_session_recording_sources(recording, timer, auth_type=auth_type)

            response.headers["Server-Timing"] = timer.to_header_string()
            return response
        except (NotFound, Throttled):
            raise
        except RecordingDeletedError as e:
            logger.info(
                "recording_permanently_deleted",
                session_id=str(recording.session_id),
                team_id=self.team.id,
                deleted_at=e.deleted_at,
                deleted_by=e.deleted_by,
            )
            return Response(
                {
                    "error": "recording_deleted",
                    "message": "This recording has been permanently deleted",
                    "deleted_at": e.deleted_at,
                    "deleted_by": e.deleted_by,
                },
                status=status.HTTP_410_GONE,
            )
        except Exception as e:
            posthoganalytics.capture_exception(
                e,
                distinct_id=self._distinct_id_from_request(request),
                properties={
                    "location": "session_recording_api.snapshots",
                    "session_id": str(recording.session_id) if recording else None,
                    "$exception_fingerprint": f"session_recording_api.snapshots.{e.__class__.__name__}",
                },
            )
            is_ch_error = isinstance(e, ClickHouseAtCapacity)

            message = (
                "ClickHouse over capacity. Please retry"
                if is_ch_error
                else "An unexpected error has occurred. Please try again later."
            )

            response_status = (
                status.HTTP_503_SERVICE_UNAVAILABLE if is_ch_error else status.HTTP_500_INTERNAL_SERVER_ERROR
            )

            response = Response({"error": message}, status=response_status)
            if isinstance(e, ClickHouseAtCapacity):
                response["Retry-After"] = str(e.wait)
            return response

    def _maybe_report_recording_list_filters_changed(self, request: request.Request, team: Team):
        """
        If the applied filters were modified by the user, capture only the partial filters
        applied (not the full filters object, since that's harder to search through in event props).
        Take each key from the filter and change it to `partial_filter_chosen_{key}`
        """
        user_modified_filters = request.GET.get("user_modified_filters")
        if user_modified_filters:
            user_modified_filters_obj = json.loads(user_modified_filters)
            partial_filters = {
                f"partial_filter_chosen_{key}": value for key, value in user_modified_filters_obj.items()
            }
            current_url = request.headers.get("Referer")
            session_id = request.headers.get("X-POSTHOG-SESSION-ID")

            report_user_action(
                user=cast(User, request.user),
                event="recording list filters changed",
                properties=partial_filters,
                team=team,
                request=request,
            )

            ProductIntent.register(
                team=team,
                product_type=ProductKey.SESSION_REPLAY,
                context=ProductIntentContext.SESSION_REPLAY_SET_FILTERS,
                user=cast(User, request.user),
                metadata={"$current_url": current_url, "$session_id": session_id, **partial_filters},
            )

    @retry(
        retry=retry_if_exception_type(ClickHouseAtCapacity),
        # if retrying doesn't work, raise the actual error, not a retry error
        reraise=True,
        # try again after 0.2 seconds
        # and then exponentially waits up to a max of 3 seconds between requests
        wait=wait_random_exponential(multiplier=0.2, max=3),
        # make a maximum of 6 attempts before stopping
        stop=stop_after_attempt(6),
    )
    def _gather_session_recording_sources(
        self,
        recording: Recording,
        timer: ServerTimingsGathered,
        auth_type: str = "unknown",
    ) -> Response:
        sources: list[dict] = []

        with OTEL_PLAYBACK.timed_histogram_twin(GATHER_RECORDING_SOURCES_HISTOGRAM, {"blob_version": "v2"}):
            with timer("list_blocks__gather_session_recording_sources"):
                # Uncached, so a recording deleted a moment ago fails here before the player asks for any block.
                blocks = session_replay_api.list_recording_blocks_uncached(
                    team_id=self.team_id, session_id=recording.session_id
                )

            # Only encrypted recordings get refs, so a recording from before encryption has no urls.
            access = (
                _replay_blocks_access_for_player(self.request, self.team_id, str(recording.session_id))
                if any(block.ref for block in blocks)
                else None
            )

            for i, block in enumerate(blocks):
                source = {
                    "source": "blob_v2",
                    "start_timestamp": block.start_timestamp,
                    "end_timestamp": block.end_timestamp,
                    "blob_key": str(i),
                }
                if access and block.ref:
                    # Relative, so the URL never takes its host from the request and the player keeps it same-origin.
                    source["url"] = access.path_prefix + block.ref
                sources.append(source)

            with timer("serialize_data__gather_session_recording_sources"):
                serializer = SessionRecordingSourcesSerializer(
                    {
                        "sources": sorted(sources, key=lambda x: x.get("start_timestamp", -1)),
                        "replay_proxy_token": _replay_proxy_token_for_player(self.request, self.team_id),
                        "block_token": access.token.token if access else None,
                        "block_token_expires_at": access.token.expires_at if access else None,
                    }
                )

            return Response(serializer.data)

    @staticmethod
    def _distinct_id_from_request(request):
        try:
            if isinstance(request.user, User):
                return str(request.user.distinct_id)
            elif isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication):
                return cast(
                    PersonalAPIKeyAuthentication, request.successful_authenticator
                ).personal_api_key.user.distinct_id
            elif isinstance(request.user, AnonymousUser):
                return "shared" if request.GET.get("sharing_access_token", None) else "anonymous"
            else:
                return "anonymous"
        except:
            return "unknown"

    async def _fetch_and_validate_blocks(
        self,
        recording: Recording,
        timer: ServerTimingsGathered,
        min_blob_key: int,
        max_blob_key: int,
    ) -> builtins.list[RecordingBlock]:
        with (
            timer("list_blocks__stream_blob_v2_to_client"),
            tracer.start_as_current_span("list_blocks__stream_blob_v2_to_client"),
        ):
            blocks = await session_replay_api.list_recording_blocks(self.team_id, recording.session_id)
            if not blocks:
                raise exceptions.NotFound("Session recording not found")

        if max_blob_key >= len(blocks):
            raise exceptions.NotFound("Block index out of range")

        return blocks

    async def _fetch_blocks(
        self,
        blocks: builtins.list[RecordingBlock],
        min_blob_key: int,
        max_blob_key: int,
        recording: Recording,
        timer: ServerTimingsGathered,
        decompress: bool,
    ) -> builtins.list[bytes]:
        compress_label = "decompressed" if decompress else "compressed"
        span_name = f"fetch_{compress_label}_blocks"

        with OTEL_PLAYBACK.timed_histogram_twin(FETCH_BLOCKS_HISTOGRAM, {"decompress": str(decompress)}):
            with timer(span_name), tracer.start_as_current_span(span_name):
                try:
                    return await session_replay_api.fetch_recording_blocks(
                        team_id=self.team.id,
                        session_id=recording.session_id,
                        blocks=blocks,
                        min_blob_key=min_blob_key,
                        max_blob_key=max_blob_key,
                        decompress=decompress,
                    )
                except RecordingBlockFetchError:
                    raise exceptions.APIException("Failed to load recording block")

    @tracer.start_as_current_span("_stream_blob_v2_to_client")
    def _stream_blob_v2_to_client(
        self,
        recording: Recording,
        timer: ServerTimingsGathered,
        min_blob_key: int,
        max_blob_key: int,
        decompress: bool = True,
    ) -> HttpResponse:
        async def _run() -> HttpResponse:
            with OTEL_PLAYBACK.timed_histogram_twin(
                STREAM_RESPONSE_TO_CLIENT_HISTOGRAM, {"blob_version": "v2", "decompress": str(decompress)}
            ):
                blocks = await self._fetch_and_validate_blocks(recording, timer, min_blob_key, max_blob_key)

                blocks_data = await self._fetch_blocks(
                    blocks, min_blob_key, max_blob_key, recording, timer, decompress=decompress
                )

                if decompress:
                    response = HttpResponse(
                        content=b"".join(blocks_data).rstrip(b"\n"),
                        content_type="application/jsonl",
                    )
                else:
                    response = HttpResponse(
                        content=_length_prefix_blocks(blocks_data),
                        content_type="application/octet-stream",
                    )

                response["Cache-Control"] = "max-age=3600"
                response["Content-Disposition"] = "inline"
                return response

        return asyncio.run(_run())

    @extend_schema(
        exclude=True,
        description="Generate regex patterns using AI. This is in development and likely to change, you should not depend on this API.",
    )
    @action(methods=["POST"], detail=False, url_path="ai/regex")
    def ai_regex(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if not request.user.is_authenticated:
            raise exceptions.NotAuthenticated()

        if "regex" not in request.data:
            raise exceptions.ValidationError("Missing required field: regex")

        try:
            response_data = session_replay_api.suggest_regex(
                team_id=self.team.id,
                distinct_id=self._distinct_id_from_request(request),
                description=request.data["regex"],
            )
        except RegexSuggestionError as e:
            raise exceptions.ValidationError(str(e))

        return Response(response_data)
