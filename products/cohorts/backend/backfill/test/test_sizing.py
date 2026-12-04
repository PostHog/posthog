from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import time_machine
from unittest import mock

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.clickhouse.client.connection import get_kwargs_for_client
from posthog.clickhouse.workload import Workload
from posthog.errors import InternalCHQueryError
from posthog.exceptions import ClickHouseQueryTimeOut

from products.cohorts.backend.backfill.flag_calls_table import FlagCallsTable
from products.cohorts.backend.backfill.sizing import (
    PersonSeedEstimateScanCapExceeded,
    estimate_behavioral_scan_events,
    estimate_person_seed_topic_bytes,
)


@override_settings(
    BEHAVIORAL_BACKFILL_PERSON_TOPIC_BYTES_BUDGET=10_000,
    BEHAVIORAL_BACKFILL_PERSON_SIZING_MAX_BYTES=20_000_000_000,
    BEHAVIORAL_BACKFILL_PERSON_SIZING_MAX_SECONDS=300,
)
class TestPersonBackfillSizing(SimpleTestCase):
    @mock.patch(
        "products.cohorts.backend.backfill.sizing.sync_execute",
        return_value=[(10,)],
    )
    def test_estimate_counts_both_worst_case_hash_vectors(self, sync_execute: mock.Mock) -> None:
        person_scan_since = datetime(2026, 5, 1, tzinfo=UTC)

        estimate = estimate_person_seed_topic_bytes(7, person_scan_since, 2)

        self.assertEqual(estimate.estimated_persons, 10)
        self.assertEqual(estimate.bytes_per_seed, 332)
        self.assertEqual(estimate.estimated_topic_bytes, 3_320)
        self.assertEqual(estimate.budget_bytes, 10_000)
        self.assertFalse(estimate.over_budget)
        self.assertEqual(
            estimate.as_preconditions(),
            {
                "person_seed_estimated_persons": 10,
                "person_seed_pinned_condition_count": 2,
                "person_seed_bytes_per_seed": 332,
                "person_seed_estimated_topic_bytes": 3_320,
                "person_seed_topic_bytes_budget": 10_000,
            },
        )
        # Deleted persons must not inflate the estimate, and the read has to be byte-bounded so the
        # gate throws instead of sizing a run off a partial scan. Neither is observable without CH.
        self.assertIn("is_deleted", sync_execute.call_args.args[0])
        self.assertEqual(
            sync_execute.call_args.args[1],
            {"team_id": 7, "person_scan_since": person_scan_since},
        )
        # Both caps come from settings, so an environment that raises them for one large team gets a
        # scan that can finish rather than a run that always refuses.
        self.assertEqual(
            sync_execute.call_args.kwargs["settings"],
            {
                "max_execution_time": 300,
                "max_bytes_to_read": 20_000_000_000,
                "read_overflow_mode": "throw",
                "optimize_aggregation_in_order": 1,
            },
        )
        self.assertEqual(sync_execute.call_args.kwargs["team_id"], 7)
        # A configured readonly user would take precedence over the offline host.
        self.assertEqual(sync_execute.call_args.kwargs["workload"], Workload.OFFLINE)
        self.assertNotIn("readonly", sync_execute.call_args.kwargs)

    @parameterized.expand(
        [
            ("too_many_rows", InternalCHQueryError("rows", code=158, code_name="too_many_rows")),
            ("too_many_bytes", InternalCHQueryError("bytes", code=307, code_name="too_many_bytes")),
            ("timeout", ClickHouseQueryTimeOut()),
        ]
    )
    def test_a_scan_that_hits_a_cap_refuses(self, _name: str, raised: Exception) -> None:
        # The callers turn this exception into a deterministic refusal. Any other exception is
        # retried, which pays for the whole scan again on the user-facing cluster.
        with mock.patch("products.cohorts.backend.backfill.sizing.sync_execute", side_effect=raised):
            with self.assertRaises(PersonSeedEstimateScanCapExceeded):
                estimate_person_seed_topic_bytes(7, datetime(2026, 5, 1, tzinfo=UTC), 2)

    def test_an_unrelated_clickhouse_error_propagates(self) -> None:
        raised = InternalCHQueryError("no such table", code=60, code_name="unknown_table")

        with mock.patch("products.cohorts.backend.backfill.sizing.sync_execute", side_effect=raised):
            with self.assertRaises(InternalCHQueryError):
                estimate_person_seed_topic_bytes(7, datetime(2026, 5, 1, tzinfo=UTC), 2)


