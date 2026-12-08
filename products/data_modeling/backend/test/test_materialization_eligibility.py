from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized

from posthog.models import Team
from posthog.paging import PageRequest

from products.data_modeling.backend.facade.api import diagnose_materialization_eligibility, missing_saved_query_ids
from products.data_modeling.backend.facade.contracts import (
    RAW_TRINO_MATERIALIZE_REASON,
    ModeEligibilityStatus,
    ViewMaterializationEligibility,
)
from products.data_modeling.backend.logic import materialization_eligibility
from products.data_modeling.backend.logic.materialization_eligibility import (
    INCREMENTAL_CHECK_FAILED_UNCHECKED,
    NO_COLUMN_TYPES_UNCHECKED,
    NO_CONFIG_UNCHECKED,
    NO_DAG_NODE_UNCHECKED,
    QUERY_UNRESOLVED_UNCHECKED,
    STANDARD_CHECK_FAILED_UNCHECKED,
)
from products.data_modeling.backend.models.dag import DAG
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node, NodeType

DAILY_COUNTS = "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day"
DAILY_COUNTS_COLUMNS = {
    "day": {"hogql": "DateTimeDatabaseField", "clickhouse": "DateTime64(6, 'UTC')"},
    "c": {"hogql": "IntegerDatabaseField", "clickhouse": "UInt64"},
}
DAY_KEY = {"enabled": True, "incremental_key": "day", "unique_key": ["day"], "lookback_seconds": 0}
ELIGIBLE = ModeEligibilityStatus.ELIGIBLE
NOT_ELIGIBLE = ModeEligibilityStatus.NOT_ELIGIBLE
NOT_FULLY_CHECKED = ModeEligibilityStatus.NOT_FULLY_CHECKED
FIRST_PAGE = PageRequest(limit=50)


