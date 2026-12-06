from datetime import UTC, datetime, timedelta
from uuid import UUID

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_modeling.backend.logic.incremental import (
    definition_fingerprint,
    get_incremental_config,
    set_incremental_state,
)
from products.data_modeling.backend.logic.unchanged_inputs import (
    DATE_PARSING_WARNING,
    MAX_SNAPSHOT_AGE,
    BuildReason,
    Ineligible,
    InputSnapshot,
    LastRun,
    capture_inputs,
    decide,
    set_skip_unchanged_builds,
    skip_candidate_node_ids,
)
from products.data_modeling.backend.models import DataModelingJob, DataModelingJobStatus
from products.data_modeling.backend.models.dag import DAG
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.edge import Edge
from products.data_modeling.backend.models.node import Node, NodeType
from products.data_modeling.backend.test.helpers import table_node
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

BUILT_AT = datetime(2026, 8, 1, 12, tzinfo=UTC)
ID_COLUMNS = {
    "id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "schema_valid": True},
    "distinct_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
}
FLAG = "products.data_modeling.backend.logic.unchanged_inputs.feature_enabled_or_false"


def _snapshot(
    definition: str = "d1", sources: dict[str, str] | None = None, captured_at: datetime = BUILT_AT
) -> InputSnapshot:
    return InputSnapshot(
        definition=definition,
        sources={"import:t1": "v1"} if sources is None else sources,
        captured_at=captured_at,
    )


def _last_run(*, completed: bool, snapshot: InputSnapshot | None) -> LastRun:
    return LastRun(job_id=UUID(int=1), completed=completed, snapshot=snapshot)


class TestDecide(SimpleTestCase):
    @parameterized.expand(
        [
            ("same_inputs", _snapshot(), _last_run(completed=True, snapshot=_snapshot()), None),
            (
                "ineligible",
                Ineligible(reason="reads events"),
                _last_run(completed=True, snapshot=_snapshot()),
                "ineligible",
            ),
            ("never_ran", _snapshot(), None, "no_previous_run"),
            (
                "last_run_failed",
                _snapshot(),
                _last_run(completed=False, snapshot=_snapshot()),
                "last_run_not_completed",
            ),
            ("last_run_recorded_nothing", _snapshot(), _last_run(completed=True, snapshot=None), "no_recorded_inputs"),
            (
                "query_compiles_differently",
                _snapshot(definition="d2"),
                _last_run(completed=True, snapshot=_snapshot()),
                "definition_changed",
            ),
            (
                "source_synced",
                _snapshot(sources={"import:t1": "v2"}),
                _last_run(completed=True, snapshot=_snapshot()),
                "source_changed",
            ),
            (
                "source_added",
                _snapshot(sources={"import:t1": "v1", "import:t2": "v1"}),
                _last_run(completed=True, snapshot=_snapshot()),
                "source_changed",
            ),
            (
                "source_removed",
                _snapshot(sources={}),
                _last_run(completed=True, snapshot=_snapshot()),
                "source_changed",
            ),
            (
                "at_the_age_limit",
                _snapshot(captured_at=BUILT_AT + MAX_SNAPSHOT_AGE),
                _last_run(completed=True, snapshot=_snapshot()),
                None,
            ),
            (
                "past_the_age_limit",
                _snapshot(captured_at=BUILT_AT + MAX_SNAPSHOT_AGE + timedelta(seconds=1)),
                _last_run(completed=True, snapshot=_snapshot()),
                "snapshot_too_old",
            ),
        ]
    )
    def test_builds_unless_the_last_completed_run_saw_the_same_inputs(
        self, _name: str, current: InputSnapshot | Ineligible, last_run: LastRun | None, expected: str | None
    ) -> None:
        verdict = decide(current=current, last_run=last_run)

        assert verdict.build_reason == (BuildReason(expected) if expected else None)
        assert verdict.skip is (expected is None)

    @parameterized.expand(
        [
            ("another_version", {"version": 2, "definition": "d1", "sources": {}, "captured_at": BUILT_AT.isoformat()}),
            ("not_a_snapshot", ["d1"]),
            ("bad_time", {"version": 1, "definition": "d1", "sources": {}, "captured_at": "yesterday"}),
        ]
    )
    def test_a_stored_value_it_cannot_read_counts_as_no_recorded_inputs(self, _name: str, stored: object) -> None:
        last_run = _last_run(completed=True, snapshot=InputSnapshot.from_stored(stored))

        assert decide(current=_snapshot(), last_run=last_run).build_reason == BuildReason.NO_RECORDED_INPUTS

    def test_a_stored_snapshot_reads_back_as_the_same_inputs(self) -> None:
        restored = InputSnapshot.from_stored(_snapshot().to_stored())

        assert decide(current=_snapshot(), last_run=_last_run(completed=True, snapshot=restored)).skip


