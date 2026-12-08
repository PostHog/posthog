from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import time_machine
from posthog.test.base import (
    ClickhouseTestMixin,
    NonAtomicBaseTestKeepIdentities,
    _create_event,
    _create_person,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest import TestCase, mock

from django.db import OperationalError
from django.utils.timezone import now

from dateutil.relativedelta import relativedelta
from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    DateRange,
    ErrorTrackingIssueFilter,
    ErrorTrackingIssueTagFilter,
    ErrorTrackingIssueTagsFilter,
    ErrorTrackingQuery,
    ErrorTrackingQueryIssueSeverity,
    ErrorTrackingSimilarIssuesQuery,
    EventPropertyFilter,
    FilterLogicalOperator,
    PersonPropertyFilter,
    PersonsOnEventsMode,
    PropertyGroupFilter,
    PropertyGroupFilterValue,
    PropertyOperator,
)

from posthog.hogql import ast
from posthog.hogql.editor_assist_metrics import HOGQL_DATABASE_BUILD_TOTAL
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client import sync_execute
from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.models.utils import uuid7

from products.access_control.backend.facade.testing import create_access_control, create_role
from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.error_tracking.backend.hogql_queries.access import ErrorTrackingQueryRunnerAccessMixin
from products.error_tracking.backend.hogql_queries.error_tracking_breakdowns_query_runner import (
    ErrorTrackingBreakdownsQueryRunner,
)
from products.error_tracking.backend.hogql_queries.error_tracking_fingerprint_projection_query_runner import (
    ErrorTrackingFingerprintProjectionQueryRunner,
)
from products.error_tracking.backend.hogql_queries.error_tracking_issue_correlation_query_runner import (
    ErrorTrackingIssueCorrelationQueryRunner,
)
from products.error_tracking.backend.hogql_queries.error_tracking_query_builder import ErrorTrackingQueryBuilder
from products.error_tracking.backend.hogql_queries.error_tracking_query_runner import ErrorTrackingQueryRunner
from products.error_tracking.backend.hogql_queries.error_tracking_query_runner_utils import (
    SEVERITY_RANKING,
    extract_event,
    search_tokenizer,
)
from products.error_tracking.backend.hogql_queries.error_tracking_similar_issues_query_runner import (
    ErrorTrackingSimilarIssuesQueryRunner,
    SimilarFingerprint,
)
from products.error_tracking.backend.hogql_queries.issue_state_overlay import (
    MAX_RECENT_ISSUE_STATES,
    load_recent_issue_states,
)
from products.error_tracking.backend.logic import team_flags
from products.error_tracking.backend.logic.issue_tags import registry
from products.error_tracking.backend.logic.issue_tags.flag import ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import IssueTagDefinition
from products.error_tracking.backend.models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueAssignment,
    ErrorTrackingIssueFingerprintV2,
    override_error_tracking_issue_fingerprint,
    sync_issues_to_clickhouse,
    update_error_tracking_issue_fingerprints,
)
from products.error_tracking.backend.sql import ERROR_TRACKING_ISSUE_TAGS_RAW_TABLE, INSERT_ERROR_TRACKING_ISSUE_TAG
from products.event_definitions.backend.facade.enums import PropertyType
from products.event_definitions.backend.models import PropertyDefinition

BLOCKS_CHECKOUT = IssueTagDefinition(
    key="blocks_checkout",
    label="Blocks checkout",
    description="The error stops a user from paying.",
    question_version=1,
    enabled_flag="error-tracking-issue-tag-blocks-checkout",
    taggers=(),
)
OTHER_TAG = dataclasses.replace(BLOCKS_CHECKOUT, key="other_tag", label="Other tag", color="teal")
THIRD_TAG = dataclasses.replace(BLOCKS_CHECKOUT, key="third_tag", label="Third tag")


@frozen
class _TagRow:
    issue_id: str
    key: str
    value: bool | None
    version: int = 1
    is_deleted: bool = False


def _database_builds() -> float:
    return sum(
        sample.value
        for metric in HOGQL_DATABASE_BUILD_TOTAL.collect()
        for sample in metric.samples
        if sample.name.endswith("_total")
    )