class TestBehavioralScanEstimate(SimpleTestCase):
    @time_machine.travel(datetime(2026, 9, 29, 15, 30, tzinfo=UTC), tick=False)
    @mock.patch("products.cohorts.backend.backfill.sizing.sync_execute")
    def test_the_estimate_is_the_busiest_day_across_every_pinned_event(self, sync_execute: mock.Mock) -> None:
        # The largest single count falls on the other day.
        sync_execute.return_value = [
            (date(2026, 9, 27), "$pageview", 40),
            (date(2026, 9, 27), "signup", 5),
            (date(2026, 9, 28), "$pageview", 30),
            (date(2026, 9, 28), "signup", 30),
        ]

        estimate = estimate_behavioral_scan_events(
            7, ["$pageview", "signup"], flag_calls_table=FlagCallsTable.EVENTS, max_events_per_day=50
        )

        self.assertEqual(estimate.peak_day, date(2026, 9, 28))
        self.assertEqual(estimate.peak_day_events, 60)
        self.assertTrue(estimate.over_limit)
        self.assertEqual(estimate.largest_events(1), [("$pageview", 30)])
        # Seven complete UTC days, so today's partial day never reads as a quiet one.
        self.assertEqual(
            sync_execute.call_args.args[1],
            {
                "team_id": 7,
                "since": datetime(2026, 9, 22, tzinfo=UTC),
                "until": datetime(2026, 9, 29, tzinfo=UTC),
                "event_names": ["$pageview", "signup"],
            },
        )
        self.assertEqual(sync_execute.call_args.kwargs["workload"], Workload.OFFLINE)

    @mock.patch("products.cohorts.backend.backfill.sizing.sync_execute")
    def test_no_event_names_skip_the_query(self, sync_execute: mock.Mock) -> None:
        estimate = estimate_behavioral_scan_events(7, [], flag_calls_table=FlagCallsTable.EVENTS, max_events_per_day=50)

        sync_execute.assert_not_called()
        self.assertIsNone(estimate.peak_day)
        self.assertFalse(estimate.over_limit)

    @parameterized.expand(
        [
            ("events", FlagCallsTable.EVENTS, {"events": ["$feature_flag_called", "$pageview"]}),
            (
                "flag_evaluations",
                FlagCallsTable.FLAG_EVALUATIONS,
                {"events": ["$pageview"], "flag_evaluations": ["$feature_flag_called"]},
            ),
            (
                "flag_evaluations_json",
                FlagCallsTable.FLAG_EVALUATIONS_JSON,
                {"events": ["$pageview"], "flag_evaluations_json": ["$feature_flag_called"]},
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 9, 29, 15, 30, tzinfo=UTC), tick=False)
    def test_flag_calls_are_counted_from_the_table_the_run_scans(
        self, _name: str, flag_calls_table: FlagCallsTable, expected_reads: dict[str, list[str]]
    ) -> None:
        reads: dict[str, list[str]] = {}

        def execute(query: str, params: dict, **kwargs: object) -> list[tuple]:
            table = query.split("FROM ", 1)[1].split()[0]
            reads[table] = sorted(params.get("event_names", ["$feature_flag_called"]))
            if table != "events" or "$feature_flag_called" in params["event_names"]:
                return [(date(2026, 9, 28), "$feature_flag_called", 70)]
            return [(date(2026, 9, 28), "$pageview", 30)]

        with mock.patch("products.cohorts.backend.backfill.sizing.sync_execute", side_effect=execute):
            estimate = estimate_behavioral_scan_events(
                7, ["$pageview", "$feature_flag_called"], flag_calls_table=flag_calls_table, max_events_per_day=50
            )

        self.assertEqual(reads, expected_reads)
        self.assertEqual(estimate.peak_day_events_by_name["$feature_flag_called"], 70)


@override_settings(
    CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True,
    CLICKHOUSE_OFFLINE_CLUSTER_HOST="offline.example.com",
    CLICKHOUSE_EVENTS_OFFLINE_HOST="events-offline.example.com",
)
class TestSizingReadsTheClusterTheSeederScans(SimpleTestCase):
    @parameterized.expand(
        [
            ("person", lambda: estimate_person_seed_topic_bytes(7, datetime(2026, 5, 1, tzinfo=UTC), 2), 1),
            (
                "events_and_flag_evaluations",
                lambda: estimate_behavioral_scan_events(
                    7,
                    ["$pageview", "$feature_flag_called"],
                    flag_calls_table=FlagCallsTable.FLAG_EVALUATIONS,
                    max_events_per_day=50,
                ),
                2,
            ),
        ]
    )
    def test_a_project_on_the_new_events_table_is_sized_on_the_main_offline_cluster(
        self, _name: str, estimate: Callable[[], object], query_count: int
    ) -> None:
        hosts: list[str | None] = []

        def execute(query: str, params: dict, **kwargs: Any) -> list[tuple]:
            client_kwargs = get_kwargs_for_client(
                kwargs["workload"], team_id=kwargs["team_id"], readonly=kwargs.get("readonly", False)
            )
            hosts.append(client_kwargs.get("host"))
            return [(0,)] if "FROM person" in query else []

        with mock.patch("products.cohorts.backend.backfill.sizing.sync_execute", side_effect=execute):
            estimate()

        self.assertEqual(hosts, ["offline.example.com"] * query_count)
