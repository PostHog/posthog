from concurrent.futures import CancelledError
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQueryResponse

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.multi_query import ExecutionGroup, SharingQuery
from posthog.hogql.multi_query_execution import (
    NO_SHARING_RULE_REASON,
    SHARED_EXECUTION_FAILED_REASON,
    FallbackOutcome,
    MultiQueryExecutor,
    SeparateOutcome,
    SharedOutcome,
)
from posthog.hogql.parser import parse_select
from posthog.hogql.query import HogQLQueryExecutor

POSTHOG_AI_ROW_CAP = 500
COLUMNS = ["a", "b", "c", "d"]
TYPES = [(column, "UInt64") for column in COLUMNS]


BATCH_NOW = datetime(2026, 3, 30, 10, 0, 0, 123456, tzinfo=UTC)


class TestMultiQueryExecutorPrepare(SimpleTestCase):
    def executor(self, where: str, timezone: str | None) -> Mock:
        executor = Mock(spec=HogQLQueryExecutor)
        executor.query_type = "HogQLQuery"
        executor.connection_id = None
        executor.send_raw_query = False
        executor.query = parse_select(f"SELECT count() FROM events WHERE {where}")
        executor.prepare_for_sharing.side_effect = lambda *, query_id, scope_key: SharingQuery(
            query_id=query_id,
            query=parse_select(f"SELECT count() FROM events WHERE {where}"),
            context_key=scope_key,
            sharing_enabled=True,
            timezone=timezone,
        )
        return executor

    @parameterized.expand(
        [
            (
                "days",
                "timestamp >= now() - INTERVAL 30 DAY",
                "UTC",
                datetime(2026, 2, 28, 10, 0, 0, 123456, tzinfo=UTC),
            ),
            ("call_form", "timestamp >= minus(now(), toIntervalDay(30))", "UTC", BATCH_NOW - timedelta(days=30)),
            ("bare_now", "timestamp < now()", "UTC", BATCH_NOW),
            ("interval_first", "timestamp >= plus(toIntervalHour(-6), now())", "UTC", BATCH_NOW - timedelta(hours=6)),
            (
                "chained",
                "timestamp >= now() - INTERVAL 1 WEEK - INTERVAL 90 MINUTE + INTERVAL 30 SECOND",
                "UTC",
                BATCH_NOW - timedelta(weeks=1, minutes=90, seconds=-30),
            ),
            # 12:00 CEST minus two days keeps 12:00 on the wall clock, which is 12:00 CET across the DST change.
            (
                "days_across_dst",
                "timestamp >= now() - INTERVAL 2 DAY",
                "Europe/Berlin",
                datetime(2026, 3, 28, 11, 0, 0, 123456, tzinfo=UTC),
            ),
            (
                "hours_across_dst",
                "timestamp >= now() - INTERVAL 48 HOUR",
                "Europe/Berlin",
                BATCH_NOW - timedelta(hours=48),
            ),
        ]
    )
    def test_relative_bounds_share_at_the_batch_instant(
        self, _name: str, where: str, timezone: str, expected: datetime
    ) -> None:
        multi_query = MultiQueryExecutor(now=BATCH_NOW)
        executor = self.executor(where, timezone)

        prepared = [multi_query.prepare(executor, query_id=query_id, scope_key="request") for query_id in ("a", "b")]

        assert all(isinstance(query, SharingQuery) for query in prepared)
        [group] = multi_query.plan(cast(list[SharingQuery], prepared)).groups
        self.assertEqual(group.query_ids, ("a", "b"))
        assert isinstance(group.query, ast.SelectQuery) and isinstance(group.query.where, ast.CompareOperation)
        self.assertEqual(group.query.where.right, ast.Constant(value=expected))
        self.assertEqual(executor.query, parse_select(f"SELECT count() FROM events WHERE {where}"))

    @parameterized.expand(
        [
            ("today", "timestamp >= today()", "UTC", BATCH_NOW),
            ("yesterday", "timestamp >= yesterday()", "UTC", BATCH_NOW),
            ("month", "timestamp >= now() - INTERVAL 1 MONTH", "UTC", BATCH_NOW),
            ("quarter", "timestamp >= now() - INTERVAL 1 QUARTER", "UTC", BATCH_NOW),
            ("explicit_timezone", "timestamp >= now('UTC') - INTERVAL 1 DAY", "UTC", BATCH_NOW),
            ("non_constant_interval", "timestamp >= now() - toIntervalDay(toInt('1'))", "UTC", BATCH_NOW),
            ("unknown_timezone", "timestamp >= now() - INTERVAL 1 DAY", None, BATCH_NOW),
            # 02:30 on 2026-03-29 does not exist in Berlin, and 02:30 on 2026-10-25 happens twice.
            (
                "lands_in_dst_gap",
                "timestamp >= now() - INTERVAL 1 DAY",
                "Europe/Berlin",
                datetime(2026, 3, 30, 0, 30, tzinfo=UTC),
            ),
            (
                "lands_in_dst_overlap",
                "timestamp >= now() - INTERVAL 1 DAY",
                "Europe/Berlin",
                datetime(2026, 10, 26, 1, 30, tzinfo=UTC),
            ),
            ("now_in_dst_overlap", "timestamp < now()", "Europe/Berlin", datetime(2026, 10, 25, 0, 30, tzinfo=UTC)),
        ]
    )
    def test_relative_bounds_that_cannot_be_folded_exactly_run_separately(
        self, _name: str, where: str, timezone: str | None, now: datetime
    ) -> None:
        outcome = MultiQueryExecutor(now=now).prepare(self.executor(where, timezone), query_id="a", scope_key="request")

        self.assertEqual(outcome, SeparateOutcome(query_id="a", reason=NO_SHARING_RULE_REASON))