class TestErrorTrackingQueryRunner(ClickhouseTestMixin, NonAtomicBaseTestKeepIdentities):
    distinct_id_one = "user_1"
    distinct_id_two = "user_2"

    group0_id = "lolol0:xxx"
    group1_id = "lolol1:xxx"

    issue_name_one = "TypeError"
    issue_name_two = "ReferenceError"
    issue_id_one = "01936e7f-d7ff-7314-b2d4-7627981e34f0"
    issue_id_two = "01936e80-5e69-7e70-b837-871f5cdad28b"
    issue_id_three = "01936e80-aa51-746f-aec4-cdf16a5c5332"
    issue_id_four = "01936e81-1d2c-7bb6-9f2e-2a1a3a0c54c1"
    issue_id_five = "01936e81-6a73-7f41-8d58-6c0f9e1c7b2a"
    issue_one_fingerprint = "issue_one_fingerprint"
    issue_two_fingerprint = "issue_two_fingerprint"
    issue_three_fingerprint = "issue_three_fingerprint"
    issue_four_fingerprint = "issue_four_fingerprint"
    issue_five_fingerprint = "issue_five_fingerprint"

    def override_fingerprint(self, fingerprint, issue_id, version=1):
        update_error_tracking_issue_fingerprints(team_id=self.team.pk, issue_id=issue_id, fingerprints=[fingerprint])
        override_error_tracking_issue_fingerprint(
            team_id=self.team.pk, fingerprint=fingerprint, issue_id=issue_id, version=version
        )
        # reflect the new fingerprint -> issue mapping in the denormalized ClickHouse table
        sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=self.team.pk)

    def create_issue(self, issue_id, fingerprint, name=None, status=ErrorTrackingIssue.Status.ACTIVE):
        issue = ErrorTrackingIssue.objects.create(id=issue_id, team=self.team, status=status, name=name)
        ErrorTrackingIssueFingerprintV2.objects.create(team=self.team, issue=issue, fingerprint=fingerprint)
        sync_issues_to_clickhouse(issue_ids=[issue.id], team_id=self.team.pk)
        return issue

    def create_events_and_issue(
        self,
        issue_id,
        fingerprint,
        distinct_ids,
        timestamp=None,
        exception_list=None,
        additional_properties=None,
        issue_name=None,
        person_id=None,
    ):
        if timestamp:
            with time_machine.travel(timestamp, tick=False):
                self.create_issue(issue_id, fingerprint, name=issue_name)
        else:
            self.create_issue(issue_id, fingerprint, name=issue_name)

        event_properties = {"$exception_issue_id": issue_id, "$exception_fingerprint": fingerprint}
        if exception_list:
            event_properties["$exception_list"] = exception_list

        for distinct_id in distinct_ids:
            _create_event(
                distinct_id=distinct_id,
                event="$exception",
                team=self.team,
                properties={**event_properties, **additional_properties} if additional_properties else event_properties,
                timestamp=timestamp,
                person_id=person_id,
            )

        sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=self.team.pk)

    @classmethod
    def setUpClass(cls) -> None:
        from ee.clickhouse.materialized_columns.columns import get_materialized_columns, materialize

        materialized_columns = get_materialized_columns("events")
        for property_name in ("$exception_issue_id", "$exception_types", "$exception_values"):
            if (property_name, "properties") not in materialized_columns:
                materialize("events", property_name, is_nullable=property_name == "$exception_issue_id")
        super().setUpClass()

    def test_fingerprint_grouping_key_uses_stable_json_expression(self):
        response = self._calculate()

        self.assertIn("JSONExtractString(e.properties, '$exception_fingerprint')", response["hogql"])
        self.assertNotIn("mat_$exception_fingerprint", response["hogql"])

    @parameterized.expand(
        [
            (PersonsOnEventsMode.DISABLED,),
            (PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,),
            (PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,),
            (PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,),
        ]
    )
    def test_user_aggregation_does_not_resolve_person_overrides(self, persons_on_events_mode):
        self.team.modifiers = {"personsOnEventsMode": persons_on_events_mode}

        response = self._calculate(withAggregations=True)

        self.assertIn("e.event_person_id", response["hogql"])
        self.assertNotIn("person_distinct_id_overrides", response["hogql"])

    def setUp(self):
        super().setUp()

        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_person(
                team=self.team,
                distinct_ids=[self.distinct_id_one],
                is_identified=True,
            )
            _create_person(
                team=self.team,
                properties={
                    "email": "email@posthog.com",
                    "name": "Test User",
                },
                distinct_ids=[self.distinct_id_two],
                is_identified=True,
            )

            self.create_events_and_issue(
                issue_id=self.issue_id_one,
                issue_name=self.issue_name_one,
                fingerprint=self.issue_one_fingerprint,
                distinct_ids=[self.distinct_id_one, self.distinct_id_two],
                timestamp=now() - relativedelta(hours=3),
            )
            self.create_events_and_issue(
                issue_id=self.issue_id_two,
                issue_name=self.issue_name_two,
                fingerprint=self.issue_two_fingerprint,
                distinct_ids=[self.distinct_id_one],
                timestamp=now() - relativedelta(hours=2),
            )
            self.create_events_and_issue(
                issue_id=self.issue_id_three,
                fingerprint=self.issue_three_fingerprint,
                distinct_ids=[self.distinct_id_two],
                timestamp=now() - relativedelta(hours=1),
            )

        flush_persons_and_events()
        # test fixtures write each person row twice at the same version; collapse them so the
        # person join (test-account filter, person-property search) doesn't fan out count()
        sync_execute("OPTIMIZE TABLE person FINAL")

    def _calculate(
        self,
        dateRange=None,
        assignee=None,
        issueId=None,
        filterTestAccounts=False,
        searchQuery=None,
        filterGroup=None,
        orderBy="last_seen",
        orderDirection=None,
        status=None,
        severity=None,
        issueTag=None,
        issueTags=None,
        volumeResolution=1,
        withAggregations=False,
        withFirstEvent=False,
        personId=None,
        groupKey=None,
        groupTypeIndex=None,
    ):
        return (
            ErrorTrackingQueryRunner(
                team=self.team,
                query=ErrorTrackingQuery(
                    kind="ErrorTrackingQuery",
                    # Fixtures span back to 2020; request all-time so these correctness tests
                    # see them regardless of the production default window (covered by the
                    # parse_relative_date_from unit tests below).
                    dateRange=DateRange(date_from="all") if dateRange is None else dateRange,
                    assignee=assignee,
                    issueId=issueId,
                    filterTestAccounts=filterTestAccounts,
                    searchQuery=searchQuery,
                    filterGroup=filterGroup,
                    orderBy=orderBy,  # pyright: ignore[reportArgumentType]
                    orderDirection=orderDirection,
                    status=status,
                    severity=severity,
                    issueTag=issueTag,
                    issueTags=issueTags,
                    volumeResolution=volumeResolution,
                    withFirstEvent=withFirstEvent,
                    withAggregations=withAggregations,
                    personId=personId,
                    groupKey=groupKey,
                    groupTypeIndex=groupTypeIndex,
                ),
            )
            .calculate()
            .model_dump()
        )

    @parameterized.expand(
        [
            (
                "default",
                {},
                [
                    "id",
                    "status",
                    "severity",
                    "name",
                    "description",
                    "assignee_user_id",
                    "assignee_role_id",
                    "first_seen",
                    "last_seen",
                    "function",
                    "source",
                    "library",
                ],
            ),
            (
                "with_aggregations",
                {"withAggregations": True},
                [
                    "id",
                    "status",
                    "severity",
                    "name",
                    "description",
                    "assignee_user_id",
                    "assignee_role_id",
                    "first_seen",
                    "last_seen",
                    "function",
                    "source",
                    "occurrences",
                    "sessions",
                    "users",
                    "volumeRange",
                    "library",
                ],
            ),
            (
                "with_first_event",
                {"withFirstEvent": True},
                [
                    "id",
                    "status",
                    "severity",
                    "name",
                    "description",
                    "assignee_user_id",
                    "assignee_role_id",
                    "first_seen",
                    "last_seen",
                    "function",
                    "source",
                    "first_event",
                    "library",
                ],
            ),
            (
                "with_aggregations_and_first_event",
                {"withAggregations": True, "withFirstEvent": True},
                [
                    "id",
                    "status",
                    "severity",
                    "name",
                    "description",
                    "assignee_user_id",
                    "assignee_role_id",
                    "first_seen",
                    "last_seen",
                    "function",
                    "source",
                    "occurrences",
                    "sessions",
                    "users",
                    "volumeRange",
                    "first_event",
                    "library",
                ],
            ),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_column_names(self, _name, kwargs, expected_columns):
        columns = self._calculate(**kwargs)["columns"]
        self.assertEqual(columns, expected_columns)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_date_range_resolution(self):
        date_from = ErrorTrackingQueryRunner.parse_relative_date_from("-1d", self.team.timezone_info)
        date_to = ErrorTrackingQueryRunner.parse_relative_date_to("+1d")
        self.assertEqual(date_from, datetime(2022, 1, 9, 0, 0, 0, tzinfo=ZoneInfo(key="UTC")))
        self.assertEqual(date_to, datetime(2022, 1, 11, 12, 11, 0, tzinfo=ZoneInfo(key="UTC")))
        # Day ranges snap to midnight in the project timezone, not UTC.
        self.assertEqual(
            ErrorTrackingQueryRunner.parse_relative_date_from("-1d", ZoneInfo("America/Los_Angeles")),
            datetime(2022, 1, 9, 0, 0, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
        )

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_event_fetch_reuses_the_list_query_database(self) -> None:
        builds_before = _database_builds()

        results = self._calculate(withFirstEvent=True)["results"]

        self.assertIsNotNone(results[0]["first_event"])
        self.assertEqual(_database_builds() - builds_before, 1)

    def test_event_fetching_defaults_off(self):
        runner = ErrorTrackingQueryRunner(
            team=self.team,
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(),
                orderBy="last_seen",  # pyright: ignore[reportArgumentType]
                volumeResolution=1,
            ),
        )
        self.assertFalse(runner.query.withFirstEvent)
        self.assertFalse(runner.query.withLastEvent)
        self.assertTrue(runner.query.withAggregations)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_cache_payload_keeps_latest_issue_state_watermark_after_overlay_expiry(self):
        query = ErrorTrackingQuery(
            kind="ErrorTrackingQuery",
            dateRange=DateRange(date_from="all"),
            orderBy="last_seen",  # pyright: ignore[reportArgumentType]
            volumeResolution=1,
        )
        initial_payload = ErrorTrackingQueryRunner(
            team=self.team, query=query.model_copy(deep=True)
        ).get_cache_payload()
        mutation_timestamp = now() - timedelta(seconds=61)
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(state_updated_at=mutation_timestamp)

        mutated_payload = ErrorTrackingQueryRunner(
            team=self.team, query=query.model_copy(deep=True)
        ).get_cache_payload()
        with time_machine.travel("2022-01-10T12:13:00", tick=False):
            expired_payload = ErrorTrackingQueryRunner(
                team=self.team, query=query.model_copy(deep=True)
            ).get_cache_payload()

        self.assertNotEqual(
            initial_payload["error_tracking_issue_state_watermark"],
            mutated_payload["error_tracking_issue_state_watermark"],
        )
        self.assertEqual(
            mutated_payload["error_tracking_issue_state_watermark"],
            expired_payload["error_tracking_issue_state_watermark"],
        )

    def test_cache_payload_degrades_when_watermark_read_fails(self):
        query = ErrorTrackingQuery(
            kind="ErrorTrackingQuery",
            dateRange=DateRange(date_from="all"),
            orderBy="last_seen",  # pyright: ignore[reportArgumentType]
            volumeResolution=1,
        )
        with mock.patch(
            "products.error_tracking.backend.hogql_queries.error_tracking_query_runner.latest_issue_state_watermark",
            side_effect=OperationalError("query_wait_timeout"),
        ):
            payload = ErrorTrackingQueryRunner(team=self.team, query=query).get_cache_payload()

        self.assertEqual(payload["error_tracking_issue_state_watermark"], "unavailable")

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_missing_date_from_defaults_to_seven_days(self):
        # A missing date_from must default to a bounded 7-day window, not all-time.
        date_from = ErrorTrackingQueryRunner.parse_relative_date_from(None, self.team.timezone_info)
        self.assertEqual(date_from, datetime(2022, 1, 3, 12, 11, 0, tzinfo=ZoneInfo(key="UTC")))

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_date_to_only_window_ends_at_date_to(self):
        # date_to-only queries must anchor the default window to date_to, not to now.
        runner = ErrorTrackingQueryRunner(
            team=self.team,
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(date_to="2021-06-01"),
                orderBy="last_seen",  # pyright: ignore[reportArgumentType]
                volumeResolution=1,
            ),
        )
        self.assertEqual(runner.date_from, runner.date_to - timedelta(days=7))

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_issue_grouping(self):
        results = self._calculate(issueId=self.issue_id_one, withAggregations=True)["results"]
        # returns a single group with multiple errors
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], self.issue_id_one)
        self.assertEqual(results[0]["aggregations"]["occurrences"], 2)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_search_query(self):
        self.create_events_and_issue(
            issue_id="01936e81-b0ce-7b56-8497-791e505b0d0c",
            fingerprint="fingerprint_DatabaseNotFoundX",
            distinct_ids=[self.distinct_id_one],
            exception_list=[{"type": "DatabaseNotFoundX", "value": "this is the same error message"}],
            additional_properties={"$exception_types": "['DatabaseNotFoundX']"},
        )
        self.create_events_and_issue(
            issue_id="01936e81-f5ce-79b1-99f1-f0e9675fcfef",
            fingerprint="fingerprint_DatabaseNotFoundY",
            distinct_ids=[self.distinct_id_one],
            exception_list=[{"type": "DatabaseNotFoundY", "value": "this is the same error message"}],
            additional_properties={"$exception_types": "['DatabaseNotFoundY']"},
        )
        self.create_events_and_issue(
            issue_id="01936e82-241e-7e27-b47d-6659c54eb0be",
            fingerprint="fingerprint_xyz",
            distinct_ids=[self.distinct_id_two],
            exception_list=[{"type": "xyz", "value": "this is the same error message"}],
            additional_properties={"$exception_types": "['xyz']"},
        )
        flush_persons_and_events()

        results = sorted(
            self._calculate(
                dateRange=DateRange(date_from="-1d", date_to="+1d"),
                filterTestAccounts=True,
                searchQuery="databasenot",
                withAggregations=True,
            )["results"],
            key=lambda x: x["id"],
        )

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], "01936e81-b0ce-7b56-8497-791e505b0d0c")
        self.assertEqual(results[0]["aggregations"]["occurrences"], 1)
        self.assertEqual(results[0]["aggregations"]["sessions"], 0)
        self.assertEqual(results[0]["aggregations"]["users"], 1)

        self.assertEqual(results[1]["id"], "01936e81-f5ce-79b1-99f1-f0e9675fcfef")
        self.assertEqual(results[1]["aggregations"]["occurrences"], 1)
        self.assertEqual(results[1]["aggregations"]["sessions"], 0)
        self.assertEqual(results[1]["aggregations"]["users"], 1)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_search_query_matches_current_issue_id_and_event_text(self) -> None:
        current_issue_id = str(uuid7())
        self.create_issue(current_issue_id, "new_issue_fingerprint")
        self.override_fingerprint(self.issue_three_fingerprint, current_issue_id)
        _create_event(
            distinct_id=self.distinct_id_one,
            event="$exception",
            team=self.team,
            properties={
                "$exception_issue_id": self.issue_id_two,
                "$exception_fingerprint": self.issue_two_fingerprint,
                "$exception_values": f"An error mentions {current_issue_id}",
            },
        )
        flush_persons_and_events()

        results = self._calculate(searchQuery=f" {current_issue_id.upper()} ", withAggregations=True)["results"]

        self.assertEqual({result["id"] for result in results}, {current_issue_id, self.issue_id_two})

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_empty_search_query(self):
        results = self._calculate(searchQuery="probs not found")["results"]
        self.assertEqual(len(results), 0)

    @time_machine.travel("2022-01-10 12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_search_query_with_multiple_search_items(self):
        self.create_events_and_issue(
            issue_id="01936e81-b0ce-7b56-8497-791e505b0d0c",
            fingerprint="fingerprint_DatabaseNotFoundX",
            distinct_ids=[self.distinct_id_one],
            additional_properties={
                "$exception_types": "['DatabaseNotFoundX']",
                "$exception_values": "['this is the same error message']",
                "$exception_sources": "['posthog/clickhouse/client/execute.py']",
            },
        )

        self.create_events_and_issue(
            issue_id="01936e81-f5ce-79b1-99f1-f0e9675fcfef",
            fingerprint="fingerprint_DatabaseNotFoundY",
            distinct_ids=[self.distinct_id_two],
            additional_properties={
                "$exception_types": "['DatabaseNotFoundY']",
                "$exception_values": "['this is the same error message']",
                "$exception_sources": "['posthog/clickhouse/client/execute.py']",
            },
        )
        flush_persons_and_events()

        results = self._calculate(
            filterTestAccounts=True, searchQuery="databasenotfoundX clickhouse/client/execute.py", withAggregations=True
        )["results"]

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "01936e81-b0ce-7b56-8497-791e505b0d0c")
        self.assertEqual(results[0]["aggregations"]["occurrences"], 1)
        self.assertEqual(results[0]["aggregations"]["sessions"], 0)
        self.assertEqual(results[0]["aggregations"]["users"], 1)

    @parameterized.expand([("event", PropertyDefinition.Type.EVENT), ("person", PropertyDefinition.Type.PERSON)])
    @time_machine.travel("2022-01-10 12:11:00", tick=False)
    def test_search_with_non_string_property_definition(self, _name, definition_type):
        # A Boolean definition makes the property swapper cast `email` away from
        # String, which used to make `lower()` reject it and fail the query.
        PropertyDefinition.objects.create(
            team=self.team, name="email", type=definition_type, property_type=PropertyType.Boolean
        )
        self.create_events_and_issue(
            issue_id="01936e81-b0ce-7b56-8497-791e505b0d0c",
            fingerprint="fingerprint_DatabaseNotFoundX",
            distinct_ids=[self.distinct_id_one],
            additional_properties={"$exception_types": "['DatabaseNotFoundX']"},
        )
        flush_persons_and_events()

        results = self._calculate(searchQuery="databasenotfoundx")["results"]

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "01936e81-b0ce-7b56-8497-791e505b0d0c")

    @time_machine.travel("2022-01-10 12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_search_person_properties(self):
        distinct_id = "david@posthog.com"

        _create_person(
            team=self.team,
            distinct_ids=[distinct_id],
            properties={"email": distinct_id},
            is_identified=True,
        )

        self.create_events_and_issue(
            issue_id="684bd8ae-498f-4548-bc05-e621b5b5b9aa",
            fingerprint="fingerprint_DatabaseNotFoundX",
            distinct_ids=[distinct_id],
        )

        results = self._calculate(searchQuery="david@posthog.com")["results"]

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "684bd8ae-498f-4548-bc05-e621b5b5b9aa")

    @time_machine.travel("2020-01-10 12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_only_returns_exception_events(self):
        _create_event(
            distinct_id=self.distinct_id_one,
            event="$pageview",
            team=self.team,
            properties={"$exception_issue_id": self.issue_id_one},
        )
        flush_persons_and_events()

        results = self._calculate()["results"]
        self.assertEqual(len(results), 3)

    @time_machine.travel("2022-01-10 12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_correctly_counts_session_ids(self):
        common_properties = {
            "$exception_issue_id": self.issue_id_one,
            "$exception_fingerprint": self.issue_one_fingerprint,
        }
        _create_event(
            distinct_id=self.distinct_id_one,
            event="$exception",
            team=self.team,
            properties={"$session_id": str(uuid7()), **common_properties},
        )
        _create_event(
            distinct_id=self.distinct_id_one,
            event="$exception",
            team=self.team,
            properties={"$session_id": str(uuid7()), **common_properties},
        )
        # blank string
        _create_event(
            distinct_id=self.distinct_id_one,
            event="$exception",
            team=self.team,
            properties={"$session_id": "", **common_properties},
        )
        flush_persons_and_events()

        results = self._calculate(issueId=self.issue_id_one, withAggregations=True)["results"]
        self.assertEqual(results[0]["id"], self.issue_id_one)
        # only includes valid session ids
        self.assertEqual(results[0]["aggregations"]["sessions"], 2)

    @time_machine.travel("2022-01-10 12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_correctly_counts_persons(self):
        results = self._calculate(issueId=self.issue_id_one, withAggregations=True)["results"]
        self.assertEqual(results[0]["id"], self.issue_id_one)
        self.assertEqual(results[0]["aggregations"]["users"], 2)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_hogql_filters(self):
        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.OR_,
                        values=[
                            PersonPropertyFilter(
                                key="email", value="email@posthog.com", operator=PropertyOperator.EXACT
                            ),
                        ],
                    )
                ],
            )
        )["results"]
        # two errors exist for person with distinct_id_two
        self.assertEqual(len(results), 2)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_ordering(self):
        results = self._calculate(orderBy="last_seen")["results"]
        self.assertEqual([r["id"] for r in results], [self.issue_id_three, self.issue_id_two, self.issue_id_one])

        results = self._calculate(orderBy="first_seen")["results"]
        self.assertEqual([r["id"] for r in results], [self.issue_id_one, self.issue_id_two, self.issue_id_three])

    def _create_issues_four_and_five(self):
        # `sync_issues_to_clickhouse` stamps rows with the wall clock as their ReplacingMergeTree
        # version, and the test clock is frozen, so two syncs under one frozen instant write the
        # same version and ClickHouse picks between them arbitrarily. Create at the fixture instant.
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            for issue_id, fingerprint in (
                (self.issue_id_four, self.issue_four_fingerprint),
                (self.issue_id_five, self.issue_five_fingerprint),
            ):
                self.create_events_and_issue(
                    issue_id=issue_id,
                    fingerprint=fingerprint,
                    distinct_ids=[self.distinct_id_one],
                    timestamp=now() - relativedelta(hours=4),
                )
        flush_persons_and_events()

    def _assign_severities(self):
        self._create_issues_four_and_five()
        severities = {
            self.issue_id_one: ErrorTrackingIssue.Severity.CRITICAL,
            self.issue_id_two: ErrorTrackingIssue.Severity.LOW,
            self.issue_id_three: ErrorTrackingIssue.Severity.HIGH,
            self.issue_id_four: ErrorTrackingIssue.Severity.MEDIUM,
        }
        for issue_id, severity in severities.items():
            ErrorTrackingIssue.objects.filter(id=issue_id).update(severity=severity)
        sync_issues_to_clickhouse(issue_ids=list(severities), team_id=self.team.pk)

    def _write_tag_rows(self, *rows: _TagRow) -> None:
        # One insert per row, with merges stopped, keeps every row in its own part, as ClickHouse holds them before a
        # merge. One batched insert or a merge leaves only the newest row, which hides an older version.
        sync_execute(f"SYSTEM STOP MERGES {ERROR_TRACKING_ISSUE_TAGS_RAW_TABLE}")
        self.addCleanup(sync_execute, f"SYSTEM START MERGES {ERROR_TRACKING_ISSUE_TAGS_RAW_TABLE}")
        for row in rows:
            sync_execute(
                INSERT_ERROR_TRACKING_ISSUE_TAG,
                {
                    "team_id": self.team.pk,
                    "issue_id": row.issue_id,
                    "key": row.key,
                    "value": None if row.value is None else int(row.value),
                    "is_deleted": int(row.is_deleted),
                    "version": row.version,
                },
            )

    def _status_is_set_filter(self) -> PropertyGroupFilter:
        # Matches every issue, so it only forces the legacy shape.
        return PropertyGroupFilter(
            type=FilterLogicalOperator.AND_,
            values=[
                PropertyGroupFilterValue(
                    type=FilterLogicalOperator.AND_,
                    values=[ErrorTrackingIssueFilter(key="status", value=True, operator=PropertyOperator.IS_SET)],
                )
            ],
        )

    def _severity_is_set_filter(self) -> PropertyGroupFilter:
        return PropertyGroupFilter(
            type=FilterLogicalOperator.AND_,
            values=[
                PropertyGroupFilterValue(
                    type=FilterLogicalOperator.AND_,
                    values=[ErrorTrackingIssueFilter(key="severity", value=True, operator=PropertyOperator.IS_SET)],
                )
            ],
        )

    @parameterized.expand(
        [
            ("descending", "DESC", False),
            ("ascending", "ASC", False),
            ("descending_with_severity_filter", "DESC", True),
            ("ascending_with_severity_filter", "ASC", True),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_severity_ordering(self, _name: str, direction: str, with_severity_filter: bool):
        # A severity filter is an issue-level filter, so it drops the query onto the legacy shape.
        self._assign_severities()
        by_descending_severity = [
            self.issue_id_one,
            self.issue_id_three,
            self.issue_id_four,
            self.issue_id_two,
            self.issue_id_five,
        ]
        filter_group = None
        if with_severity_filter:
            filter_group = self._severity_is_set_filter()
            by_descending_severity = [i for i in by_descending_severity if i != self.issue_id_five]

        expected = by_descending_severity if direction == "DESC" else list(reversed(by_descending_severity))

        results = self._calculate(orderBy="severity", orderDirection=direction, filterGroup=filter_group)["results"]

        self.assertEqual([result["id"] for result in results], expected)

    @parameterized.expand(
        [
            ("severity", ["indexOf(['low', 'medium', 'high', 'critical'], severity)", "last_seen", "id"]),
            ("occurrences", ["occurrences", "last_seen", "id"]),
            ("users", ["users", "last_seen", "id"]),
            ("sessions", ["sessions", "last_seen", "id"]),
            ("first_seen", ["first_seen", "last_seen", "id"]),
            ("last_seen", ["last_seen", "id"]),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_ordering_is_total(self, order_by: str, expected_keys: list[str]):
        # Rows share sort values, and the paginator pages with LIMIT/OFFSET, so rows repeat and drop
        # between pages unless the tiebreakers make the order total in both shapes and directions.
        primary, *tiebreakers = expected_keys
        for legacy_shape in (False, True):
            for direction in ("DESC", "ASC"):
                builder = ErrorTrackingQueryBuilder(
                    query=ErrorTrackingQuery(
                        kind="ErrorTrackingQuery",
                        dateRange=DateRange(date_from="-7d"),
                        filterGroup=self._severity_is_set_filter() if legacy_shape else None,
                        orderBy=order_by,  # pyright: ignore[reportArgumentType]
                        orderDirection=direction,  # pyright: ignore[reportArgumentType]
                        volumeResolution=1,
                    ),
                    team=self.team,
                    date_from=datetime(2022, 1, 3, tzinfo=UTC),
                    date_to=datetime(2022, 1, 10, tzinfo=UTC),
                )
                self.assertEqual(builder._needs_legacy_shape(), legacy_shape)
                self.assertEqual(
                    [(order.expr.to_hogql(), order.order) for order in builder.build_query().order_by or []],
                    [(primary, direction), *((key, "DESC") for key in tiebreakers)],
                    f"legacy_shape={legacy_shape} direction={direction}",
                )

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_status(self):
        resolved_issue = ErrorTrackingIssue.objects.get(id=self.issue_id_one)
        resolved_issue.status = ErrorTrackingIssue.Status.RESOLVED
        resolved_issue.description = "Stale description"
        resolved_issue.severity = ErrorTrackingIssue.Severity.LOW
        resolved_issue.save(update_fields=["status", "description", "severity"])
        sync_issues_to_clickhouse(issue_ids=[self.issue_id_one], team_id=self.team.pk)

        clickhouse_results = self._calculate(status="resolved", issueId=self.issue_id_one)["results"]
        self.assertEqual([result["id"] for result in clickhouse_results], [self.issue_id_one])
        self.assertEqual(clickhouse_results[0]["status"], ErrorTrackingIssue.Status.RESOLVED)

        resolved_issue.status = ErrorTrackingIssue.Status.ACTIVE
        resolved_issue.severity = ErrorTrackingIssue.Severity.CRITICAL
        resolved_issue.name = "Updated TypeError"
        resolved_issue.description = None
        resolved_issue.state_updated_at = now()
        resolved_issue.save(update_fields=["status", "severity", "name", "description", "state_updated_at"])

        results = self._calculate(status="resolved")["results"]
        self.assertNotIn(self.issue_id_one, [result["id"] for result in results])

        results = self._calculate(status="active", issueId=self.issue_id_one)["results"]
        self.assertEqual([r["id"] for r in results], [self.issue_id_one])
        self.assertEqual(results[0]["status"], ErrorTrackingIssue.Status.ACTIVE)
        self.assertEqual(results[0]["severity"], ErrorTrackingIssue.Severity.CRITICAL)
        self.assertEqual(results[0]["name"], "Updated TypeError")
        self.assertIsNone(results[0]["description"])

        results = self._calculate()["results"]
        self.assertEqual([r["id"] for r in results], [self.issue_id_three, self.issue_id_two, self.issue_id_one])

        results = self._calculate(status="all")["results"]
        self.assertEqual([r["id"] for r in results], [self.issue_id_three, self.issue_id_two, self.issue_id_one])

    @time_machine.travel("2020-01-10T12:12:00", tick=False)
    def test_list_active_issue_impact_lists_newest_active_issues(self):
        from products.error_tracking.backend.facade import api

        self.team.test_account_filters = []
        self.team.save(update_fields=["test_account_filters"])
        resolved_issue = ErrorTrackingIssue.objects.get(id=self.issue_id_three)
        resolved_issue.status = ErrorTrackingIssue.Status.RESOLVED
        resolved_issue.save(update_fields=["status"])
        sync_issues_to_clickhouse(issue_ids=[self.issue_id_three], team_id=self.team.pk)

        impacts = api.list_active_issue_impact(team_id=self.team.pk, days=30, limit=10)

        self.assertEqual(
            [(str(impact.id), impact.users, impact.occurrences) for impact in impacts],
            [(self.issue_id_two, 1, 1), (self.issue_id_one, 2, 2)],
        )
        self.assertEqual(len(impacts[1].daily_occurrences), 30)
        self.assertEqual(sum(impacts[1].daily_occurrences), 2)
        self.assertEqual(impacts[1].last_seen, datetime(2020, 1, 10, 9, 11, tzinfo=UTC))

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_expired_postgres_state_uses_clickhouse_state(self):
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(
            status=ErrorTrackingIssue.Status.RESOLVED,
            state_updated_at=now() - timedelta(seconds=61),
        )

        active_response = self._calculate(status="active")
        self.assertIn(self.issue_id_one, [result["id"] for result in active_response["results"]])
        self.assertNotIn("error_tracking_recent_issue_state", active_response["hogql"])

        resolved_results = self._calculate(status="resolved")["results"]
        self.assertNotIn(self.issue_id_one, [result["id"] for result in resolved_results])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_recent_issue_state_is_scoped_to_team(self):
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(state_updated_at=now())
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        other_issue = ErrorTrackingIssue.objects.create(
            team=other_team,
            status=ErrorTrackingIssue.Status.RESOLVED,
            state_updated_at=now(),
        )

        with self.assertNumQueries(1):
            recent_states = load_recent_issue_states(self.team.pk)

        self.assertEqual(
            [state.issue_id for state in recent_states], [ErrorTrackingIssue.objects.get(id=self.issue_id_one).id]
        )
        self.assertNotIn(other_issue.id, [state.issue_id for state in recent_states])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_recent_issue_state_skips_overlay_when_bound_exceeded(self):
        ErrorTrackingIssue.objects.bulk_create(
            ErrorTrackingIssue(team=self.team, status=ErrorTrackingIssue.Status.RESOLVED, state_updated_at=now())
            for _ in range(MAX_RECENT_ISSUE_STATES)
        )
        self.assertEqual(len(load_recent_issue_states(self.team.pk)), MAX_RECENT_ISSUE_STATES)

        ErrorTrackingIssue.objects.create(
            team=self.team, status=ErrorTrackingIssue.Status.RESOLVED, state_updated_at=now()
        )
        with self.assertNumQueries(1):
            self.assertEqual(load_recent_issue_states(self.team.pk), [])

    @parameterized.expand(
        [
            ("within_window", 0, 1, 1),
            ("outside_window", 61, 0, 0),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_watermark_decides_whether_the_overlay_reads(
        self, _name, state_age_seconds, expected_queries, expected_states
    ):
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(
            state_updated_at=now() - timedelta(seconds=state_age_seconds)
        )
        runner = ErrorTrackingQueryRunner(
            team=self.team,
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(date_from="all"),
                orderBy="last_seen",  # pyright: ignore[reportArgumentType]
                volumeResolution=1,
            ),
        )
        runner.get_cache_payload()

        with self.assertNumQueries(expected_queries):
            self.assertEqual(len(runner.recent_issue_states()), expected_states)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_recent_issue_state_applies_to_more_than_fifty_fingerprints(self):
        for index in range(50):
            fingerprint = f"additional-fingerprint-{index}"
            ErrorTrackingIssueFingerprintV2.objects.create(
                team=self.team,
                issue_id=self.issue_id_one,
                fingerprint=fingerprint,
            )
            _create_event(
                distinct_id=self.distinct_id_one,
                event="$exception",
                team=self.team,
                properties={"$exception_issue_id": self.issue_id_one, "$exception_fingerprint": fingerprint},
            )
        sync_issues_to_clickhouse(issue_ids=[self.issue_id_one], team_id=self.team.pk)
        flush_persons_and_events()
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(
            status=ErrorTrackingIssue.Status.RESOLVED,
            state_updated_at=now(),
        )

        results = self._calculate(status="resolved", withAggregations=True)["results"]

        self.assertEqual([result["id"] for result in results], [self.issue_id_one])
        self.assertEqual(results[0]["aggregations"]["occurrences"], 52)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_overrides_aggregation(self):
        self.override_fingerprint(self.issue_three_fingerprint, self.issue_id_one)
        results = self._calculate(withAggregations=True, orderBy="occurrences")["results"]
        self.assertEqual(len(results), 2)

        # count is (2 x issue_one) + (1 x issue_three)
        self.assertEqual(results[0]["id"], self.issue_id_one)
        self.assertEqual(results[0]["aggregations"]["occurrences"], 3)

        self.assertEqual(results[1]["id"], self.issue_id_two)
        self.assertEqual(results[1]["aggregations"]["occurrences"], 1)

    def test_issue_id_uses_current_fingerprint_state(self):
        issue_id = "01936e80-f594-7a2e-8545-7bcb491aa61f"
        fingerprint = "event_without_issue_id"
        distinct_id = "event_without_issue_id_user"
        self.create_issue(issue_id, fingerprint)
        _create_event(
            distinct_id=distinct_id,
            event="$exception",
            team=self.team,
            properties={"$exception_fingerprint": fingerprint},
        )
        flush_persons_and_events()

        response = execute_hogql_query(
            "SELECT toString(issue_id), toString(issue_id_v2) FROM events WHERE distinct_id = {distinct_id}",
            team=self.team,
            placeholders={"distinct_id": ast.Constant(value=distinct_id)},
        )

        self.assertEqual(response.results, [(issue_id, issue_id)])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_user_assignee(self):
        issue_id = "e9ac529f-ac1c-4a96-bd3a-107034368d64"
        self.create_events_and_issue(
            issue_id=issue_id,
            fingerprint="assigned_issue_fingerprint",
            distinct_ids=[self.distinct_id_one],
        )
        flush_persons_and_events()
        ErrorTrackingIssueAssignment.objects.create(issue_id=issue_id, user=self.user, team=self.team)
        ErrorTrackingIssue.objects.filter(id=issue_id).update(state_updated_at=now())

        results = self._calculate(assignee={"type": "user", "id": self.user.pk})["results"]
        self.assertEqual([x["id"] for x in results], [issue_id])

        with time_machine.travel("2022-01-10T12:11:05", tick=False):
            sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=self.team.pk)
            ErrorTrackingIssue.objects.filter(id=issue_id).update(state_updated_at=now() - timedelta(seconds=61))
            results = self._calculate(assignee={"type": "user", "id": self.user.pk})["results"]
        self.assertEqual([x["id"] for x in results], [issue_id])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_role_assignee(self):
        issue_id = "e9ac529f-ac1c-4a96-bd3a-107034368d64"
        self.create_events_and_issue(
            issue_id=issue_id,
            fingerprint="assigned_issue_fingerprint",
            distinct_ids=[self.distinct_id_one],
        )
        flush_persons_and_events()
        role_id = create_role(organization_id=self.organization.id, name="Test Team")
        ErrorTrackingIssueAssignment.objects.create(issue_id=issue_id, role_id=role_id, team=self.team)
        ErrorTrackingIssue.objects.filter(id=issue_id).update(state_updated_at=now())

        results = self._calculate(assignee={"type": "role", "id": str(role_id)})["results"]
        self.assertEqual([x["id"] for x in results], [issue_id])

        with time_machine.travel("2022-01-10T12:11:05", tick=False):
            sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=self.team.pk)
            ErrorTrackingIssue.objects.filter(id=issue_id).update(state_updated_at=now() - timedelta(seconds=61))
            results = self._calculate(assignee={"type": "role", "id": str(role_id)})["results"]
        self.assertEqual([x["id"] for x in results], [issue_id])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_unassignment_clears_assignee(self):
        issue_id = "e9ac529f-ac1c-4a96-bd3a-107034368d64"
        self.create_events_and_issue(
            issue_id=issue_id, fingerprint="unassign_issue_fingerprint", distinct_ids=[self.distinct_id_one]
        )
        flush_persons_and_events()

        assignment = ErrorTrackingIssueAssignment.objects.create(issue_id=issue_id, user=self.user, team=self.team)
        with time_machine.travel("2022-01-10T12:11:01", tick=False):
            sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=self.team.pk)

        with time_machine.travel("2022-01-10T12:11:02", tick=False):
            assignment.delete()
            ErrorTrackingIssue.objects.filter(id=issue_id).update(state_updated_at=now())

            results = self._calculate()["results"]
            matching = [r for r in results if r["id"] == issue_id]
            self.assertEqual(len(matching), 1)
            self.assertIsNone(matching[0]["assignee"])

        with time_machine.travel("2022-01-10T12:11:03", tick=False):
            sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=self.team.pk)
            ErrorTrackingIssue.objects.filter(id=issue_id).update(state_updated_at=now() - timedelta(seconds=61))
            results = self._calculate()["results"]
        matching = [r for r in results if r["id"] == issue_id]
        self.assertEqual(len(matching), 1)
        self.assertIsNone(matching[0]["assignee"])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_issue_filters(self):
        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.AND_,
                        values=[
                            ErrorTrackingIssueFilter(
                                key="name", value=[self.issue_name_one], operator=PropertyOperator.EXACT
                            ),
                        ],
                    )
                ],
            )
        )["results"]
        self.assertEqual(len(results), 1)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_recent_issue_state_applies_before_issue_filters(self):
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(
            name="Updated TypeError",
            severity=ErrorTrackingIssue.Severity.CRITICAL,
            state_updated_at=now(),
        )

        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.AND_,
                        values=[
                            ErrorTrackingIssueFilter(
                                key="name", value=["Updated TypeError"], operator=PropertyOperator.EXACT
                            ),
                            ErrorTrackingIssueFilter(
                                key="severity",
                                value=ErrorTrackingIssue.Severity.CRITICAL,
                                operator=PropertyOperator.EXACT,
                            ),
                        ],
                    )
                ],
            )
        )["results"]

        self.assertEqual([result["id"] for result in results], [self.issue_id_one])

    @parameterized.expand(
        [
            (
                "name",
                ErrorTrackingIssueFilter(key="name", value=["Recent unmapped issue"], operator=PropertyOperator.EXACT),
            ),
            (
                "first_seen",
                ErrorTrackingIssueFilter(
                    key="first_seen", value="2022-01-10T00:00:00", operator=PropertyOperator.IS_DATE_AFTER
                ),
            ),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_recent_issue_state_keeps_legacy_events_without_fingerprint_state(self, _name, issue_filter):
        issue_id = "01936e80-f594-7a2e-8545-7bcb491aa620"
        ErrorTrackingIssue.objects.create(
            id=issue_id,
            team=self.team,
            status=ErrorTrackingIssue.Status.RESOLVED,
            severity=ErrorTrackingIssue.Severity.CRITICAL,
            name="Recent unmapped issue",
            state_updated_at=now(),
        )
        _create_event(
            distinct_id="unmapped-fingerprint-user",
            event="$exception",
            team=self.team,
            properties={
                "$exception_issue_id": issue_id,
                "$exception_fingerprint": "fingerprint_without_clickhouse_state",
            },
        )
        flush_persons_and_events()

        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.AND_,
                        values=[issue_filter],
                    )
                ],
            )
        )["results"]

        self.assertEqual([result["id"] for result in results], [issue_id])
        self.assertEqual(results[0]["severity"], ErrorTrackingIssue.Severity.CRITICAL)

    @parameterized.expand(
        [
            ("exact", PropertyOperator.EXACT, ErrorTrackingIssue.Severity.HIGH, (issue_id_one,)),
            ("is_set", PropertyOperator.IS_SET, True, (issue_id_one,)),
            ("is_not_set", PropertyOperator.IS_NOT_SET, True, (issue_id_two, issue_id_three)),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_issue_severity_filter(self, _name, operator, value, expected_ids):
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(severity=ErrorTrackingIssue.Severity.HIGH)
        sync_issues_to_clickhouse(issue_ids=[self.issue_id_one], team_id=self.team.pk)

        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.AND_,
                        values=[ErrorTrackingIssueFilter(key="severity", value=value, operator=operator)],
                    )
                ],
            )
        )["results"]

        self.assertEqual({result["id"] for result in results}, set(expected_ids))
        for result in results:
            expected_severity = ErrorTrackingIssue.Severity.HIGH if result["id"] == self.issue_id_one else None
            self.assertEqual(result["severity"], expected_severity)

    @parameterized.expand(
        [
            ("optimized_shape", False),
            ("legacy_shape", True),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_severity_field(self, _name: str, legacy_shape: bool):
        self._assign_severities()
        filter_group = self._status_is_set_filter() if legacy_shape else None

        builder = ErrorTrackingQueryBuilder(
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(date_from="all"),
                filterGroup=filter_group,
                orderBy="last_seen",
                severity=ErrorTrackingQueryIssueSeverity.HIGH,
                volumeResolution=1,
            ),
            team=self.team,
            date_from=datetime(2020, 1, 1, tzinfo=UTC),
            date_to=datetime(2022, 1, 10, tzinfo=UTC),
        )
        self.assertEqual(builder._needs_legacy_shape(), legacy_shape)

        by_field = {
            severity.value: {
                result["id"] for result in self._calculate(filterGroup=filter_group, severity=severity)["results"]
            }
            for severity in ErrorTrackingQueryIssueSeverity
        }

        self.assertEqual(
            by_field,
            {
                "low": {self.issue_id_two},
                "medium": {self.issue_id_four},
                "high": {self.issue_id_three},
                "critical": {self.issue_id_one},
            },
        )

    @parameterized.expand(
        [
            ("optimized_shape", False, {ISSUE_TAGS_FLAG, BLOCKS_CHECKOUT.enabled_flag}, True),
            ("legacy_shape", True, {ISSUE_TAGS_FLAG, BLOCKS_CHECKOUT.enabled_flag}, True),
            ("issue_tags_off", False, {BLOCKS_CHECKOUT.enabled_flag}, False),
            ("tag_off", False, {ISSUE_TAGS_FLAG}, False),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_issue_tag_filter(self, _name: str, legacy_shape: bool, enabled_flags: set[str], filter_applies: bool):
        self._create_issues_four_and_five()
        self._write_tag_rows(
            _TagRow(issue_id=self.issue_id_one, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_one, key=OTHER_TAG.key, value=True),
            _TagRow(issue_id=self.issue_id_two, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_two, key=BLOCKS_CHECKOUT.key, value=False, version=2),
            _TagRow(issue_id=self.issue_id_three, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_three, key=BLOCKS_CHECKOUT.key, value=None, version=2),
            _TagRow(issue_id=self.issue_id_three, key=OTHER_TAG.key, value=True),
            _TagRow(issue_id=self.issue_id_three, key=THIRD_TAG.key, value=True),
            _TagRow(issue_id=self.issue_id_two, key="retired_tag", value=True),
            _TagRow(issue_id=self.issue_id_four, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_four, key=OTHER_TAG.key, value=True),
            _TagRow(issue_id=self.issue_id_four, key=THIRD_TAG.key, value=True),
            _TagRow(issue_id=self.issue_id_five, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_five, key=BLOCKS_CHECKOUT.key, value=True, version=2, is_deleted=True),
            _TagRow(issue_id=self.issue_id_five, key=OTHER_TAG.key, value=True),
        )
        filter_group = self._status_is_set_filter() if legacy_shape else None
        filters: dict[str, dict[str, ErrorTrackingIssueTagFilter | ErrorTrackingIssueTagsFilter]] = {
            "legacy_applied": {"issueTag": ErrorTrackingIssueTagFilter(key=BLOCKS_CHECKOUT.key, applied=True)},
            "legacy_not_applied": {"issueTag": ErrorTrackingIssueTagFilter(key=BLOCKS_CHECKOUT.key, applied=False)},
            "has_all_and_not": {
                "issueTags": ErrorTrackingIssueTagsFilter(
                    has=[BLOCKS_CHECKOUT.key, OTHER_TAG.key, "retired_tag"], hasNot=[THIRD_TAG.key]
                )
            },
            "legacy_and_new": {
                "issueTag": ErrorTrackingIssueTagFilter(key=THIRD_TAG.key, applied=False),
                "issueTags": ErrorTrackingIssueTagsFilter(has=[BLOCKS_CHECKOUT.key, OTHER_TAG.key]),
            },
        }

        with (
            mock.patch.object(registry, "ISSUE_TAG_DEFINITIONS", (BLOCKS_CHECKOUT, OTHER_TAG, THIRD_TAG)),
            mock.patch.object(
                team_flags, "feature_enabled_or_false", side_effect=lambda flag, *_, **__: flag in enabled_flags
            ),
        ):
            by_filter = {
                name: {result["id"] for result in self._calculate(filterGroup=filter_group, **tag_filter)["results"]}
                for name, tag_filter in filters.items()
            }

        every_issue = {
            self.issue_id_one,
            self.issue_id_two,
            self.issue_id_three,
            self.issue_id_four,
            self.issue_id_five,
        }
        expected = {
            "legacy_applied": {self.issue_id_one, self.issue_id_four},
            "legacy_not_applied": {self.issue_id_two, self.issue_id_three, self.issue_id_five},
            "has_all_and_not": {self.issue_id_one},
            "legacy_and_new": {self.issue_id_one},
        }
        self.assertEqual(by_filter, expected if filter_applies else dict.fromkeys(expected, every_issue))

    @parameterized.expand([("issue_tags_on", True), ("issue_tags_off", False)])
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_results_carry_the_applied_tags_of_each_issue(self, _name: str, issue_tags_on: bool):
        self._write_tag_rows(
            _TagRow(issue_id=self.issue_id_one, key=OTHER_TAG.key, value=True),
            _TagRow(issue_id=self.issue_id_one, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_one, key="retired_tag", value=True),
            _TagRow(issue_id=self.issue_id_two, key=BLOCKS_CHECKOUT.key, value=True),
            _TagRow(issue_id=self.issue_id_two, key=BLOCKS_CHECKOUT.key, value=False, version=2),
        )

        with (
            mock.patch.object(registry, "ISSUE_TAG_DEFINITIONS", (BLOCKS_CHECKOUT, OTHER_TAG)),
            mock.patch.object(team_flags, "feature_enabled_or_false", return_value=issue_tags_on),
            # A default limit below the applied tag count fails the test if the tag read relies on the default.
            mock.patch("posthog.hogql.query.get_default_limit_for_context", return_value=1),
        ):
            results = self._calculate()["results"]

        def tag(definition: IssueTagDefinition) -> dict[str, object]:
            return {
                "key": definition.key,
                "label": definition.label,
                "description": definition.description,
                "color": definition.color,
                "source": None,
            }

        expected = {
            self.issue_id_one: [tag(BLOCKS_CHECKOUT), tag(OTHER_TAG)],
            self.issue_id_two: [],
            self.issue_id_three: [],
        }
        self.assertEqual(
            {result["id"]: result["tags"] for result in results},
            expected if issue_tags_on else dict.fromkeys(expected),
        )

    @parameterized.expand(
        [
            ("exact_single", "name", PropertyOperator.EXACT, ["TypeError"], "equals(e.issue_name, 'TypeError')"),
            (
                "exact_multiple",
                "name",
                PropertyOperator.EXACT,
                ["TypeError", "ReferenceError"],
                "in(e.issue_name, tuple('TypeError', 'ReferenceError'))",
            ),
            ("is_not_single", "name", PropertyOperator.IS_NOT, ["TypeError"], "notEquals(e.issue_name, 'TypeError')"),
            (
                "is_not_multiple",
                "name",
                PropertyOperator.IS_NOT,
                ["TypeError", "ReferenceError"],
                "notIn(e.issue_name, tuple('TypeError', 'ReferenceError'))",
            ),
            ("icontains", "name", PropertyOperator.ICONTAINS, "Type", "ilike(e.issue_name, '%Type%')"),
            (
                "not_icontains",
                "name",
                PropertyOperator.NOT_ICONTAINS,
                "Type",
                "notILike(e.issue_name, '%Type%')",
            ),
            ("starts_with", "name", PropertyOperator.STARTS_WITH, "Type", "ilike(e.issue_name, 'Type%')"),
            (
                "not_starts_with",
                "name",
                PropertyOperator.NOT_STARTS_WITH,
                "Type",
                "notILike(e.issue_name, 'Type%')",
            ),
            ("ends_with", "name", PropertyOperator.ENDS_WITH, "Error", "ilike(e.issue_name, '%Error')"),
            (
                "not_ends_with",
                "name",
                PropertyOperator.NOT_ENDS_WITH,
                "Error",
                "notILike(e.issue_name, '%Error')",
            ),
            ("is_set", "severity", PropertyOperator.IS_SET, True, "notEquals(e.issue_severity, NULL)"),
            ("is_not_set", "severity", PropertyOperator.IS_NOT_SET, True, "equals(e.issue_severity, NULL)"),
            (
                "description_key_alias",
                "issue_description",
                PropertyOperator.ICONTAINS,
                "boom",
                "ilike(e.issue_description, '%boom%')",
            ),
            (
                "first_seen_gt",
                "first_seen",
                PropertyOperator.GT,
                "2022-01-01",
                "in(e.issue_id, (SELECT issue_id FROM posthog.error_tracking_fingerprint_issue_state GROUP BY issue_id HAVING greater(min(first_seen), toDateTime('2022-01-01'))))",
            ),
            (
                "first_seen_gte",
                "first_seen",
                PropertyOperator.GTE,
                "2022-01-01",
                "in(e.issue_id, (SELECT issue_id FROM posthog.error_tracking_fingerprint_issue_state GROUP BY issue_id HAVING greaterOrEquals(min(first_seen), toDateTime('2022-01-01'))))",
            ),
            (
                "first_seen_lt",
                "first_seen",
                PropertyOperator.LT,
                "2022-01-01",
                "in(e.issue_id, (SELECT issue_id FROM posthog.error_tracking_fingerprint_issue_state GROUP BY issue_id HAVING less(min(first_seen), toDateTime('2022-01-01'))))",
            ),
            (
                "first_seen_lte",
                "first_seen",
                PropertyOperator.LTE,
                "2022-01-01",
                "in(e.issue_id, (SELECT issue_id FROM posthog.error_tracking_fingerprint_issue_state GROUP BY issue_id HAVING lessOrEquals(min(first_seen), toDateTime('2022-01-01'))))",
            ),
            (
                "first_seen_is_date_after",
                "first_seen",
                PropertyOperator.IS_DATE_AFTER,
                "2022-01-01",
                "in(e.issue_id, (SELECT issue_id FROM posthog.error_tracking_fingerprint_issue_state GROUP BY issue_id HAVING greater(min(first_seen), toDateTime('2022-01-01'))))",
            ),
            (
                "first_seen_is_date_before",
                "first_seen",
                PropertyOperator.IS_DATE_BEFORE,
                "2022-01-01",
                "in(e.issue_id, (SELECT issue_id FROM posthog.error_tracking_fingerprint_issue_state GROUP BY issue_id HAVING less(min(first_seen), toDateTime('2022-01-01'))))",
            ),
            (
                "first_seen_exact_single",
                "first_seen",
                PropertyOperator.EXACT,
                ["2022-01-01"],
                "equals(e.issue_first_seen, toDateTime('2022-01-01'))",
            ),
            (
                "first_seen_exact_multiple",
                "first_seen",
                PropertyOperator.EXACT,
                ["2022-01-01", "2022-01-02"],
                "in(e.issue_first_seen, tuple(toDateTime('2022-01-01'), toDateTime('2022-01-02')))",
            ),
            (
                "description_key",
                "description",
                PropertyOperator.ICONTAINS,
                "boom",
                "ilike(e.issue_description, '%boom%')",
            ),
            ("unsupported_operator", "name", PropertyOperator.REGEX, "Type.*", None),
            ("unsupported_key", "assignee", PropertyOperator.EXACT, ["1"], None),
            ("empty_value", "name", PropertyOperator.EXACT, [], None),
        ]
    )
    def test_issue_filter_operator_mapping(self, _name, key, operator, value, expected_hogql):
        builder = ErrorTrackingQueryBuilder(
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(date_from="-7d"),
                filterGroup=PropertyGroupFilter(
                    type=FilterLogicalOperator.AND_,
                    values=[
                        PropertyGroupFilterValue(
                            type=FilterLogicalOperator.AND_,
                            values=[ErrorTrackingIssueFilter(key=key, value=value, operator=operator)],
                        )
                    ],
                ),
                orderBy="last_seen",
                volumeResolution=1,
            ),
            team=self.team,
            date_from=datetime(2022, 1, 3, tzinfo=UTC),
            date_to=datetime(2022, 1, 10, tzinfo=UTC),
        )

        expr = builder._user_filter_expr()
        self.assertEqual(None if expr is None else expr.to_hogql(), expected_hogql)

    @parameterized.expand(
        [
            (
                "or_returns_union",
                FilterLogicalOperator.OR_,
                # issue_one (TypeError) and issue_two (ReferenceError) both match
                [True, True, False],
            ),
            (
                "and_returns_intersection",
                FilterLogicalOperator.AND_,
                # No issue has both names — AND yields empty
                [False, False, False],
            ),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_filter_group_operator(self, _name, operator: FilterLogicalOperator, expected_membership: list[bool]):
        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=operator,
                        values=[
                            ErrorTrackingIssueFilter(
                                key="name", value=[self.issue_name_one], operator=PropertyOperator.EXACT
                            ),
                            ErrorTrackingIssueFilter(
                                key="name", value=[self.issue_name_two], operator=PropertyOperator.EXACT
                            ),
                        ],
                    )
                ],
            )
        )["results"]
        result_ids = {r["id"] for r in results}
        expected_ids = {
            issue_id
            for issue_id, included in zip(
                [self.issue_id_one, self.issue_id_two, self.issue_id_three], expected_membership
            )
            if included
        }
        self.assertEqual(result_ids, expected_ids)

    @parameterized.expand(
        [
            ("optimized_shape", False),
            ("legacy_shape", True),
        ]
    )
    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_distinct_aggregations_are_capped_at_occurrences(self, _name: str, legacy_shape: bool):
        # `uniq` is approximate, so on a high-cardinality issue it can report
        # more users or sessions than there are occurrences. Both query shapes
        # must cap the estimate at the exact occurrence count.
        filter_group = None
        if legacy_shape:
            filter_group = PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.OR_,
                        values=[
                            EventPropertyFilter(key="$browser", value=["Firefox"], operator=PropertyOperator.EXACT),
                            ErrorTrackingIssueFilter(
                                key="name", value=[self.issue_name_one], operator=PropertyOperator.EXACT
                            ),
                        ],
                    )
                ],
            )

        builder = ErrorTrackingQueryBuilder(
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(date_from="-7d"),
                filterGroup=filter_group,
                orderBy="last_seen",
                volumeResolution=1,
                withAggregations=True,
            ),
            team=self.team,
            date_from=datetime(2022, 1, 3, tzinfo=UTC),
            date_to=datetime(2022, 1, 10, tzinfo=UTC),
        )
        self.assertEqual(builder._needs_legacy_shape(), legacy_shape)

        selected = {expr.alias: expr.expr for expr in builder.build_query().select if isinstance(expr, ast.Alias)}
        occurrences = selected["occurrences"].to_hogql()
        for alias in ("users", "sessions"):
            capped = selected[alias]
            assert isinstance(capped, ast.Call)
            self.assertEqual(capped.name, "least")
            self.assertEqual(capped.args[1].to_hogql(), occurrences)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_nested_filter_group_routes_issue_filters_to_issue_fields(self):
        filter_group = PropertyGroupFilter(
            type=FilterLogicalOperator.AND_,
            values=[
                PropertyGroupFilterValue(
                    type=FilterLogicalOperator.AND_,
                    values=[
                        PropertyGroupFilterValue(
                            type=FilterLogicalOperator.OR_,
                            values=[
                                EventPropertyFilter(key="$browser", value=["Firefox"], operator=PropertyOperator.EXACT),
                                EventPropertyFilter(key="$browser", value=["Chrome"], operator=PropertyOperator.EXACT),
                                ErrorTrackingIssueFilter(
                                    key="name", value=[self.issue_name_one], operator=PropertyOperator.EXACT
                                ),
                            ],
                        ),
                        EventPropertyFilter(
                            key="$exception_issue_id", value=[self.issue_id_one], operator=PropertyOperator.EXACT
                        ),
                    ],
                )
            ],
        )

        builder = ErrorTrackingQueryBuilder(
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(date_from="-7d"),
                filterGroup=filter_group,
                orderBy="last_seen",
                volumeResolution=1,
            ),
            team=self.team,
            date_from=datetime(2022, 1, 3, tzinfo=UTC),
            date_to=datetime(2022, 1, 10, tzinfo=UTC),
        )
        user_filter_expr = builder._user_filter_expr()
        assert user_filter_expr is not None
        user_filter_hogql = user_filter_expr.to_hogql()
        self.assertIn("e.issue_name", user_filter_hogql)
        self.assertNotIn("properties.name", user_filter_hogql)

        results = self._calculate(filterGroup=filter_group)["results"]
        self.assertEqual([r["id"] for r in results], [self.issue_id_one])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    def test_event_filter_group_operator(self):
        firefox_issue_id = "01936e80-aa51-746f-aec4-cdf16a5c5333"
        chrome_issue_id = "01936e80-aa51-746f-aec4-cdf16a5c5334"
        safari_issue_id = "01936e80-aa51-746f-aec4-cdf16a5c5335"
        self.create_events_and_issue(
            issue_id=firefox_issue_id,
            fingerprint="firefox_issue_fingerprint",
            distinct_ids=[self.distinct_id_one],
            additional_properties={"$browser": "Firefox"},
        )
        self.create_events_and_issue(
            issue_id=chrome_issue_id,
            fingerprint="chrome_issue_fingerprint",
            distinct_ids=[self.distinct_id_one],
            additional_properties={"$browser": "Chrome"},
        )
        self.create_events_and_issue(
            issue_id=safari_issue_id,
            fingerprint="safari_issue_fingerprint",
            distinct_ids=[self.distinct_id_one],
            additional_properties={"$browser": "Safari"},
        )
        flush_persons_and_events()

        browser_filters = [
            EventPropertyFilter(key="$browser", value=["Firefox"], operator=PropertyOperator.EXACT),
            EventPropertyFilter(key="$browser", value=["Chrome"], operator=PropertyOperator.EXACT),
        ]

        or_results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[PropertyGroupFilterValue(type=FilterLogicalOperator.OR_, values=browser_filters)],
            )
        )["results"]
        self.assertEqual({result["id"] for result in or_results}, {firefox_issue_id, chrome_issue_id})

        and_results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[PropertyGroupFilterValue(type=FilterLogicalOperator.AND_, values=browser_filters)],
            )
        )["results"]
        self.assertEqual([result["id"] for result in and_results], [])

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_person_id_filter(self):
        person = _create_person(
            team=self.team,
            properties={"email": "arthur@posthog.com"},
            is_identified=True,
        )
        issue_id = "684bd8ae-498f-4548-bc05-e621b5b5b9ab"
        self.create_events_and_issue(
            issue_id=issue_id,
            fingerprint="fingerprint_DatabaseNotFound1",
            distinct_ids=["arthur@posthog.com"],
            person_id=str(person.uuid),
        )
        self.create_events_and_issue(
            issue_id="684bd8ae-498f-4548-bc05-e621b5b5b9ac",
            fingerprint="fingerprint_DatabaseNotFound2",
            distinct_ids=["foo@bar.com"],
        )
        flush_persons_and_events()

        results = self._calculate(personId=str(person.uuid))["results"]

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], issue_id)

    @time_machine.travel("2022-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_group_key_filter(self):
        group_a_id = "org:acme"
        group_b_id = "org:widgets"
        project_1_id = "project:alpha"

        issue_id_group_a = "784bd8ae-498f-4548-bc05-e621b5b5b9a1"
        issue_id_group_b = "784bd8ae-498f-4548-bc05-e621b5b5b9a2"
        issue_id_project_1 = "784bd8ae-498f-4548-bc05-e621b5b5b9a3"

        self.create_events_and_issue(
            issue_id=issue_id_group_a,
            fingerprint="fingerprint_group_a",
            distinct_ids=[self.distinct_id_one],
            additional_properties={"$group_0": group_a_id},
        )
        self.create_events_and_issue(
            issue_id=issue_id_group_b,
            fingerprint="fingerprint_group_b",
            distinct_ids=[self.distinct_id_two],
            additional_properties={"$group_0": group_b_id},
        )
        self.create_events_and_issue(
            issue_id=issue_id_project_1,
            fingerprint="fingerprint_project_1",
            distinct_ids=[self.distinct_id_one],
            additional_properties={"$group_1": project_1_id},
        )
        flush_persons_and_events()

        results = self._calculate(groupKey=group_a_id, groupTypeIndex=0)["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], issue_id_group_a)

        results = self._calculate(groupKey=group_b_id, groupTypeIndex=0)["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], issue_id_group_b)

        results = self._calculate(groupKey=project_1_id, groupTypeIndex=1)["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], issue_id_project_1)

        results = self._calculate(groupKey="nonexistent", groupTypeIndex=0)["results"]
        self.assertEqual(len(results), 0)

    @time_machine.travel("2020-01-10T12:11:00", tick=False)
    @snapshot_clickhouse_queries
    def test_first_seen_filters(self):
        cutoff_time = now() - relativedelta(hours=2)

        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.AND_,
                        values=[
                            ErrorTrackingIssueFilter(
                                key="first_seen", value=cutoff_time.isoformat(), operator=PropertyOperator.GTE
                            ),
                        ],
                    )
                ],
            )
        )["results"]
        self.assertEqual(len(results), 2)
        self.assertEqual([r["id"] for r in results], [self.issue_id_three, self.issue_id_two])

        results = self._calculate(
            filterGroup=PropertyGroupFilter(
                type=FilterLogicalOperator.AND_,
                values=[
                    PropertyGroupFilterValue(
                        type=FilterLogicalOperator.AND_,
                        values=[
                            ErrorTrackingIssueFilter(
                                key="first_seen", value=cutoff_time.isoformat(), operator=PropertyOperator.LT
                            ),
                        ],
                    )
                ],
            )
        )["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual([r["id"] for r in results], [self.issue_id_one])

    @time_machine.travel("2020-01-12", tick=False)
    @snapshot_clickhouse_queries
    def test_volume_aggregation_simple(self):
        results = self._calculate(
            volumeResolution=3, dateRange=DateRange(date_from="2020-01-10", date_to="2020-01-11"), withAggregations=True
        )["results"]
        self.assertEqual(len(results), 3)

        ## Make sure resolution is correct
        for result in results:
            aggregations = result["aggregations"]
            self.assertEqual(len(aggregations["volumeRange"]), 3)

        ## Make sure occurrences are correct
        first_aggregations = results[0]["aggregations"]
        self.assertEqual(first_aggregations["volumeRange"], [0, 1, 0])

    @time_machine.travel("2020-01-12", tick=False)
    def test_volume_aggregation_counts_only(self):
        # Regression test: volumeResolution=0 (counts only) used to build
        # intDiv(..., 0) bin expressions and fail with an illegal division.
        results = self._calculate(
            volumeResolution=0, dateRange=DateRange(date_from="2020-01-10", date_to="2020-01-11"), withAggregations=True
        )["results"]
        self.assertEqual(len(results), 3)

        for result in results:
            aggregations = result["aggregations"]
            self.assertIsNone(aggregations["volumeRange"])
            self.assertEqual(aggregations["volume_buckets"], [])
            self.assertGreaterEqual(aggregations["occurrences"], 1)

    @time_machine.travel("2025-05-05", tick=False)
    @snapshot_clickhouse_queries
    def test_volume_aggregation_advanced(self):
        issue_id = "e9ac529f-ac1c-4a96-bd3a-102334368d64"
        issue_fingerprint = "fingerprint"
        self.create_issue(issue_id, issue_fingerprint)
        for ts in range(0, 24):
            event_properties = {
                "$exception_issue_id": issue_id,
                "$exception_fingerprint": issue_fingerprint,
                "$exception_list": [],
            }
            for distinct_id in range(0, 5):
                event_ts = now() - timedelta(hours=ts)
                _create_event(
                    distinct_id=f"{issue_id}_{ts}_{distinct_id}",
                    event="$exception",
                    team=self.team,
                    properties=event_properties,
                    timestamp=event_ts,
                )
        flush_persons_and_events()

        results = self._calculate(
            volumeResolution=4,
            issueId=issue_id,
            dateRange=DateRange(date_from="2025-05-04", date_to="2025-05-06"),
            withAggregations=True,
        )["results"]
        self.assertEqual(len(results), 1)

        ## Make sure resolution is correct
        for result in results:
            aggregations = result["aggregations"]
            self.assertEqual(len(aggregations["volumeRange"]), 4)

        ## Make sure occurrences are correct
        first_aggregations = results[0]["aggregations"]
        self.assertEqual(sum(first_aggregations["volumeRange"]), 24 * 5)
        # bins are left-closed [start, end), so events on an exact bin boundary land in the next bin
        self.assertEqual(first_aggregations["volumeRange"], [55, 60, 5, 0])

    @parameterized.expand(
        [
            ("malformed_issue_id", "issueId", "test-distinct-id"),
            ("malformed_person_id", "personId", "test-distinct-id"),
            ("too_many_search_tokens", "searchQuery", " ".join(["token"] * 101)),
        ]
    )
    def test_rejects_invalid_params(self, _name, field, value):
        with self.assertRaises(ValidationError):
            self._calculate(**{field: value})

    def test_canonicalizes_uuid_params(self):
        runner = ErrorTrackingQueryRunner(
            team=self.team,
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(),
                orderBy="last_seen",  # pyright: ignore[reportArgumentType]
                volumeResolution=1,
                issueId="01936E7FD7FF7314B2D47627981E34F0",
            ),
        )
        self.assertEqual(runner.query.issueId, "01936e7f-d7ff-7314-b2d4-7627981e34f0")

    def test_similar_issues_rejects_malformed_issue_id(self):
        with self.assertRaises(ValidationError):
            ErrorTrackingSimilarIssuesQueryRunner(
                team=self.team,
                query=ErrorTrackingSimilarIssuesQuery(
                    kind="ErrorTrackingSimilarIssuesQuery",
                    issueId="not-a-uuid",
                ),
            )

    def test_similar_issues_ignores_another_teams_fingerprint_row(self):
        ErrorTrackingIssue.objects.filter(id=self.issue_id_one).update(description="Own team issue")
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        other_issue = ErrorTrackingIssue.objects.create(team=other_team, description="Other team issue")
        # A higher version, so an unscoped DISTINCT ON would pick this row over the team's own.
        ErrorTrackingIssueFingerprintV2.objects.create(
            team=other_team,
            issue=other_issue,
            fingerprint=self.issue_one_fingerprint,
            version=99,
        )
        runner = ErrorTrackingSimilarIssuesQueryRunner(
            team=self.team,
            query=ErrorTrackingSimilarIssuesQuery(
                kind="ErrorTrackingSimilarIssuesQuery",
                issueId=self.issue_id_two,
            ),
        )

        similar_issues = runner.get_similar_issues(
            [
                SimilarFingerprint(
                    fingerprint=self.issue_one_fingerprint,
                    timestamp=now(),
                    distance=0.1,
                )
            ]
        )

        self.assertEqual([issue.id for issue in similar_issues], [self.issue_id_one])

    def test_requires_error_tracking_viewer_access(self):
        for runner_class in (
            ErrorTrackingQueryRunner,
            ErrorTrackingBreakdownsQueryRunner,
            ErrorTrackingFingerprintProjectionQueryRunner,
            ErrorTrackingIssueCorrelationQueryRunner,
            ErrorTrackingSimilarIssuesQueryRunner,
        ):
            self.assertTrue(issubclass(runner_class, ErrorTrackingQueryRunnerAccessMixin))

        create_access_control(team_id=self.team.id, resource="error_tracking", access_level="none")
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        runner = ErrorTrackingQueryRunner(
            team=self.team,
            query=ErrorTrackingQuery(
                kind="ErrorTrackingQuery",
                dateRange=DateRange(),
                orderBy="last_seen",
                volumeResolution=1,
            ),
        )

        with self.assertRaises(UserAccessControlError):
            runner.validate_query_runner_access(self.user)


