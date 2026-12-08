from functools import cached_property
from typing import TYPE_CHECKING, Any

from posthog.schema import (
    CachedRecordingsQueryResponse,
    DashboardFilter,
    FilterLogicalOperator,
    RecordingsQuery,
    RecordingsQueryResponse,
    SessionRecordingType,
    SnapshotSource,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.clickhouse.workload import Workload
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.types import AnyPropertyFilter

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.authorization.backend.facade import api as authorization_api
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.session_replay.backend.facade.contracts import (
    REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX,
    REPLAY_EMAILS_QUERY_STATUS_LABEL,
    REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX,
    REPLAY_RECORDINGS_QUERY_STATUS_LABEL,
    REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX,
)
from products.session_replay.backend.logic import recordings
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery

if TYPE_CHECKING:
    from posthog.models.user import User

# The newest pinned recordings of a collection a list reads, which keeps the ClickHouse IN clause small.
MAX_COLLECTION_SESSION_IDS = 1000

# Two lookups on the sort keys; joining persons onto person_distinct_ids reads all of the team's persons.
PERSON_IDS_QUERY = "SELECT distinct_id, person_id FROM person_distinct_ids WHERE distinct_id IN {distinct_ids}"
# A client can send any string as `email`, and one person's value repeats on every row of a page, so cap it.
PERSON_EMAILS_QUERY = (
    "SELECT id, if(JSONType(properties, 'email') = 'String' AND length(properties.email) <= 254, "
    "properties.email, NULL) FROM persons WHERE id IN {person_ids}"
)


class RecordingsQueryRunner(AnalyticsQueryRunner[RecordingsQueryResponse]):
    query: RecordingsQuery
    cached_response: CachedRecordingsQueryResponse

    def validate_query_runner_access(self, user: "User") -> bool:
        # The generic query endpoint serves cached responses without rebuilding the query, so
        # checks made while building it never run on a cache hit; this hook is what keeps a denied
        # viewer from reading a cached list. The list names people and pages, so it needs the same
        # replay access as the recordings list and the v1 replay widget.
        if not authorization_api.check(
            resource=Resource(type=ResourceType.SESSION_RECORDING, project_id=self.team.pk),
            action=Action.VIEW,
            subject=Subject(user_id=user.pk),
        ):
            raise UserAccessControlError("session_recording", "viewer")
        # A saved filter can bring its own exposure filter, so check the query it resolves to.
        experiment_exposure = self._scoped[0].experiment_exposure
        if experiment_exposure is None:
            return True
        # Deferred: the experiments facade package imports posthog.api on init, which circles
        # back into this module's imports through the replay-deletion temporal activities.
        from products.experiments.backend.facade.replay import validate_experiment_exposure_access  # noqa: PLC0415

        return validate_experiment_exposure_access(self.team, user, experiment_exposure.experiment_id)

    @cached_property
    def _scoped(self) -> tuple[RecordingsQuery, list[AnyPropertyFilter]]:
        """The query the scope resolves to, and the property filters that must match on top of it."""
        scope = self.query.scope
        required: list[AnyPropertyFilter] = []
        if scope is None:
            return self.query, required
        # The listing refuses a query that still carries a scope, since it can't resolve one.
        query = self.query.model_copy(update={"scope": None})
        if not (scope.saved_filter or scope.collection):
            # A scope whose id went missing matches nothing rather than every recording.
            return query.model_copy(update={"session_ids": []}), required
        if scope.saved_filter:
            saved = recordings.saved_filter_recordings_query(self.team, scope.saved_filter, self.user)
            if saved is None:
                # A saved filter the user can't view, or that is gone, matches nothing rather than every recording.
                return query.model_copy(update={"session_ids": []}), required
            # The saved filter supplies the criteria and its own date range, as in v1; this query keeps only its
            # paging and order, so a caller can't widen the filter with an operand or a test-account flag.
            own = {
                field: getattr(query, field)
                for field in query.model_fields_set
                & {"limit", "offset", "after", "order", "order_direction", "required_properties"}
                # A serialized query carries its defaults, so a default value is no override.
                if getattr(query, field) is not None
                and getattr(query, field) != RecordingsQuery.model_fields[field].default
            }
            query = saved.model_copy(update=own)
            # Kept out of the saved list so they narrow it even when it matches any of its filters.
            required += list(self.query.properties or [])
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

    def _on_user_changed(self) -> None:
        super()._on_user_changed()
        self.__dict__.pop("_scoped", None)
        self.__dict__.pop("_email_restricted", None)

    @cached_property
    def _email_restricted(self) -> bool:
        return recordings.email_restricted(self.team, self.user)

    def query_status_labels(self) -> list[str] | None:
        labels = [REPLAY_RECORDINGS_QUERY_STATUS_LABEL]
        scope = self.query.scope
        if scope and scope.collection:
            labels.append(f"{REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX}{scope.collection}")
        if scope and scope.saved_filter:
            labels.append(f"{REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX}{scope.saved_filter}")
        experiment_exposure = self._scoped[0].experiment_exposure
        if experiment_exposure is not None:
            labels.append(f"{REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX}{experiment_exposure.experiment_id}")
        if not self._email_restricted:
            labels.append(REPLAY_EMAILS_QUERY_STATUS_LABEL)
        return labels

    def _listing(self) -> SessionRecordingListFromQuery:
        return SessionRecordingListFromQuery(
            team=self.team,
            query=self._scoped[0],
            hogql_query_modifiers=self.modifiers,
            user=self.user,
            required_properties=self._scoped[1],
            # Pinned recordings stay listed however old they are, as on the collection's own page.
            bypass_date_window_for_session_ids=bool(self.query.scope and self.query.scope.collection),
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
            scope = self.query.scope
            # The listing reads an unset operand as match-any.
            if self.query.operand != FilterLogicalOperator.AND_ and not (scope and scope.saved_filter):
                # Appended to a match-any list they would widen it instead of narrowing it. On the query, so a
                # refresh that a worker rebuilds from the serialized query still applies them.
                self.query.required_properties = (self.query.required_properties or []) + dashboard_filter.properties
            else:
                # Kept on the query so they survive a caller that applies filters and then rebuilds the runner.
                self.query.properties = (self.query.properties or []) + dashboard_filter.properties
        self.__dict__.pop("_scoped", None)

    def _add_emails(self, results: list[SessionRecordingType]) -> None:
        # Only the email, so a list can name who it shows without caching every person property with the result.
        distinct_ids = sorted({recording.distinct_id for recording in results if recording.distinct_id})
        if not distinct_ids or self._email_restricted:
            return
        person_ids = dict(self._hogql_rows(PERSON_IDS_QUERY, distinct_ids=distinct_ids))
        if not person_ids:
            return
        emails = {
            str(person_id): email
            for person_id, email in self._hogql_rows(
                PERSON_EMAILS_QUERY, person_ids=sorted({str(i) for i in person_ids.values()})
            )
        }
        for i, recording in enumerate(results):
            person_id = person_ids.get(recording.distinct_id) if recording.distinct_id else None
            email = emails.get(str(person_id)) if person_id else None
            results[i] = recording.model_copy(update={"email": email if isinstance(email, str) and email else None})

    def _hogql_rows(self, query: str, **placeholders: list[str]) -> list[Any]:
        select = parse_select(query)
        assert isinstance(select, ast.SelectQuery)
        # Without one the default 100-row cap drops people from a larger page; a distinct id can map to a
        # person more than once, so leave room for duplicates.
        select.limit = ast.Constant(value=2 * sum(len(values) for values in placeholders.values()))
        return execute_hogql_query(
            select,
            self.team,
            placeholders={key: ast.Constant(value=value) for key, value in placeholders.items()},
            limit_context=LimitContext.QUERY,
            # Follows the caller, like the list query: an API-key or background run stays off the online cluster.
            workload=Workload.DEFAULT,
        ).results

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