class TestMultiQueryExecutorExecuteGroup(SimpleTestCase):
    def group(self, multi_query: MultiQueryExecutor) -> ExecutionGroup:
        queries = [
            SharingQuery(
                query_id=query_id,
                query=parse_select("SELECT count() AS n FROM events"),
                context_key="request",
                sharing_enabled=True,
            )
            for query_id in ("first", "second")
        ]
        [group] = multi_query.plan(queries).groups
        return group

    def executor(self) -> Mock:
        executor = Mock(spec=HogQLQueryExecutor)
        executor.team = Mock()
        executor.context = Mock()
        executor.query_modifiers = None
        executor.clickhouse_settings = None
        executor.limit_context = LimitContext.POSTHOG_AI
        return executor

    def execute_group(self, multi_query: MultiQueryExecutor, shared: Mock) -> dict[str, Any]:
        with patch("posthog.hogql.multi_query_execution._CancellableExecutor", return_value=shared):
            return multi_query.execute_group(self.executor(), self.group(multi_query))

    @parameterized.expand(
        [
            ("complete", {}, True),
            ("has_more", {"hasMore": True}, False),
            ("error", {"error": "Query failed"}, False),
            ("at_row_cap", {"results": [(7, 7, 7, 7)] * POSTHOG_AI_ROW_CAP}, False),
        ]
    )
    def test_shares_only_complete_results(self, _name: str, overrides: dict[str, Any], shared_ok: bool) -> None:
        shared = Mock()
        shared.execute.return_value = HogQLQueryResponse(
            **{"results": [(7, 7, 7, 7)], "columns": COLUMNS, "types": TYPES, **overrides}
        )

        outcomes = self.execute_group(MultiQueryExecutor(), shared)

        self.assertEqual(set(outcomes), {"first", "second"})
        if shared_ok:
            for outcome in outcomes.values():
                assert isinstance(outcome, SharedOutcome)
                self.assertEqual(outcome.response.results, [(7,)])
        else:
            self.assertEqual(
                outcomes,
                {
                    query_id: FallbackOutcome(
                        query_id=query_id, rule="count_fusion", reason=SHARED_EXECUTION_FAILED_REASON
                    )
                    for query_id in ("first", "second")
                },
            )

    @parameterized.expand([("before_run", True), ("during_run", False)])
    def test_cancellation_raises_instead_of_falling_back(self, _name: str, cancel_before: bool) -> None:
        multi_query = MultiQueryExecutor()
        shared = Mock()
        shared.execute.return_value = HogQLQueryResponse(results=[(7, 7, 7, 7)], columns=COLUMNS, types=TYPES)
        if cancel_before:
            multi_query.cancelled.set()
        else:
            shared.execute.side_effect = CancelledError()

        with self.assertRaises(CancelledError):
            self.execute_group(multi_query, shared)
