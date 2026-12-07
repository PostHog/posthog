"""Lists recordings for a RecordingsQuery: ClickHouse rows overlaid with Postgres rows, viewers and persons."""

from __future__ import annotations

from django.db.models import Q

import posthoganalytics
from opentelemetry import trace
from pydantic import ValidationError
from rest_framework import exceptions

from posthog.schema import HideViewedRecordings, PropertyOperator, QueryTiming, RecordingPropertyFilter, RecordingsQuery

from posthog.api.utils import ServerTimingsGathered
from posthog.dataclasses import frozen
from posthog.models import Team, User
from posthog.models.comment import Comment
from posthog.models.person.util import get_persons_mapped_by_distinct_id
from posthog.personhog_client.caller_tag import personhog_caller_tag

from products.session_replay.backend.facade.contracts import RecordingsPage
from products.session_replay.backend.logic.recording_contracts import recording_from_model
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_event import SessionRecordingViewed
from products.session_replay.backend.queries.combine_session_ids_for_filtering import combine_session_id_filters
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery

tracer = trace.get_tracer(__name__)


def get_session_ids_from_comment_search(team: Team, comment_filter: RecordingPropertyFilter | None) -> list[str] | None:
    """
    Search for comments containing the given text and return the session IDs they're associated with.
    an empty list means "no session can possibly match"
    whereas None means "comment text does not restrict this search"
    """
    if not comment_filter:
        return None

    base_query = Comment.objects.filter(team=team, scope="Replay").exclude(deleted=True)

    operator = comment_filter.operator
    value = comment_filter.value

    if operator == PropertyOperator.IS_SET:
        # some replay comments keep their text only in rich_content
        has_text = Q(content__isnull=False) & ~Q(content="")
        base_query = base_query.filter(has_text | Q(rich_content__isnull=False))
    elif operator == PropertyOperator.EXACT:
        # do the check here to help mypy
        if value is None or value == "":
            return None

        # the exact matching query accepts an array of values
        for v in value if isinstance(value, list) else [value]:
            base_query = base_query.filter(content=v)
    elif operator == PropertyOperator.ICONTAINS:
        # do the check here to help mypy
        if value is None or value == "":
            return None

        base_query = base_query.filter(content__icontains=value)
    else:
        raise ValidationError("Unsupported operator for comment search: " + str(operator))

    return list(base_query.values_list("item_id", flat=True).distinct())


def commented_session_ids(team: Team, query: RecordingsQuery) -> list[str] | None:
    """The query's session ids narrowed to sessions with a comment matching its comment filter."""
    return combine_session_id_filters(get_session_ids_from_comment_search(team, query.comment_text), query.session_ids)


@frozen
class RecordingsListingResult:
    recordings: list[SessionRecording]
    more_recordings_available: bool
    timings_header: str
    next_cursor: str | None


@tracer.start_as_current_span("load_recording_if_matches_filters")
def _load_recording_if_matches_filters(
    session_id: str,
    query: RecordingsQuery,
    team: Team,
    user: User | None,
    allow_event_property_expansion: bool,
) -> SessionRecording | None:
    """
    Check if a specific recording matches the current filters (ignoring pagination).
    Returns the recording if it matches, None otherwise.
    """
    # An explicit id set is itself a filter: callers that pass session_ids (pinned recordings,
    # comment search, the experiment recordings tab's session buckets) are asking for that set
    # and nothing else, so an id outside it does not match however well it fits the rest.
    if query.session_ids is not None and session_id not in query.session_ids:
        return None

    prepend_check_query = query.model_copy(
        update={
            "session_ids": [session_id],
            "session_recording_id": None,
            "limit": 1,
            "offset": 0,
            "after": None,
        }
    )
    ch_query_result = SessionRecordingListFromQuery(
        query=prepend_check_query,
        team=team,
        user=user,
        hogql_query_modifiers=None,
        allow_event_property_expansion=allow_event_property_expansion,
    ).run()

    if not ch_query_result.results:
        return None

    prepend_recordings = SessionRecording.get_or_build_from_clickhouse(team, ch_query_result.results)
    if prepend_recordings:
        return prepend_recordings[0]

    return None


def _load_selected_recording_ignoring_filters(session_id: str, team: Team) -> SessionRecording | None:
    """
    Load a recording directly by session id, ignoring listing filters.

    Used when a recording explicitly requested via session_recording_id (e.g. a shared link)
    doesn't match the current filters: we still want the link to open it, flagged with
    matches_filters=False so the UI can explain why it's shown.
    """
    recording = SessionRecording.get_or_build(session_id=session_id, team=team)
    if recording.deleted:
        return None
    if not recording.load_metadata():
        return None
    recording.matches_filters = False
    return recording


