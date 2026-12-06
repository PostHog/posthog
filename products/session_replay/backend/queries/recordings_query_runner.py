from functools import cached_property
from typing import TYPE_CHECKING, Any

from posthog.schema import (
    CachedRecordingsQueryResponse,
    DashboardFilter,
    RecordingsQuery,
    RecordingsQueryResponse,
    SessionRecordingType,
    SnapshotSource,
)

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.models.person.util import get_persons_mapped_by_distinct_id
from posthog.personhog_client.caller_tag import personhog_caller_tag
from posthog.taxonomy.property_access import restricted_property_names
from posthog.types import AnyPropertyFilter

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.event_definitions.backend.models import PropertyDefinition
from products.session_replay.backend.logic import recordings
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery

if TYPE_CHECKING:
    from posthog.models.user import User

# The newest pinned recordings of a collection a list reads, which keeps the ClickHouse IN clause small.
MAX_COLLECTION_SESSION_IDS = 1000


class RecordingsQueryRunner(AnalyticsQueryRunner[RecordingsQueryResponse]):
    query: RecordingsQuery
    cached_response: CachedRecordingsQueryResponse

    def validate_query_runner_access(self, user: "User") -> bool:
        # The generic query endpoint serves cached responses without rebuilding the query, so
        # checks made while building it never run on a cache hit; this hook is what keeps a denied
        # viewer from reading a cached list. The list names people and pages, so it needs the same
        # replay access as the recordings list and the v1 replay widget.
        UserAccessControl(user=user, team=self.team).assert_access_level_for_resource("session_recording", "viewer")
        if self.query.experiment_exposure is None:
            return True
        # Deferred: the experiments facade package imports posthog.api on init, which circles
        # back into this module's imports through the replay-deletion temporal activities.
        from products.experiments.backend.facade.replay import validate_experiment_exposure_access  # noqa: PLC0415

        return validate_experiment_exposure_access(self.team, user, self.query.experiment_exposure.experiment_id)

    @cached_property
    def _scoped(self) -> tuple[RecordingsQuery, list[AnyPropertyFilter]]:
        """The query the scope resolves to, and the property filters that must match on top of it."""
        scope = self.query.scope
        if scope is None:
            return self.query, []
        query = self.query
        required: list[AnyPropertyFilter] = []
        if scope.saved_filter:
            saved = recordings.saved_filter_recordings_query(self.team, scope.saved_filter, self.user)
            if saved is None:
                # A saved filter the user can't view, or that is gone, matches nothing rather than every recording.
                return query.model_copy(update={"session_ids": []}), []
            # The saved filter supplies the criteria and its own date range, as in v1; this query keeps its order,
            # limit and the like.
            own = {
                field: getattr(query, field)
                for field in query.model_fields_set
                - {"kind", "scope", "properties", "response", "date_from", "date_to"}
                if getattr(query, field) is not None
            }
            query = saved.model_copy(update=own)
            # Kept out of the saved list so they narrow it even when it matches any of its filters.
            required = list(self.query.properties or [])
        if scope.collection:
            session_ids = recordings.collection_session_ids(
                self.team, scope.collection, self.user, limit=MAX_COLLECTION_SESSION_IDS
            )
            query = query.model_copy(update={"session_ids": session_ids or []})
        return query, required

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()
        if self.query.scope is not None:
            # The scope resolves per user and changes when the playlist does, and a cache hit never rebuilds the
            # query, so what it resolved to is part of the key.
            query, required = self._scoped
            payload["resolved_scope"] = query.model_dump(mode="json", exclude_none=True)
            payload["required_properties"] = [prop.model_dump(mode="json", exclude_none=True) for prop in required]
        if self._email_restricted:
            payload["email_restricted"] = True
        return payload

    @cached_property
    def _email_restricted(self) -> bool:
        return "email" in restricted_property_names(self.team, self.user, PropertyDefinition.Type.PERSON)

    def _listing(self) -> SessionRecordingListFromQuery:
        return SessionRecordingListFromQuery(
            team=self.team,
            query=self._scoped[0],
            hogql_query_modifiers=self.modifiers,
            user=self.user,
            required_properties=self._scoped[1],
        )

    def _calculate(self) -> RecordingsQueryResponse:
        tag_queries(product=Product.REPLAY, feature=Feature.QUERY)

        result = self._listing().run()

        results = [self._map_recording(row) for row in result.results]
        self._add_emails(results)

        return RecordingsQueryResponse(
            results=results,
            has_next=result.has_more_recording,
            next_cursor=result.next_cursor,
        )

    def apply_dashboard_filters(self, dashboard_filter: DashboardFilter) -> None:
        # RecordingsQuery has no dateRange, so the base class would skip it and a dashboard's range and filters would
        # not narrow the list.
        # One end at a time, so a filter with only `date_to` keeps the query's start instead of scanning every recording.
        if dashboard_filter.date_from:
            self.query.date_from = dashboard_filter.date_from
        if dashboard_filter.date_to:
            self.query.date_to = dashboard_filter.date_to
        if dashboard_filter.properties:
            self.query.properties = (self.query.properties or []) + dashboard_filter.properties

    def _add_emails(self, results: list[SessionRecordingType]) -> None:
        # Only the email, so a list can name who it shows without caching every person property with the result.
        distinct_ids = sorted({recording.distinct_id for recording in results if recording.distinct_id})
        if not distinct_ids or self._email_restricted:
            return
        with personhog_caller_tag("replay/recordings-query-emails"):
            persons = get_persons_mapped_by_distinct_id(self.team.pk, distinct_ids)
        for i, recording in enumerate(results):
            person = persons.get(recording.distinct_id) if recording.distinct_id else None
            email = person.properties.get("email") if person and person.properties else None
            results[i] = recording.model_copy(update={"email": email if isinstance(email, str) else None})

    def to_query(self):
        return self._listing().get_query()

    @staticmethod
    def _map_recording(row: dict[str, Any]) -> SessionRecordingType:
        start_time = row["start_time"]
        end_time = row["end_time"]

        return SessionRecordingType(
            id=row["session_id"],
            distinct_id=row.get("distinct_id"),
            start_time=start_time.isoformat() if hasattr(start_time, "isoformat") else str(start_time),
            end_time=end_time.isoformat() if hasattr(end_time, "isoformat") else str(end_time),
            recording_duration=row["duration"],
            active_seconds=row.get("active_seconds"),
            inactive_seconds=row.get("inactive_seconds"),
            click_count=row.get("click_count"),
            keypress_count=row.get("keypress_count"),
            mouse_activity_count=row.get("mouse_activity_count"),
            console_log_count=row.get("console_log_count"),
            console_warn_count=row.get("console_warn_count"),
            console_error_count=row.get("console_error_count"),
            start_url=row.get("first_url"),
            activity_score=row.get("activity_score"),
            ongoing=row.get("ongoing"),
            recording_ttl=row.get("recording_ttl"),
            retention_period_days=row.get("retention_period_days"),
            # These fields require Postgres enrichment which the query runner skips.
            # Sensible defaults match Max AI's approach in filter_session_recordings.py.
            viewed=False,
            viewers=[],
            snapshot_source=SnapshotSource.WEB,
        )
