"""Finds the events in one recording that match a recordings query, for the player's event highlights."""

import structlog
from clickhouse_driver.errors import ServerException
from rest_framework import exceptions

from posthog.schema import MatchedRecordingEvent, RecordingsQuery

from posthog.errors import CH_TRANSIENT_ERRORS, CHQueryErrorQueryWasCancelled
from posthog.exceptions import ClickHouseAtCapacity
from posthog.models import Team

from products.session_replay.backend.facade.contracts import MatchedEvents, MatchingEventsQueryRejectedError
from products.session_replay.backend.logic.recordings_query_params import recordings_query_has_event_filters
from products.session_replay.backend.queries.sub_queries.events_subquery import ReplayFiltersEventsSubQuery

logger = structlog.get_logger(__name__)

# The matching events query only reads, so a retry is safe even when ClickHouse stopped it part way.
_MATCHING_EVENTS_RETRYABLE_ERRORS = (*CH_TRANSIENT_ERRORS, CHQueryErrorQueryWasCancelled)
# ABORTED has no dedicated error class. A node that shuts down mid-query raises it.
_CLICKHOUSE_ABORTED_ERROR_CODE = 236


def _is_retryable_matching_events_error(error: Exception) -> bool:
    if isinstance(error, _MATCHING_EVENTS_RETRYABLE_ERRORS):
        return True
    return isinstance(error, ServerException) and error.code == _CLICKHOUSE_ABORTED_ERROR_CODE


def matching_events(team: Team, query: RecordingsQuery) -> MatchedEvents:
    """Raises MatchingEventsQueryRejectedError for a query that names no single session or holds no event
    filter, and ClickHouseAtCapacity for a ClickHouse error the client can retry."""
    if not query.session_ids or len(query.session_ids) != 1:
        raise MatchingEventsQueryRejectedError("Must specify exactly one session_id")
    if not recordings_query_has_event_filters(query):
        raise MatchingEventsQueryRejectedError(
            "Must specify at least one event or action filter, or event properties filter"
        )
    try:
        query_result = ReplayFiltersEventsSubQuery(query=query, team=team).get_event_ids_for_session()
    except Exception as e:
        # A transient error that already carries a status (capacity 503, cluster memory 513) keeps it.
        if isinstance(e, exceptions.APIException) or not _is_retryable_matching_events_error(e):
            raise
        logger.warning("matching_events_clickhouse_retryable_error", error_type=type(e).__name__)
        raise ClickHouseAtCapacity() from e

    return MatchedEvents(
        events=[MatchedRecordingEvent(uuid=str(row[0]), timestamp=row[1].isoformat()) for row in query_result.results],
        timings=query_result.timings,
    )
