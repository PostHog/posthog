import json
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from asgiref.sync import async_to_sync
from clickhouse_driver.errors import ServerException
from parameterized import parameterized

from posthog.schema import HogQLQueryResponse, InlineCohortCalculation

from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.errors import (
    ImpossibleASTError,
    QueryError,
    ResolutionError,
    ServerConfigurationQueryError,
    TransientQueryError,
)

from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.workload import Workload
from posthog.errors import wrap_clickhouse_query_error
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded

from products.data_catalog.backend.logic import definition_check
from products.data_catalog.backend.logic.definition_check import (
    CheckOutcome,
    DefinitionCheck,
    check_definitions,
    check_outcome,
)
from products.data_catalog.backend.tests.threads import on_test_thread
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin


class TestCheckOutcome(SimpleTestCase):
    @parameterized.expand(
        [
            ("unknown_table_in_hogql", QueryError("Unknown table `invented_signups`."), CheckOutcome.FAILED),
            ("internal_resolver_error", ResolutionError("Unable to resolve field"), CheckOutcome.FAILED),
            ("transient_hogql_error", TransientQueryError("Try again."), CheckOutcome.INCONCLUSIVE),
            ("server_configuration", ServerConfigurationQueryError("Invented setting."), CheckOutcome.INCONCLUSIVE),
            ("compiler_fault", ImpossibleASTError("Invented AST."), CheckOutcome.INCONCLUSIVE),
            (
                "type_mismatch_in_clickhouse",
                wrap_clickhouse_query_error(ServerException("DB::Exception: invented", code=53)),
                CheckOutcome.FAILED,
            ),
            (
                "clickhouse_timeout",
                wrap_clickhouse_query_error(ServerException("DB::Exception: invented", code=159)),
                CheckOutcome.SLOW,
            ),
            ("query_memory_limit", ClickHouseQueryMemoryLimitExceeded(), CheckOutcome.SLOW),
            (
                "result_past_the_byte_limit",
                wrap_clickhouse_query_error(ServerException("DB::Exception: invented", code=396)),
                CheckOutcome.SLOW,
            ),
            (
                "clickhouse_at_capacity",
                wrap_clickhouse_query_error(ServerException("DB::Exception: invented", code=202)),
                CheckOutcome.INCONCLUSIVE,
            ),
            (
                "clickhouse_internal_fault",
                wrap_clickhouse_query_error(ServerException("DB::Exception: invented", code=49)),
                CheckOutcome.INCONCLUSIVE,
            ),
            ("concurrency_limit", ConcurrencyLimitExceeded(), CheckOutcome.INCONCLUSIVE),
            ("connection_refused", ConnectionRefusedError(), CheckOutcome.INCONCLUSIVE),
        ]
    )
    def test_only_a_fault_of_the_definition_fails_the_check(
        self, _name: str, error: Exception, expected: CheckOutcome
    ) -> None:
        assert check_outcome(error) == expected


