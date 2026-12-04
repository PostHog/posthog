from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from asgiref.sync import async_to_sync, sync_to_async
from clickhouse_driver.errors import ServerException
from parameterized import parameterized

from posthog.schema import HogQLQueryResponse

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
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery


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


def _on_test_thread(function: Any, thread_sensitive: bool = False) -> Any:
    # The test's transaction is visible only on the test thread's database connection.
    return sync_to_async(function, thread_sensitive=True)


class TestCheckDefinitions(BaseTest):
    def test_a_definition_that_names_a_missing_table_or_column_fails_before_it_reaches_clickhouse(self) -> None:
        runs: list[dict[str, Any]] = []
        heartbeats: list[None] = []
        embedding = "embedText('annual plan', 'text-embedding-3-small-1536')"
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="plan_distances",
            query={"kind": "HogQLQuery", "query": f"SELECT cosineDistance({embedding}, [1.0]) AS distance FROM events"},
            columns={"distance": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "valid": True}},
        )

        def run(**kwargs: Any) -> HogQLQueryResponse:
            runs.append(kwargs)
            return HogQLQueryResponse(results=[])

        with (
            patch.object(definition_check, "database_sync_to_async", _on_test_thread),
            patch.object(definition_check, "execute_hogql_query", run),
        ):
            checks = async_to_sync(check_definitions)(
                team=self.team,
                definitions={
                    "missing_table": "SELECT count() FROM invented_signups WHERE plan = 'team'",
                    "missing_column": "SELECT count() FROM events WHERE invented_seats = '5'",
                    "high_limit": "SELECT count() FROM events WHERE properties.plan = 'pro' LIMIT 500",
                    "decision_call": "SELECT jev(event, 'Is this a purchase?') AS purchase FROM events",
                    "embedding_call": f"SELECT length({embedding}) AS size FROM events",
                    "embedding_call_in_a_view": "SELECT avg(distance) FROM plan_distances",
                    "ties": "SELECT event FROM events ORDER BY event LIMIT 5 WITH TIES",
                    "negative_limit": "SELECT distinct_id FROM events LIMIT -5",
                    "negative_limit_by": "SELECT event, distinct_id FROM events LIMIT -2 BY event LIMIT 3",
                },
                heartbeat=lambda: heartbeats.append(None),
            )

        assert checks == {
            "missing_table": DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryError"),
            "missing_column": DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryError"),
            "high_limit": DefinitionCheck(outcome=CheckOutcome.PASSED),
            "decision_call": DefinitionCheck(outcome=CheckOutcome.PASSED),
            "embedding_call": DefinitionCheck(outcome=CheckOutcome.PASSED),
            "embedding_call_in_a_view": DefinitionCheck(outcome=CheckOutcome.PASSED),
            "ties": DefinitionCheck(outcome=CheckOutcome.PASSED),
            "negative_limit": DefinitionCheck(outcome=CheckOutcome.PASSED),
            "negative_limit_by": DefinitionCheck(outcome=CheckOutcome.PASSED),
        }
        [sent] = [run for run in runs if "properties.plan" in run["query"].to_hogql()]
        [ties] = [run for run in runs if "ORDER BY" in run["query"].to_hogql()]
        assert (ties["query"].limit.value, ties["query"].limit_with_ties) == (5, None)
        [negative] = [run for run in runs if run["query"].to_hogql().startswith("SELECT distinct_id")]
        [negative_by] = [run for run in runs if run["query"].to_hogql().startswith("SELECT event, distinct_id")]
        assert (
            negative["query"].limit.value,
            negative_by["query"].limit_by.n.value,
            negative_by["query"].limit.value,
        ) == (
            10,
            10,
            3,
        )
        # The definitions that call a model, directly or through a view, do not run.
        assert len(runs) == 4
        assert (sent["query"].limit.value, sent["workload"], sent["team"]) == (10, Workload.OFFLINE, self.team)
        # The check runs with the time limit of a person's metric run, not a shorter one of its own.
        assert (
            sent["settings"].max_execution_time,
            sent["settings"].timeout_overflow_mode,
            sent["settings"].max_result_bytes,
            sent["settings"].result_overflow_mode,
        ) == (HogQLGlobalSettings().max_execution_time, "throw", definition_check._CHECK_RESULT_BYTES, "throw")
        assert len(heartbeats) == 10