# TODO i guess this becomes the query runner for our _internal_ use of RecordingsQuery
def list_recordings_from_query(
    query: RecordingsQuery,
    user: User | None,
    team: Team,
    allow_event_property_expansion: bool = False,
    bypass_date_window_for_session_ids: bool = False,
    allow_combined_event_filters: bool = False,
) -> RecordingsListingResult:
    """
    Loads the listing from ClickHouse, then overlays any Postgres row (pins, shares) onto each result.

    In the context of an API call we'll always have user, but from Celery we might be processing arbitrary filters for a team and there won't be a user
    """
    all_session_ids = query.session_ids
    session_recording_id_to_prepend = query.session_recording_id

    recordings: list[SessionRecording] = []
    more_recordings_available = False
    hogql_timings: list[QueryTiming] | None = None
    next_cursor: str | None = None

    timer = ServerTimingsGathered()

    # An explicitly requested recording gets the same treatment whatever else the query asks for.
    # Folding it into session_ids instead would skip the match check, so it is never flagged.
    if session_recording_id_to_prepend:
        with timer("load_prepend_recording"):
            prepend_recording = _load_recording_if_matches_filters(
                session_recording_id_to_prepend,
                query,
                team,
                user,
                allow_event_property_expansion,
            )
            if prepend_recording is None:
                # The recording was explicitly requested (e.g. a shared link) but doesn't match
                # the current filters - include it anyway so the link still opens it
                prepend_recording = _load_selected_recording_ignoring_filters(session_recording_id_to_prepend, team)
            if prepend_recording:
                recordings.append(prepend_recording)

    with (
        timer("load_recordings_from_hogql"),
        posthoganalytics.new_context(),
        tracer.start_as_current_span("load_recordings_from_hogql"),
    ):
        # Create a copy of the query without session_recording_id for the main query
        # We've already handled session_recording_id separately above
        query_for_list = query.model_copy(update={"session_recording_id": None})

        # Resolve the "hide viewed recordings" filter into a server-side exclusion set, so pagination
        # and the cursor operate on the filtered set. Skip when explicit session_ids are requested
        # (pinned recordings, comment search) since those are intentional and shouldn't be hidden.
        session_ids_to_exclude: list[str] = []
        if query_for_list.session_ids is None:
            with timer("load_viewed_recordings_to_exclude"):
                session_ids_to_exclude = _viewed_session_ids_to_exclude(
                    query_for_list.hide_viewed_recordings, user, team
                )

        query_result = SessionRecordingListFromQuery(
            query=query_for_list,
            team=team,
            user=user,
            hogql_query_modifiers=None,
            allow_event_property_expansion=allow_event_property_expansion,
            session_ids_to_exclude=session_ids_to_exclude,
            bypass_date_window_for_session_ids=bypass_date_window_for_session_ids,
            allow_combined_event_filters=allow_combined_event_filters,
        ).run()
        ch_session_recordings = query_result.results

        more_recordings_available = query_result.has_more_recording
        hogql_timings = query_result.timings
        next_cursor = query_result.next_cursor

    with timer("build_recordings"), tracer.start_as_current_span("build_recordings"):
        recordings_from_clickhouse = SessionRecording.get_or_build_from_clickhouse(team, ch_session_recordings)
        recordings = recordings + recordings_from_clickhouse

    # If we have specified session_ids we need to sort them by the order they were specified. This sits
    # outside the ClickHouse branch because a request whose ids are all already persisted skips that
    # branch entirely, and it needs the caller's ordering just the same. An explicitly requested
    # recording outside the set sorts first, which is where prepending already put it.
    if all_session_ids:
        ordering = {session_id: index for index, session_id in enumerate(all_session_ids)}
        recordings = sorted(recordings, key=lambda x: ordering.get(x.session_id, -1))

    # Deduplicate recordings by session_id (if session_recording_id was fetched separately and also in results)
    if session_recording_id_to_prepend:
        seen_ids: set[str] = set()
        deduped_recordings = []
        for rec in recordings:
            if rec.session_id not in seen_ids:
                seen_ids.add(rec.session_id)
                deduped_recordings.append(rec)
        recordings = deduped_recordings

    if user and not user.is_authenticated:  # for mypy
        raise exceptions.NotAuthenticated()

    recording_ids_in_list: list[str] = [str(r.session_id) for r in recordings]
    # Update the viewed status for all loaded recordings
    with timer("load_viewed_recordings"), tracer.start_as_current_span("load_viewed_recordings"):
        viewed_session_recordings = current_user_viewed(recording_ids_in_list, user, team)

    with timer("load_other_viewers_by_recording"), tracer.start_as_current_span("load_other_viewers_by_recording"):
        other_viewers = other_users_viewed(recording_ids_in_list, user, team)

    with timer("load_persons"), tracer.start_as_current_span("load_persons"):
        distinct_ids = sorted([x.distinct_id for x in recordings if x.distinct_id])
        with personhog_caller_tag("replay/recordings-persons"):
            distinct_id_to_person = get_persons_mapped_by_distinct_id(team.pk, distinct_ids)

    with timer("process_persons"), tracer.start_as_current_span("process_persons"):
        for recording in recordings:
            recording.viewed = recording.session_id in viewed_session_recordings
            recording.viewers = other_viewers.get(recording.session_id, [])
            matched_person = distinct_id_to_person.get(recording.distinct_id) if recording.distinct_id else None
            if matched_person:
                recording.person = matched_person

    return RecordingsListingResult(
        recordings=recordings,
        more_recordings_available=more_recordings_available,
        timings_header=timer.to_header_string(hogql_timings),
        next_cursor=next_cursor,
    )