class TestDiagnoseMaterializationEligibility(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")

    def _view(
        self,
        name: str,
        query: dict,
        *,
        columns: dict | None = None,
        incremental_config: dict | None = None,
        with_node: bool = True,
        team=None,
    ) -> DataWarehouseSavedQuery:
        team = team or self.team
        view = DataWarehouseSavedQuery.objects.create(
            team=team, name=name, query=query, columns=columns or {}, incremental_config=incremental_config
        )
        if with_node:
            dag = self.dag if team == self.team else DAG.objects.create(team=team, name=f"posthog_{team.id}")
            Node.objects.create(team=team, dag=dag, name=name, saved_query=view, type=NodeType.VIEW)
        return view

    def _diagnose(self, *saved_query_ids) -> dict[str, ViewMaterializationEligibility]:
        page = diagnose_materialization_eligibility(self.team.pk, FIRST_PAGE, saved_query_ids)
        return {result.name: result for result in page.results}

    @parameterized.expand(
        [
            (
                "eligible_with_a_suggested_key",
                {"kind": "HogQLQuery", "query": DAILY_COUNTS},
                DAILY_COUNTS_COLUMNS,
                None,
                True,
                (ELIGIBLE, (), ()),
                (NOT_FULLY_CHECKED, (), (NO_CONFIG_UNCHECKED,)),
                "Set incremental key day and unique key day.",
            ),
            (
                "raw_trino_view_cannot_materialize_in_either_mode",
                {"kind": "HogQLQuery", "query": "SELECT 1", "executionTarget": "managed_trino", "sendRawQuery": True},
                {},
                None,
                True,
                (NOT_ELIGIBLE, (RAW_TRINO_MATERIALIZE_REASON,), ()),
                (NOT_ELIGIBLE, (RAW_TRINO_MATERIALIZE_REASON,), ()),
                "",
            ),
            (
                "stored_keys_blocked_by_a_limit",
                {"kind": "HogQLQuery", "query": f"{DAILY_COUNTS} LIMIT 10"},
                DAILY_COUNTS_COLUMNS,
                DAY_KEY,
                True,
                (ELIGIBLE, (), ()),
                (NOT_ELIGIBLE, ("LIMIT cannot be incremental",), ()),
                "Change the incremental key or unique key",
            ),
            (
                "unrun_view_without_a_node_is_not_fully_checked",
                {"kind": "HogQLQuery", "query": DAILY_COUNTS},
                {},
                DAY_KEY,
                False,
                (NOT_FULLY_CHECKED, (), (NO_DAG_NODE_UNCHECKED,)),
                (NOT_FULLY_CHECKED, (), (NO_DAG_NODE_UNCHECKED, NO_COLUMN_TYPES_UNCHECKED)),
                "Materialize the view to start incremental refresh",
            ),
            (
                "valid_stored_keys_without_a_node_are_not_fully_checked",
                {"kind": "HogQLQuery", "query": DAILY_COUNTS},
                DAILY_COUNTS_COLUMNS,
                DAY_KEY,
                False,
                (NOT_FULLY_CHECKED, (), (NO_DAG_NODE_UNCHECKED,)),
                (NOT_FULLY_CHECKED, (), (NO_DAG_NODE_UNCHECKED,)),
                "Materialize the view to start incremental refresh",
            ),
        ]
    )
    def test_reports_each_mode(
        self,
        _name: str,
        query: dict,
        columns: dict,
        incremental_config: dict | None,
        with_node: bool,
        standard: tuple,
        incremental: tuple,
        incremental_next_step: str,
    ) -> None:
        view = self._view("model", query, columns=columns, incremental_config=incremental_config, with_node=with_node)

        result = self._diagnose()["model"]

        for mode, (status, blockers, unchecked) in ((result.standard, standard), (result.incremental, incremental)):
            assert mode.status == status, mode
            for blocker in blockers:
                assert any(blocker in found for found in mode.blockers), mode.blockers
            assert mode.unchecked == unchecked
        assert incremental_next_step in result.incremental.next_step
        assert result.has_incremental_config == (incremental_config is not None)
        stored = DataWarehouseSavedQuery.objects.get(pk=view.pk)
        assert (stored.is_materialized, stored.incremental_config) == (view.is_materialized, incremental_config)

    def test_lists_only_live_views_of_the_team_and_reports_unknown_ids(self) -> None:
        kept = self._view("kept", {"kind": "HogQLQuery", "query": DAILY_COUNTS})
        self._view("other", {"kind": "HogQLQuery", "query": DAILY_COUNTS})
        deleted = self._view("deleted", {"kind": "HogQLQuery", "query": DAILY_COUNTS})
        deleted.deleted = True
        deleted.save()
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        foreign = self._view("foreign", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, team=other_team)
        unknown = uuid4()

        assert set(self._diagnose()) == {"kept", "other"}
        assert set(self._diagnose(kept.id, deleted.id, foreign.id, unknown)) == {"kept"}
        assert missing_saved_query_ids(self.team.pk, [kept.id, deleted.id, foreign.id, unknown]) == (
            deleted.id,
            foreign.id,
            unknown,
        )

    def test_a_page_builds_the_dag_graph_once(self) -> None:
        self._view("first", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)
        self._view("second", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)

        with patch.object(
            materialization_eligibility,
            "build_frequency_graph",
            wraps=materialization_eligibility.build_frequency_graph,
        ) as build:
            results = self._diagnose()

        assert build.call_count == 1
        assert {result.standard.status for result in results.values()} == {ELIGIBLE}

    def test_a_failing_graph_build_runs_and_is_reported_once_per_page(self) -> None:
        self._view("first", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)
        self._view("second", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)

        with (
            patch.object(
                materialization_eligibility, "build_frequency_graph", side_effect=RuntimeError("broken")
            ) as build,
            patch.object(materialization_eligibility, "capture_exception") as capture,
        ):
            results = self._diagnose()

        assert (build.call_count, capture.call_count) == (1, 1)
        assert {(result.standard.status, result.standard.unchecked) for result in results.values()} == {
            (NOT_FULLY_CHECKED, (STANDARD_CHECK_FAILED_UNCHECKED,))
        }

    @parameterized.expand(
        [("without_keys", None), ("with_keys_the_raw_query_cannot_check", {**DAY_KEY, "incremental_key": "missing"})]
    )
    def test_a_query_that_does_not_match_the_project_tables_is_not_fully_checked(
        self, _name: str, incremental_config: dict | None
    ) -> None:
        self._view(
            "orphan",
            {"kind": "HogQLQuery", "query": "SELECT * FROM no_such_table"},
            incremental_config=incremental_config,
        )

        incremental = self._diagnose()["orphan"].incremental

        assert (incremental.status, incremental.blockers, incremental.unchecked) == (
            NOT_FULLY_CHECKED,
            (),
            (QUERY_UNRESOLVED_UNCHECKED,),
        )

    def test_a_materialized_view_is_not_told_to_materialize(self) -> None:
        view = self._view("daily", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)
        view.is_materialized = True
        view.save()

        assert self._diagnose()["daily"].standard.next_step.startswith("It is materialized. It can refresh")

    def test_a_failing_schema_build_runs_and_is_reported_once_per_page(self) -> None:
        self._view("first", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)
        self._view("second", {"kind": "HogQLQuery", "query": DAILY_COUNTS}, columns=DAILY_COUNTS_COLUMNS)

        with (
            patch.object(
                materialization_eligibility, "definition_database", side_effect=RuntimeError("broken")
            ) as build,
            patch.object(materialization_eligibility, "capture_exception") as capture,
        ):
            results = self._diagnose()

        assert (build.call_count, capture.call_count) == (1, 1)
        assert {result.incremental.unchecked for result in results.values()} == {(INCREMENTAL_CHECK_FAILED_UNCHECKED,)}