class TestCheckDefinitions(BaseTest):
    def _check(self, definitions: dict[str, str]) -> tuple[dict[str, DefinitionCheck], list[dict[str, Any]], int]:
        """The check of each definition, the queries that reached execution, and the number of heartbeats."""
        runs: list[dict[str, Any]] = []
        heartbeats: list[None] = []

        def run(**kwargs: Any) -> HogQLQueryResponse:
            runs.append(kwargs)
            return HogQLQueryResponse(results=[])

        with (
            patch.object(definition_check, "database_sync_to_async", on_test_thread),
            patch.object(definition_check, "execute_hogql_query", run),
        ):
            checks = async_to_sync(check_definitions)(
                team=self.team, definitions=definitions, heartbeat=lambda: heartbeats.append(None)
            )
        return checks, runs, len(heartbeats)

    def test_a_definition_that_names_a_missing_table_or_column_fails_and_does_not_run(self) -> None:
        checks, runs, _heartbeats = self._check(
            {
                "missing_table": "SELECT count() FROM invented_signups WHERE plan = 'team'",
                "missing_column": "SELECT count() FROM events WHERE invented_seats = '5'",
            }
        )

        assert checks == {
            "missing_table": DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryError"),
            "missing_column": DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryError"),
        }
        assert [run["query"].to_hogql() for run in runs] == []

    def test_a_definition_that_calls_a_model_passes_and_does_not_run(self) -> None:
        embedding = "embedText('annual plan', 'text-embedding-3-small-1536')"
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="plan_distances",
            query={"kind": "HogQLQuery", "query": f"SELECT cosineDistance({embedding}, [1.0]) AS distance FROM events"},
            columns={"distance": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "valid": True}},
        )
        for name, expression in (("plan_embedding", embedding), ("plan_size", "length(plan_embedding)")):
            DataWarehouseExpression.objects.for_team(self.team.id).create(
                team=self.team, table_name="events", field_name=name, expression=expression
            )
        definitions = {
            "decision_call": "SELECT jev(event, 'Is this a purchase?') AS purchase FROM events",
            "embedding_call": f"SELECT length({embedding}) AS size FROM events",
            "in_a_saved_view": "SELECT avg(distance) FROM plan_distances",
            "in_a_saved_expression": "SELECT sum(length(plan_embedding)) FROM events",
            "in_a_nested_saved_expression": "SELECT sum(plan_size) FROM events",
            "in_an_argument_that_resolution_drops": "SELECT getSurveyResponse(0, jev(event, 'Is this a purchase?')) FROM events",
        }

        checks, runs, _heartbeats = self._check(definitions)

        assert checks == {name: DefinitionCheck(outcome=CheckOutcome.PASSED) for name in definitions}
        assert [run["query"].to_hogql() for run in runs] == []

    def test_a_definition_with_a_query_tag_fails_before_any_runner_builds_a_query(self) -> None:
        tag = "<HogQLQuery query='select distinct person_id from events' />"
        selection = json.dumps(
            {
                "kind": "ActorsQuery",
                "source": {
                    "kind": "InsightActorsQuery",
                    "source": {"kind": "LifecycleQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}]},
                },
            }
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="tagged_people",
            query={"kind": "HogQLQuery", "query": f"SELECT person_id FROM ({tag})"},
            columns={"person_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
        )
        for name, expression in (
            ("tagged_total", f"({tag})"),
            ("tagged_twice", "tagged_total + 1"),
            ("tagged_view_size", "(SELECT count() FROM tagged_people)"),
        ):
            DataWarehouseExpression.objects.for_team(self.team.id).create(
                team=self.team, table_name="events", field_name=name, expression=expression
            )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="person_id",
            joining_table_name="tagged_people",
            joining_table_key="person_id",
            field_name="tagged_link",
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="raw_persons",
            source_table_key="id",
            joining_table_name="tagged_people",
            joining_table_key="person_id",
            field_name="tagged_person_link",
        )
        definitions = {
            "direct": f"SELECT count() FROM ({tag})",
            "in_a_saved_view": "SELECT count() FROM tagged_people",
            "in_a_saved_expression": "SELECT sum(tagged_total) FROM events",
            "in_a_nested_saved_expression": "SELECT sum(tagged_twice) FROM events",
            "in_a_view_that_a_saved_expression_reads": "SELECT sum(tagged_view_size) FROM events",
            "in_a_view_that_a_view_link_joins": "SELECT count(tagged_link.person_id) FROM events",
            "in_a_view_that_a_link_from_raw_persons_joins": "SELECT count(tagged_person_link.person_id) FROM raw_persons",
            "in_every_saved_expression_of_a_star": "SELECT count() FROM (SELECT * FROM events)",
            "in_a_saved_expression_of_a_columns_pattern": "SELECT count() FROM (SELECT *COLUMNS('tagged_.*') FROM events)",
            "an_insight_selection": f"SELECT count() FROM events WHERE matchesInsight('{selection}')",
        }

        with patch("posthog.hogql_queries.query_runner.get_query_runner") as get_query_runner:
            checks, runs, _heartbeats = self._check(definitions)

        assert checks == {
            name: DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryTag") for name in definitions
        }
        assert (runs, get_query_runner.called) == ([], False)

    @parameterized.expand(
        [
            ("high_limit", "SELECT event FROM events LIMIT 500", 10),
            ("no_limit", "SELECT event FROM events", 10),
            ("negative_limit", "SELECT event FROM events LIMIT -5", 10),
            ("low_limit_with_ties", "SELECT event FROM events ORDER BY event LIMIT 5 WITH TIES", 5),
            ("low_percentage", "SELECT event FROM events LIMIT 5 %", 5),
            ("high_percentage", "SELECT event FROM events LIMIT 50 %", 10),
        ]
    )
    def test_the_check_reads_at_most_ten_rows(self, _name: str, definition: str, expected: int) -> None:
        _checks, [run], _heartbeats = self._check({"draft": definition})

        query = run["query"]
        assert (query.limit.value, bool(query.limit_with_ties), bool(query.limit_percent)) == (expected, False, False)

    def test_the_check_caps_a_negative_limit_by(self) -> None:
        _checks, [run], _heartbeats = self._check(
            {"draft": "SELECT event, distinct_id FROM events LIMIT -2 BY event LIMIT 3"}
        )

        assert (run["query"].limit_by.n.value, run["query"].limit.value) == (10, 3)

    def test_the_check_runs_offline_with_the_time_limit_of_a_person_and_a_byte_limit(self) -> None:
        definitions = {"pro": "SELECT count() FROM events WHERE event = 'a'", "team": "SELECT count() FROM events"}
        self.team.modifiers = {"usePreaggregatedIntermediateResults": True, "inlineCohortCalculation": "always"}
        self.team.save(update_fields=["modifiers"])

        checks, runs, heartbeats = self._check(definitions)

        assert checks == {name: DefinitionCheck(outcome=CheckOutcome.PASSED) for name in definitions}
        run = runs[0]
        assert (
            run["workload"],
            run["team"],
            run["modifiers"].usePreaggregatedIntermediateResults,
            run["modifiers"].inlineCohortCalculation,
        ) == (Workload.OFFLINE, self.team, False, InlineCohortCalculation.OFF)
        assert (
            run["settings"].max_execution_time,
            run["settings"].timeout_overflow_mode,
            run["settings"].max_result_bytes,
            run["settings"].result_overflow_mode,
            run["settings"].read_overflow_mode,
        ) == (HogQLGlobalSettings().max_execution_time, "throw", definition_check._CHECK_RESULT_BYTES, "throw", "throw")
        assert None not in (
            run["settings"].max_bytes_to_read,
            run["settings"].max_memory_usage,
            run["settings"].max_threads,
        )
        assert heartbeats >= len(definitions)