def other_users_viewed(recording_ids_in_list: list[str], user: User | None, team: Team) -> dict[str, list[str]]:
    if not user:
        return {}

    # we're looping in python
    # but since we limit the number of session recordings in the results set
    # it shouldn't be too bad
    other_viewers: dict[str, list[str]] = {str(x): [] for x in recording_ids_in_list}
    queryset = (
        SessionRecordingViewed.objects.filter(team=team, session_id__in=recording_ids_in_list)
        .exclude(user=user)
        .values_list("session_id", "user__email")
    )
    for session_id, user_email in queryset:
        other_viewers[session_id].append(str(user_email))

    return other_viewers


def current_user_viewed(recording_ids_in_list: list[str], user: User | None, team: Team) -> set[str]:
    if not user:
        return set()

    viewed_session_recordings = set(
        SessionRecordingViewed.objects.filter(team=team, user=user)
        .filter(session_id__in=recording_ids_in_list)
        .values_list("session_id", flat=True)
    )
    return viewed_session_recordings


# The exclusion list is inlined into the ClickHouse query, so an unbounded set (e.g. a large team in
# 'any-user' mode) could exceed max_query_size and make the query fail or run slowly. Cap it; the
# client-side filter still hides any viewed recordings beyond the cap.
MAX_VIEWED_SESSION_IDS_TO_EXCLUDE = 10_000


def _viewed_session_ids_to_exclude(
    hide_viewed_recordings: HideViewedRecordings | None, user: User | None, team: Team
) -> list[str]:
    """
    Resolve the "hide viewed recordings" filter into the set of session_ids to exclude server-side,
    so pagination and the result cursor operate on the already-filtered set.

    - 'current-user': recordings this user has viewed (empty when there is no user, e.g. Celery callers)
    - 'any-user': recordings any team member has viewed

    Not bounded by date: SessionRecordingViewed only stores the view time (created_at), which does not
    correspond to the recording's start_time, so a date bound would exclude/include the wrong rows.
    Bounded by count: see MAX_VIEWED_SESSION_IDS_TO_EXCLUDE. Ordered by session_id so the truncation
    is deterministic across paginated requests rather than returning an arbitrary slice each time.
    """
    queryset = SessionRecordingViewed.objects.filter(team=team)
    if hide_viewed_recordings == HideViewedRecordings.CURRENT_USER:
        if not user:
            return []
        queryset = queryset.filter(user=user)
    elif hide_viewed_recordings != HideViewedRecordings.ANY_USER:
        return []

    return list(
        queryset.values_list("session_id", flat=True)
        .distinct()
        .order_by("session_id")[:MAX_VIEWED_SESSION_IDS_TO_EXCLUDE]
    )


def list_recordings(
    query: RecordingsQuery,
    user: User | None,
    team: Team,
    allow_event_property_expansion: bool = False,
    bypass_date_window_for_session_ids: bool = False,
    allow_combined_event_filters: bool = False,
) -> RecordingsPage:
    result = list_recordings_from_query(
        query=query,
        user=user,
        team=team,
        allow_event_property_expansion=allow_event_property_expansion,
        bypass_date_window_for_session_ids=bypass_date_window_for_session_ids,
        allow_combined_event_filters=allow_combined_event_filters,
    )
    return RecordingsPage(
        recordings=[recording_from_model(recording) for recording in result.recordings],
        has_next=result.more_recordings_available,
        next_cursor=result.next_cursor,
        timings_header=result.timings_header,
    )
