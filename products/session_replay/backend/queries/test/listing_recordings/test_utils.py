import datetime

from posthog.test.base import _create_event

from posthog.schema import RecordingsQuery

from posthog.models import Element, Team, User

from products.session_replay.backend.facade.contracts import SessionRecordingQueryResult
from products.session_replay.backend.logic.recordings_query_params import query_as_params_to_dict
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery


def create_event(
    distinct_id: str,
    timestamp: datetime.datetime,
    team: Team,
    event_name: str = "$pageview",
    properties: dict | None = None,
    elements: list[Element] | None = None,
) -> str:
    if properties is None:
        properties = {"$os": "Windows 95", "$current_url": "aloha.com/2"}
    return _create_event(
        team=team,
        event=event_name,
        timestamp=timestamp,
        distinct_id=distinct_id,
        properties=properties,
        elements=elements,
    )


def filter_recordings_by(
    team: Team,
    recordings_filter: dict | None = None,
    allow_event_property_expansion: bool = False,
    user: User | None = None,
    allow_combined_event_filters: bool = False,
) -> SessionRecordingQueryResult:
    the_query = RecordingsQuery.model_validate(query_as_params_to_dict(recordings_filter or {}))
    session_recording_list_instance = SessionRecordingListFromQuery(
        query=the_query,
        team=team,
        hogql_query_modifiers=None,
        allow_event_property_expansion=allow_event_property_expansion,
        user=user,
        allow_combined_event_filters=allow_combined_event_filters,
    )
    return session_recording_list_instance.run()


def assert_query_matches_session_ids(
    team: Team,
    query: dict | None,
    expected: list[str],
    sort_results_when_asserting: bool = True,
    allow_event_property_expansion: bool = False,
    user: User | None = None,
) -> None:
    result = filter_recordings_by(
        team=team, recordings_filter=query, allow_event_property_expansion=allow_event_property_expansion, user=user
    )
    session_recordings = result.results
    more_recordings_available = result.has_more_recording

    # in some tests we care about the order of results e.g. when testing sorting
    # generally we want to sort results since the order is not guaranteed
    # e.g. we're using UUIDs for the IDs
    if sort_results_when_asserting:
        assert sorted([sr["session_id"] for sr in session_recordings]) == sorted(expected)
    else:
        assert [sr["session_id"] for sr in session_recordings] == expected

    assert more_recordings_available is False
