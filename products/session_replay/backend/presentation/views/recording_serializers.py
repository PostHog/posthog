"""Serializers for the recordings API, which render Recording contracts from the facade."""

from __future__ import annotations

from functools import cached_property
from typing import Any, cast

from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers
from rest_framework.response import Response

from posthog.schema import RecordingsQuery

from posthog.api.person import MinimalPersonSerializer
from posthog.models import Team, User
from posthog.models.person.missing_person import MissingPerson
from posthog.models.person.person import Person

from products.session_replay.backend.facade import api as session_replay_api
from products.session_replay.backend.facade.contracts import (
    MAX_CONSOLE_LOGS_PAGE_SIZE,
    MAX_CONSOLE_MESSAGE_LENGTH,
    ConsoleLogLevel,
    Recording,
    RecordingPerson,
    RecordingsPage,
)
from products.session_replay.backend.presentation.views.external_references import (
    SessionRecordingExternalReferenceSerializer,
)

# Matches recording-api's MAX_DELETE_SESSION_IDS — one downstream call per delete batch.
MAX_RECORDINGS_PER_BULK_DELETE = 100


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


_JSON_PARAM = " Send it JSON-encoded."


class SessionRecordingListParamsSerializer(serializers.Serializer):
    """The `RecordingsQuery` fields the list endpoint reads from the query string."""

    date_from = serializers.CharField(
        required=False,
        help_text="Only recordings that started at or after this time: an ISO 8601 timestamp or a relative offset "
        "like '-7d'. Defaults to '-3d'.",
    )
    date_to = serializers.CharField(
        required=False,
        help_text="Only recordings that started at or before this time: an ISO 8601 timestamp or a relative offset.",
    )
    filter_test_accounts = serializers.BooleanField(
        required=False, help_text="Leave out recordings from the project's internal and test users."
    )
    person_uuid = serializers.CharField(required=False, help_text="Only recordings of this person.")
    session_ids = serializers.CharField(
        required=False, help_text="Only these session IDs, as a list of strings." + _JSON_PARAM
    )
    properties = serializers.CharField(
        required=False,
        help_text="Property filters the recordings must match, as a list of property filter objects." + _JSON_PARAM,
    )
    events = serializers.CharField(
        required=False, help_text="Event filters, as a list of event filter objects." + _JSON_PARAM
    )
    actions = serializers.CharField(
        required=False, help_text="Action filters, as a list of action filter objects." + _JSON_PARAM
    )
    console_log_filters = serializers.CharField(
        required=False, help_text="Console log filters, as a list of log entry property filters." + _JSON_PARAM
    )
    operand = serializers.CharField(required=False, help_text="How the filters combine: 'AND' (default) or 'OR'.")
    order = serializers.CharField(
        required=False,
        help_text="Field to sort by, such as 'start_time' (default), 'duration', 'active_seconds' or "
        "'console_error_count'.",
    )
    order_direction = serializers.CharField(required=False, help_text="'DESC' (default) or 'ASC'.")


class SessionRecordingSharedSerializer(serializers.Serializer):
    id = serializers.CharField(source="session_id", read_only=True)
    recording_duration = serializers.IntegerField(source="duration", read_only=True)
    start_time = serializers.DateTimeField(read_only=True, allow_null=True)
    end_time = serializers.DateTimeField(read_only=True, allow_null=True)


class SessionRecordingUpdateSerializer(serializers.Serializer):
    viewed = serializers.BooleanField(required=False)
    analyzed = serializers.BooleanField(required=False)
    player_metadata = serializers.JSONField(required=False)

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        if not data.get("viewed") and not data.get("analyzed"):
            raise serializers.ValidationError("At least one of 'viewed' or 'analyzed' must be provided.")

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


def list_recordings_data(listing_result: RecordingsPage, context: dict[str, Any]) -> dict[str, Any]:
    session_recording_serializer = SessionRecordingSerializer(listing_result.recordings, context=context, many=True)
    data: dict[str, Any] = {
        "results": session_recording_serializer.data,
        "has_next": listing_result.has_next,
        "version": 4,
    }
    if listing_result.next_cursor is not None:
        data["next_cursor"] = listing_result.next_cursor
    return data


def list_recordings_response(listing_result: RecordingsPage, context: dict[str, Any]) -> Response:
    response = Response(list_recordings_data(listing_result, context))
    response.headers["Server-Timing"] = listing_result.timings_header
    return response


class _SessionRecordingListViewShim:
    """Minimal view shim so SessionRecordingSerializer skips list-view N+1 loads."""

    action = "list"


def session_recording_list_serializer_context(team: Team) -> dict[str, Any]:
    return {"view": _SessionRecordingListViewShim(), "get_team": lambda: team}


def run_recordings_list_query(query: RecordingsQuery, *, user: User | None, team: Team) -> dict[str, Any]:
    """Fetch and serialize recordings the same way as SessionRecordingViewSet.list."""
    listing_result = session_replay_api.list_recordings(team=team, user=user, query=query)
    return list_recordings_data(listing_result, context=session_recording_list_serializer_context(team))
