import datetime
import dataclasses
from functools import cached_property
from zoneinfo import ZoneInfo

from django.db import OperationalError

import structlog

from posthog.schema import (
    CachedErrorTrackingQueryResponse,
    ErrorTrackingIssueTagsFilter,
    ErrorTrackingQuery,
    ErrorTrackingQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.schema.error_tracking_fingerprint_issue_state import PENDING_UPDATES_HOGQL_CONTEXT_KEY
from posthog.hogql.database.schema.error_tracking_recent_issue_state import RECENT_ISSUE_STATE_HOGQL_CONTEXT_KEY
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.hogql_queries.paginators import HogQLHasMorePaginator
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.utils import relative_date_parse

from products.error_tracking.backend.facade.query_utils import trend_volume_resolution
from products.error_tracking.backend.hogql_queries.access import ErrorTrackingQueryRunnerAccessMixin
from products.error_tracking.backend.hogql_queries.applied_issue_tags import applied_issue_tags_query
from products.error_tracking.backend.hogql_queries.error_tracking_query_builder import ErrorTrackingQueryBuilder
from products.error_tracking.backend.hogql_queries.error_tracking_query_runner_utils import validate_uuid_param
from products.error_tracking.backend.hogql_queries.issue_state_overlay import (
    RECENT_ISSUE_STATE_OVERLAY_UNAVAILABLE,
    RecentIssueState,
    issue_state_changed_within_window,
    latest_issue_state_watermark,
    load_recent_issue_states,
)
from products.error_tracking.backend.logic.issue_tags.enabled import enabled_issue_tag_definitions
from products.error_tracking.backend.logic.issue_tags.reader import group_issue_tags
from products.error_tracking.backend.logic.issue_tags.registry import IssueTagDefinition

logger = structlog.get_logger(__name__)


class ErrorTrackingQueryRunner(ErrorTrackingQueryRunnerAccessMixin, AnalyticsQueryRunner[ErrorTrackingQueryResponse]):
    query: ErrorTrackingQuery
    cached_response: CachedErrorTrackingQueryResponse
    paginator: HogQLHasMorePaginator
    date_from: datetime.datetime
    date_to: datetime.datetime

    CACHE_VERSION = 4

    def __init__(self, *args, align_volume_buckets_to_midpoint: bool = False, **kwargs) -> None:
        self.align_volume_buckets_to_midpoint = align_volume_buckets_to_midpoint
        super().__init__(*args, **kwargs)
        self.query.issueId = validate_uuid_param(self.query.issueId, "issueId")
        self.query.personId = validate_uuid_param(self.query.personId, "personId")
        self.paginator = HogQLHasMorePaginator.from_limit_context(
            limit_context=LimitContext.QUERY,
            limit=self.query.limit if self.query.limit else None,
            offset=self.query.offset,
        )
        self.date_to = ErrorTrackingQueryRunner.parse_relative_date_to(self.query.dateRange.date_to)
        self.date_from = ErrorTrackingQueryRunner.parse_relative_date_from(
            self.query.dateRange.date_from, self.team.timezone_info, default_end=self.date_to
        )

        if self.query.withAggregations is None:
            self.query.withAggregations = True

        # First/last event fetches read every matching event's full properties blob, so they
        # must be opted into explicitly rather than defaulting on.
        if self.query.withFirstEvent is None:
            self.query.withFirstEvent = False

        if self.query.withLastEvent is None:
            self.query.withLastEvent = False

        # Defaults to reading, so an entry point that never builds a cache key keeps the overlay.
        self._overlay_read_needed: bool = True

    @cached_property
    def _builder(self) -> ErrorTrackingQueryBuilder:
        return self._make_builder(include_recent_issue_state=False)

    def _make_builder(self, *, include_recent_issue_state: bool) -> ErrorTrackingQueryBuilder:
        query = self.query
        if self.align_volume_buckets_to_midpoint:
            # Trend buckets can exceed the public schema limit, so derive them without revalidating the query.
            query = query.model_copy(update={"volumeResolution": trend_volume_resolution(query.volumeResolution)})
        return ErrorTrackingQueryBuilder(
            query,
            self.team,
            self.date_from,
            self.date_to,
            include_recent_issue_state=include_recent_issue_state,
            issue_tags_filter=self._issue_tags_filter,
        )

    @cached_property
    def _enabled_tag_definitions(self) -> tuple[IssueTagDefinition, ...]:
        return enabled_issue_tag_definitions(self.team.pk, self.user)

    @cached_property
    def _issue_tags_filter(self) -> ErrorTrackingIssueTagsFilter | None:
        """The query's tag filter with the deprecated one-tag filter added, and without the keys the user cannot see."""
        tags = self.query.issueTags or ErrorTrackingIssueTagsFilter()
        has, has_not = set(tags.has or []), set(tags.hasNot or [])
        if self.query.issueTag is not None:
            (has if self.query.issueTag.applied else has_not).add(self.query.issueTag.key)
        if not has and not has_not:
            return None
        visible_keys = {definition.key for definition in self._enabled_tag_definitions}
        has &= visible_keys
        has_not &= visible_keys
        if not has and not has_not:
            return None
        return ErrorTrackingIssueTagsFilter(has=sorted(has), hasNot=sorted(has_not))

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()
        payload["error_tracking_cache_version"] = self.CACHE_VERSION
        if self.align_volume_buckets_to_midpoint:
            payload["align_volume_buckets_to_midpoint"] = True
        # Use a stable marker when the primary read fails so an existing cached result can still load.
        try:
            watermark = latest_issue_state_watermark(self.team.pk)
        except OperationalError:
            logger.warning("error_tracking_issue_state_watermark_unavailable", team_id=self.team.pk, exc_info=True)
            RECENT_ISSUE_STATE_OVERLAY_UNAVAILABLE.labels(read="watermark").inc()
            payload["error_tracking_issue_state_watermark"] = "unavailable"
        else:
            self._overlay_read_needed = issue_state_changed_within_window(watermark)
            payload["error_tracking_issue_state_watermark"] = watermark.isoformat() if watermark is not None else None
        return payload

    @classmethod
    def parse_relative_date_from(
        cls, date: str | None, timezone_info: ZoneInfo, default_end: datetime.datetime | None = None
    ) -> datetime.datetime:
        if date == "all":
            return datetime.datetime.now(tz=ZoneInfo("UTC")) - datetime.timedelta(days=365 * 4)
        if date is None:
            # A missing date_from must not silently mean "all time" — that's a 4-year events
            # scan. Anchor the default window to the range end so date_to-only queries stay valid.
            return (default_end or datetime.datetime.now(tz=ZoneInfo("UTC"))) - datetime.timedelta(days=7)
        return relative_date_parse(
            date, now=datetime.datetime.now(tz=ZoneInfo("UTC")), timezone_info=timezone_info, always_truncate=True
        )

    @classmethod
    def parse_relative_date_to(cls, date: str | None) -> datetime.datetime:
        if not date:
            return datetime.datetime.now(tz=ZoneInfo("UTC"))
        if date == "all":
            raise ValueError("Invalid date range")
        return relative_date_parse(date, ZoneInfo("UTC"), increase=True)

    def to_query(self) -> ast.SelectQuery:
        return self._builder.build_query()

    MAX_PENDING_FINGERPRINT_ISSUE_STATE_UPDATES = 50

    def _hogql_context(self, recent_issue_states: list[RecentIssueState] | None = None) -> HogQLContext:
        ctx = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        raw = (self.query.pendingFingerprintIssueStateUpdates or [])[: self.MAX_PENDING_FINGERPRINT_ISSUE_STATE_UPDATES]
        if raw:
            ctx.data_to_ingest[PENDING_UPDATES_HOGQL_CONTEXT_KEY] = [row.model_dump(mode="json") for row in raw]
        if recent_issue_states:
            ctx.data_to_ingest[RECENT_ISSUE_STATE_HOGQL_CONTEXT_KEY] = [
                state.as_external_table_row() for state in recent_issue_states
            ]
        return ctx

    def recent_issue_states(self) -> list[RecentIssueState]:
        if not self._overlay_read_needed:
            return []
        with self.timings.measure("error_tracking_query_recent_issue_state"):
            # Keep ClickHouse available when the primary read fails.
            try:
                return load_recent_issue_states(self.team.pk)
            except OperationalError:
                logger.warning("error_tracking_recent_issue_states_unavailable", team_id=self.team.pk, exc_info=True)
                RECENT_ISSUE_STATE_OVERLAY_UNAVAILABLE.labels(read="recent_states").inc()
                return []

    def _calculate(self) -> ErrorTrackingQueryResponse:
        recent_issue_states = self.recent_issue_states()
        context = self._hogql_context(recent_issue_states)
        builder = self._make_builder(include_recent_issue_state=bool(recent_issue_states))
        with self.timings.measure("error_tracking_query_hogql_execute"):
            query_result = self.paginator.execute_hogql_query(
                query=builder.build_query(),
                team=self.team,
                query_type="ErrorTrackingQuery",
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                filters=builder.hogql_filters(),
                user=self.user,
                context=context,
            )

        columns, results = self._attach_events(query_result.columns or [], query_result.results, context.database)

        return ErrorTrackingQueryResponse(
            columns=columns,
            results=self._attach_tags(builder.process_results(columns, results), context.database),
            timings=query_result.timings,
            hogql=query_result.hogql,
            modifiers=self.modifiers,
            **self.paginator.response_params(),
        )

    def _follow_up_context(self, database: Database | None) -> HogQLContext:
        # The list query built this database already, so the follow-up queries reuse it and do not build another.
        return HogQLContext(
            team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True, database=database
        )

    def _attach_tags(self, results: list[dict], database: Database | None) -> list[dict]:
        if not results or not self._enabled_tag_definitions:
            return results
        keys = [definition.key for definition in self._enabled_tag_definitions]
        with self.timings.measure("error_tracking_query_tags"):
            response = execute_hogql_query(
                query=applied_issue_tags_query(keys, [result["id"] for result in results]),
                team=self.team,
                query_type="ErrorTrackingIssueTagsQuery",
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                user=self.user,
                context=self._follow_up_context(database),
            )
        rows = ((issue_id, key, None) for _latest_value, issue_id, key in response.results)
        tags_by_issue = group_issue_tags(rows, self._enabled_tag_definitions)
        for result in results:
            result["tags"] = [dataclasses.asdict(tag) for tag in tags_by_issue.get(result["id"], [])]
        return results

    # Aggregation queries return only event uuids for first/last event (reading the
    # properties blob inside argMin/argMax decompresses every matching event's blob);
    # the payloads are fetched here with a point lookup over just the selected uuids.
    EVENT_UUID_COLUMNS = {"first_event_uuid": "first_event", "last_event_uuid": "last_event"}

    def _attach_events(self, columns: list[str], results: list, database: Database | None) -> tuple[list[str], list]:
        uuid_indexes = [index for index, column in enumerate(columns) if column in self.EVENT_UUID_COLUMNS]
        if not uuid_indexes:
            return columns, results

        uuids = {str(row[index]) for row in results for index in uuid_indexes if row[index] is not None}
        events: dict[str, tuple] = {}
        if uuids:
            with self.timings.measure("error_tracking_query_event_fetch"):
                event_result = execute_hogql_query(
                    query=parse_select(
                        # The explicit LIMIT matters: without one, execute_hogql_query applies
                        # the default 100-row limit and silently drops payloads beyond it.
                        """
                        SELECT uuid, distinct_id, timestamp, properties
                        FROM events
                        WHERE event = '$exception'
                            AND uuid IN {uuids}
                            AND timestamp >= toDateTime({date_from})
                            AND timestamp <= toDateTime({date_to})
                        LIMIT 1 BY uuid
                        LIMIT {event_limit}
                        """,
                        placeholders={
                            "uuids": ast.Constant(value=sorted(uuids)),
                            "date_from": ast.Constant(value=self.date_from),
                            "date_to": ast.Constant(value=self.date_to),
                            "event_limit": ast.Constant(value=len(uuids)),
                        },
                    ),
                    team=self.team,
                    query_type="ErrorTrackingEventFetchQuery",
                    timings=self.timings,
                    modifiers=self.modifiers,
                    limit_context=self.limit_context,
                    user=self.user,
                    context=self._follow_up_context(database),
                )
            events = {str(row[0]): row for row in event_result.results}

        new_columns = [self.EVENT_UUID_COLUMNS.get(column, column) for column in columns]
        new_results = []
        for row in results:
            row = list(row)
            for index in uuid_indexes:
                row[index] = events.get(str(row[index])) if row[index] is not None else None
            new_results.append(row)
        return new_columns, new_results