class TestSeverityRanking(TestCase):
    def test_ranking_covers_every_severity_level(self):
        # A level the ranking omits gets rank 0 from `indexOf` and silently sorts as unset. The
        # model enum is what reaches the `severity` column, the schema enum is what the API offers.
        self.assertEqual(set(SEVERITY_RANKING), {severity.value for severity in ErrorTrackingQueryIssueSeverity})
        self.assertEqual(set(SEVERITY_RANKING), set(ErrorTrackingIssue.Severity.values))


class TestExtractEvent(TestCase):
    @parameterized.expand(
        [
            ("utc", ZoneInfo("UTC"), "2026-09-01T10:00:30.659000+00:00"),
            ("project_timezone", ZoneInfo("America/Denver"), "2026-09-01T10:00:30.659000-06:00"),
        ]
    )
    def test_timestamp_is_iso_8601(self, _name, tz, expected):
        event = extract_event(("uuid", "distinct_id", datetime(2026, 9, 1, 10, 0, 30, 659000, tzinfo=tz), "{}"))
        assert event is not None
        self.assertEqual(event["timestamp"], expected)


class TestSearchTokenizer(TestCase):
    test_cases = [
        (
            "This is a \"quoted string\" and this is 'another one' with some words",
            ["This", "is", "a", "quoted string", "and", "this", "is", "another one", "with", "some", "words"],
        ),
        (
            "Empty quotes: \"\" and '' should be preserved",
            ["Empty", "quotes:", "", "and", "", "should", "be", "preserved"],
        ),
        ("Nested \"quotes 'are' tricky\" to handle", ["Nested", "quotes 'are' tricky", "to", "handle"]),
        (
            "Unmatched quotes: \"open quote and 'partial quote",
            ["Unmatched", "quotes:", "open", "quote", "and", "partial", "quote"],
        ),
        ("Multiple     spaces      between words", ["Multiple", "spaces", "between", "words"]),
        (
            "Special characters: @#$% should be treated as words",
            ["Special", "characters:", "@#$%", "should", "be", "treated", "as", "words"],
        ),
        (
            "Single quotes at \"start\" and 'end' of string",
            ["Single", "quotes", "at", "start", "and", "end", "of", "string"],
        ),
        ('"Entire string is quoted"', ["Entire string is quoted"]),
        ('Escaped quotes: "He said "Hello" to me"', ["Escaped", "quotes:", "He said ", "Hello", "to", "me"]),
    ]

    def test_tokenizer(self):
        for case, output in self.test_cases:
            with self.subTest(case=case):
                tokens = search_tokenizer(case)
                self.assertEqual(tokens, output)