class TestCaptureInputs(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key="fake", access_secret="fake"
        )
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="",
        )
        self.orders = self._table("orders_raw", synced=True)
        self.orders_schema = ExternalDataSchema.objects.get(table=self.orders)
        self._table("uploads_raw", synced=False)

    def _table(self, name: str, *, synced: bool) -> DataWarehouseTable:
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name=name,
            format="Parquet",
            credential=self.credential,
            url_pattern=f"https://example.com/{name}/*.parquet",
            columns=ID_COLUMNS,
            external_data_source=self.source if synced else None,
        )
        if synced:
            ExternalDataSchema.objects.create(
                name=name,
                team=self.team,
                source=self.source,
                table=table,
                last_synced_at=BUILT_AT,
                initial_sync_complete=True,
            )
        return table

    def _model(self, name: str, query: str, *, materialized: bool = True) -> DataWarehouseSavedQuery:
        table = (
            DataWarehouseTable.objects.create(
                team=self.team,
                name=name,
                format="Parquet",
                credential=self.credential,
                url_pattern=f"https://example.com/models/{name}/*.parquet",
                columns=ID_COLUMNS,
            )
            if materialized
            else None
        )
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": query},
            columns={"id": "Int64", "distinct_id": "String"},
            table=table,
            is_materialized=materialized,
        )

    def _capture(self, model: DataWarehouseSavedQuery) -> InputSnapshot | Ineligible:
        return capture_inputs(self.team, model, now=BUILT_AT)

    def _reason_to_build_after(
        self, model: DataWarehouseSavedQuery, built_with: InputSnapshot | Ineligible
    ) -> str | None:
        assert isinstance(built_with, InputSnapshot)
        reason = decide(
            current=self._capture(model), last_run=_last_run(completed=True, snapshot=built_with)
        ).build_reason
        return reason.value if reason else None

    def _finish_run(self, model: DataWarehouseSavedQuery, **fields: object) -> DataModelingJob:
        return DataModelingJob.objects.create(
            team=self.team, saved_query=model, status=DataModelingJobStatus.COMPLETED, **fields
        )

    @parameterized.expand(
        [
            ("posthog_table", "SELECT e.distinct_id AS distinct_id FROM events e", "reads events"),
            (
                "posthog_table_in_a_subquery",
                "SELECT id FROM orders_raw WHERE distinct_id IN (SELECT distinct_id FROM events)",
                "reads events",
            ),
            ("posthog_table_behind_a_view", "SELECT distinct_id FROM event_ids", "reads events"),
            (
                "posthog_table_behind_a_cte",
                "WITH seen AS (SELECT distinct_id FROM events) SELECT o.id FROM orders_raw o JOIN seen s ON s.distinct_id = o.distinct_id",
                "reads events",
            ),
            (
                "posthog_table_behind_a_nested_cte",
                "WITH seen AS (SELECT distinct_id FROM events), kept AS (SELECT distinct_id FROM seen) SELECT distinct_id FROM kept",
                "reads events",
            ),
            (
                "posthog_table_behind_a_join",
                "SELECT id, orders_raw.person.id AS person_id FROM orders_raw",
                "reads raw_persons",
            ),
            ("table_with_no_sync", "SELECT id FROM uploads_raw", "reads uploads_raw"),
            ("table_function", "SELECT number AS id FROM numbers(10)", "reads numbers"),
            ("clock", "SELECT id, now() AS built_at FROM orders_raw", "calls now64()"),
            ("clock_by_a_date_name", "SELECT id FROM orders_raw WHERE toDate('2026-01-01') < today()", "calls today()"),
            ("random_value", "SELECT id, rand() AS sample FROM orders_raw", "calls rand()"),
            ("query_that_does_not_compile", "SELECT missing_column FROM orders_raw", "does not compile"),
        ]
    )
    def test_a_model_the_check_cannot_vouch_for_always_builds(self, _name: str, query: str, reason: str) -> None:
        self._model("event_ids", "SELECT distinct_id FROM events", materialized=False)
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="orders_raw",
            source_table_key="distinct_id",
            joining_table_name="persons",
            joining_table_key="id",
            field_name="person",
        )

        captured = self._capture(self._model("report", query))

        assert isinstance(captured, Ineligible)
        assert reason in captured.reason

    def test_a_model_over_a_synced_import_builds_again_only_after_a_sync_publishes(self) -> None:
        model = self._model("report", "SELECT id, upper(distinct_id) AS distinct_id FROM orders_raw WHERE id > 10")
        built_with = self._capture(model)

        assert self._reason_to_build_after(model, built_with) is None

        self.orders_schema.last_synced_at = BUILT_AT + timedelta(hours=1)
        self.orders_schema.save()

        assert self._reason_to_build_after(model, built_with) == "source_changed"

    @parameterized.expand(
        [
            ("cte", "WITH recent AS (SELECT id FROM orders_raw WHERE id > 10) SELECT id FROM recent"),
            ("aliased_cte", "WITH recent AS (SELECT id FROM orders_raw) SELECT r.id FROM recent AS r"),
            (
                "cte_in_a_union",
                "WITH recent AS (SELECT id FROM orders_raw) SELECT id FROM recent UNION ALL SELECT id FROM recent",
            ),
        ]
    )
    def test_a_model_that_reads_an_import_through_a_cte_can_skip(self, _name: str, query: str) -> None:
        model = self._model("report", query)
        built_with = self._capture(model)

        assert isinstance(built_with, InputSnapshot), built_with
        assert list(built_with.sources) == [f"import:{self.orders.id}"]

    @parameterized.expand(
        [
            ("text_column", "SELECT id, toDateTime(distinct_id) AS seen_at FROM orders_raw", True),
            ("constant_with_no_year", "SELECT id FROM orders_raw WHERE toDateTime('12-25') IS NOT NULL", True),
            ("constant_with_a_year", "SELECT id FROM orders_raw WHERE toDateTime('25 Dec 2026') IS NOT NULL", False),
            ("no_date_parsing", "SELECT id FROM orders_raw", False),
        ]
    )
    def test_a_model_that_parses_dates_from_text_can_skip_and_carries_a_warning(
        self, _name: str, query: str, warns: bool
    ) -> None:
        captured = self._capture(self._model("report", query))

        assert isinstance(captured, InputSnapshot), captured
        assert captured.warnings == ((DATE_PARSING_WARNING,) if warns else ())

    def test_pointing_a_source_table_at_other_files_builds_the_model_again(self) -> None:
        model = self._model("report", "SELECT id FROM orders_raw")
        built_with = self._capture(model)

        self.orders.url_pattern = "https://example.com/orders_moved/*.parquet"
        self.orders.save()

        assert self._reason_to_build_after(model, built_with) == "definition_changed"

    def test_an_edit_to_a_view_the_model_reads_builds_it_again(self) -> None:
        view = self._model("recent_orders", "SELECT id, distinct_id FROM orders_raw WHERE id > 10", materialized=False)
        model = self._model("report", "SELECT id FROM recent_orders")
        built_with = self._capture(model)

        view.query = {"kind": "HogQLQuery", "query": "SELECT id, distinct_id FROM orders_raw WHERE id > 20"}
        view.save()

        assert self._reason_to_build_after(model, built_with) == "definition_changed"

    def test_a_model_over_another_model_builds_again_only_after_that_model_is_rebuilt(self) -> None:
        upstream = self._model("orders_clean", "SELECT id, distinct_id FROM orders_raw")
        self._finish_run(upstream, run_mode=DataModelingJob.RunMode.FULL_REFRESH)
        model = self._model("report", "SELECT id FROM orders_clean")
        built_with = self._capture(model)

        self._finish_run(upstream, run_mode=DataModelingJob.RunMode.UNCHANGED)

        assert self._reason_to_build_after(model, built_with) is None

        self._finish_run(upstream, run_mode=DataModelingJob.RunMode.FULL_REFRESH)

        assert self._reason_to_build_after(model, built_with) == "source_changed"

    def test_an_incremental_model_that_is_due_a_rebuild_builds(self) -> None:
        model = self._model("report", "SELECT id, distinct_id FROM orders_raw")
        model.incremental_config = {"enabled": True, "incremental_key": "id", "unique_key": ["id"]}
        model.save()

        due_a_rebuild = self._capture(model)

        assert isinstance(due_a_rebuild, Ineligible)
        assert "rebuilds the table (first run)" in due_a_rebuild.reason

        config = get_incremental_config(model)
        assert config is not None
        set_incremental_state(
            model, watermark=5, fingerprint=definition_fingerprint(model.query, config), mode="incremental"
        )

        assert isinstance(self._capture(model), InputSnapshot)

    def test_only_models_that_opt_in_and_read_imports_alone_are_checked(self) -> None:
        dag = DAG.objects.create(team=self.team, name="skip-candidates")
        import_table = table_node(self.team, dag, "orders_raw", {"origin": "warehouse"})
        events_table = table_node(self.team, dag, "events", {"origin": "posthog"})

        def model_node(name: str, source: Node, node_type: str = NodeType.MAT_VIEW, opts_in: bool = True) -> Node:
            node = Node.objects.create(
                team=self.team, dag=dag, saved_query=self._model(name, "SELECT 1"), type=node_type
            )
            Edge.objects.create(team=self.team, dag=dag, source=source, target=node)
            set_skip_unchanged_builds(node, opts_in)
            return node

        over_import = model_node("over_import", import_table)
        over_model_of_events = model_node("over_model_of_events", model_node("over_events", events_table))
        events_view = model_node("events_view", events_table, NodeType.VIEW)
        model_node("over_view_of_view_of_events", model_node("view_of_events_view", events_view, NodeType.VIEW))
        model_node("endpoint_over_import", import_table, NodeType.ENDPOINT)
        model_node("did_not_opt_in", import_table, opts_in=False)

        with patch(FLAG, return_value=True):
            assert sorted(skip_candidate_node_ids(self.team, dag.id)) == sorted(
                [str(over_import.id), str(over_model_of_events.id)]
            )
        with patch(FLAG, return_value=False):
            assert skip_candidate_node_ids(self.team, dag.id) == []
