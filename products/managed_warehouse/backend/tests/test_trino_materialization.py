import re
import datetime as dt
from typing import Any
from uuid import UUID, uuid4

from posthog.test.base import BaseTest
from unittest.mock import ANY, MagicMock, patch

from parameterized import parameterized

from posthog.schema import HogQLQuery

from posthog.hogql.database.trino_locator import TrinoModelLocatorKey
from posthog.hogql.parser import parse_select

from posthog.models import Team

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_modeling.backend.facade.system_tables import DATA_MODELING_ALLOWED_SYSTEM_TABLES
from products.managed_warehouse.backend.facade.client import execute_trino_shadow_materialization
from products.managed_warehouse.backend.facade.contracts import (
    DuckLakeTableResult,
    ManagedWarehouseTableNames,
    ManagedWarehouseTeamMembership,
    StoredColumnType,
    TrinoCompiledQuery,
    TrinoExpansionMode,
    TrinoIncrementalWrite,
)
from products.managed_warehouse.backend.models import (
    ManagedWarehouseViewTranslationJob,
    ManagedWarehouseViewTranslationResult,
)
from products.managed_warehouse.backend.table_binding import build_trino_table_locators
from products.managed_warehouse.backend.trino_execution import TrinoQueryControl
from products.managed_warehouse.backend.trino_materialization import (
    DuplicateUniqueKeyError,
    execute_trino_shadow_materialization as execute_trino_model_statements,
)
from products.managed_warehouse.backend.view_translation_status import source_query_hash
from products.warehouse_sources.backend.facade.models import DataWarehouseTable


class TestTrinoShadowMaterialization(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.saved_query_id = UUID("12345678-1234-5678-1234-567812345678")
        self.query: dict[str, object] = {
            "kind": "HogQLQuery",
            "query": "SELECT name FROM orders WHERE name = 'example'",
        }
        self.compiled = TrinoCompiledQuery(
            sql='SELECT name FROM "org_catalog"."imports"."orders" WHERE name = %(name)s',
            values={"name": "example' OR 1=1 --"},
        )
        self.connection = MagicMock(catalog='org_"catalog')
        self.cursor = self.connection.cursor.return_value
        self.cursor.rowcount = 12

    def execute(self, *, team_id: int | None = None, organization_id: str | None = None) -> DuckLakeTableResult:
        return execute_trino_shadow_materialization(
            organization_id=organization_id or str(self.organization.pk),
            team_id=team_id or self.team.pk,
            saved_query_id=self.saved_query_id,
            source_query=self.query,
        )

    @parameterized.expand([(False,), (True,)])
    def test_compiles_and_executes_without_saved_translation(self, fail_write: bool) -> None:
        if fail_write:
            self.cursor.fetchall.side_effect = [[], [], RuntimeError("Trino write failed")]
        with (
            patch(
                "products.managed_warehouse.backend.trino_materialization.compile_hogql_to_trino_sql",
                return_value=self.compiled,
            ) as compile_query,
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            connect.return_value.__enter__.return_value = self.connection
            if fail_write:
                with self.assertRaisesRegex(RuntimeError, "Trino write failed"):
                    self.execute()
            else:
                result = self.execute()
                assert result.row_count == 12
                assert result.schema_name == f"posthog_data_modeling_team_{self.team.pk}"
                assert result.table_name == f"model_{self.saved_query_id.hex}"

        compile_query.assert_called_once_with(
            self.team.pk,
            HogQLQuery.model_validate({**self.query, "values": {"incremental_window_start": None}}),
            team=self.team,
            bypass_warehouse_access_control=True,
            allowed_system_tables=DATA_MODELING_ALLOWED_SYSTEM_TABLES,
            expansion_mode=TrinoExpansionMode.DJANGO,
            select_transform=ANY,
            preserve_clickhouse_output_names=True,
            target=None,
        )
        connect.assert_called_once_with(
            str(self.organization.pk),
            principal=f"posthog:trino-materialization:team:{self.team.pk}:view:{self.saved_query_id}",
            source="posthog-materialization",
        )
        assert self.cursor.execute.call_args_list[0].args == (
            f'CREATE SCHEMA IF NOT EXISTS "org_""catalog"."posthog_data_modeling_team_{self.team.pk}"',
        )
        assert self.cursor.execute.call_args_list[2].args == (
            f'CREATE OR REPLACE TABLE "org_""catalog"."posthog_data_modeling_team_{self.team.pk}"."model_{self.saved_query_id.hex}" '
            'AS SELECT name FROM "org_catalog"."imports"."orders" WHERE name = ?',
            ["example' OR 1=1 --"],
        )
        self.cursor.close.assert_called_once()
        connect.return_value.__exit__.assert_called_once()

    def test_recompiles_each_run_from_current_definition(self) -> None:
        self.query = {
            "kind": "HogQLQuery",
            "query": "SELECT event FROM events WHERE event = {event}",
            "values": {"event": "signup"},
        }
        job = ManagedWarehouseViewTranslationJob.objects.create(organization=self.organization)
        ManagedWarehouseViewTranslationResult.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            job=job,
            saved_query_id=self.saved_query_id,
            saved_query_name="events_model",
            source_query_hash=source_query_hash(self.query),
            status=ManagedWarehouseViewTranslationResult.Status.COMPILED,
            trino_sql="SELECT 0",
        )
        membership = ManagedWarehouseTeamMembership(
            team_id=self.team.pk,
            organization_id=str(self.organization.pk),
            schema_name="production",
            enabled=True,
            backfill_enabled=True,
            table_names=ManagedWarehouseTableNames(
                events_table="events_current", persons_table="persons_current", data_imports_schema="imports"
            ),
            earliest_event_date=None,
        )
        with (
            patch("products.managed_warehouse.backend.cp_teams.list_org_teams", return_value=[]),
            patch(
                "products.managed_warehouse.backend.trino_compiler.get_ready_trino_catalog_name",
                return_value="org_catalog",
            ),
            patch(
                "products.managed_warehouse.backend.trino_compiler.get_org_team_membership",
                return_value=membership,
            ),
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            connect.return_value.__enter__.return_value = self.connection
            self.execute()
            self.query = {
                "kind": "HogQLQuery",
                "query": "SELECT event FROM events WHERE event = {event} LIMIT 75000",
                "values": {"event": "purchase"},
            }
            self.execute()

        writes = [
            call.args[0] for call in self.cursor.execute.call_args_list if call.args[0].startswith("CREATE OR REPLACE")
        ]
        assert len(writes) == 2
        for sql in writes:
            assert 'FROM "org_catalog"."posthog"."events_current"' in sql
            assert "SELECT 0" not in sql
        assert "LIMIT" not in writes[0]
        assert "= 'signup')" in writes[0]
        assert writes[1].endswith("LIMIT 75000")
        assert "= 'purchase')" in writes[1]

    @parameterized.expand(
        [
            (
                "full_build",
                "SELECT event, count(), max(timestamp) AS ts FROM events GROUP BY event",
                None,
                ("count()",),
            ),
            (
                "merge_stage",
                "SELECT event, count(), max(timestamp) AS ts FROM events GROUP BY event",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("count()",),
            ),
            (
                "columns_regex",
                "SELECT COLUMNS('^event$'), count(), max(timestamp) AS ts FROM events GROUP BY event",
                None,
                ("count()",),
            ),
            (
                "columns_list",
                "SELECT COLUMNS(event), count(), max(timestamp) AS ts FROM events GROUP BY event",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("count()",),
            ),
            (
                "union_repeats_expressions",
                "SELECT event, count(), count() AS hits, max(timestamp) AS ts FROM events GROUP BY event "
                "UNION ALL SELECT event, count(), count(), max(timestamp) FROM events GROUP BY event",
                None,
                ("count()",),
            ),
            (
                "union_by_name",
                "SELECT event, count() AS hits, max(timestamp) AS ts, 1 AS one FROM events GROUP BY event "
                "UNION ALL BY NAME SELECT 1 AS one, max(timestamp) AS ts, count() AS hits, event "
                "FROM events GROUP BY event",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("hits", "one"),
            ),
            (
                "union_by_name_unaliased_expression",
                "SELECT event, max(timestamp) FROM events GROUP BY event "
                "UNION ALL BY NAME SELECT max(timestamp), event FROM events GROUP BY event",
                None,
                ("max(toTimeZone(timestamp, 'UTC'))",),
            ),
            (
                "resolved_calls",
                "SELECT max(timestamp), toStartOfDay(timestamp), toDate(timestamp), timestamp AS ts "
                "FROM events GROUP BY timestamp",
                None,
                (
                    "max(toTimeZone(timestamp, 'UTC'))",
                    "toStartOfDay(toTimeZone(timestamp, 'UTC'))",
                    "toDate(toTimeZone(timestamp, 'UTC'))",
                ),
            ),
            (
                "resolved_property_and_boolean",
                "SELECT person.properties.x, true, timestamp AS ts FROM events",
                None,
                ("x", "1"),
            ),
            (
                "guard_names_inner_columns",
                "SELECT event, count(), max(timestamp), timestamp AS ts FROM events GROUP BY event, timestamp",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("count()", "max(toTimeZone(timestamp, 'UTC'))"),
            ),
            (
                "string_constant",
                "SELECT event, 'hello', max(timestamp) AS ts FROM events GROUP BY event",
                None,
                ("'hello'",),
            ),
            (
                "tuple_constant",
                "SELECT event, (1, 2), max(timestamp) AS ts FROM events GROUP BY event",
                None,
                ("(1, 2)",),
            ),
            (
                "question_mark_full_build",
                "SELECT event, countIf(match(event, 'sign.?up')), max(timestamp) AS ts FROM events GROUP BY event",
                None,
                ("countIf(match(event, 'sign.?up'))",),
            ),
            (
                "question_mark_merge_stage",
                "SELECT event, countIf(match(event, 'sign.?up')), timestamp AS ts FROM events GROUP BY event, timestamp",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("countIf(match(event, 'sign.?up'))",),
            ),
            (
                "repeated_name_full_build",
                "SELECT a.event, a.timestamp AS ts, a.event AS event FROM events AS a",
                None,
                ("a.event", "ts", "event"),
            ),
            (
                "array_join_alias_merge_stage",
                "SELECT event, n, timestamp AS ts FROM events ARRAY JOIN [1, 2] AS n",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("n",),
            ),
            (
                "repeated_name_merge_stage",
                "SELECT a.event, a.timestamp AS ts, a.event AS event FROM events AS a",
                dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                ("a.event", "ts", "event"),
            ),
        ]
    )
    def test_names_unaliased_columns_in_create_table_as(
        self, _name: str, query: str, since: dt.datetime | None, expected_names: tuple[str, ...]
    ) -> None:
        self.query = {"kind": "HogQLQuery", "query": query}
        membership = ManagedWarehouseTeamMembership(
            team_id=self.team.pk,
            organization_id=str(self.organization.pk),
            schema_name="production",
            enabled=True,
            backfill_enabled=True,
            table_names=ManagedWarehouseTableNames(
                events_table="events_current", persons_table="persons_current", data_imports_schema="imports"
            ),
            earliest_event_date=None,
        )
        cursor = _ScriptedCursor(table_exists=True, staged=1)
        self.connection.cursor.return_value = cursor
        with (
            patch("products.managed_warehouse.backend.cp_teams.list_org_teams", return_value=[]),
            patch(
                "products.managed_warehouse.backend.trino_compiler.get_ready_trino_catalog_name",
                return_value="org_catalog",
            ),
            patch(
                "products.managed_warehouse.backend.trino_compiler.get_org_team_membership",
                return_value=membership,
            ),
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            connect.return_value.__enter__.return_value = self.connection
            execute_trino_shadow_materialization(
                organization_id=str(self.organization.pk),
                team_id=self.team.pk,
                saved_query_id=self.saved_query_id,
                source_query=self.query,
                incremental=TrinoIncrementalWrite(incremental_key="ts", unique_key=("event",), since=since),
            )

        (write,) = [statement for statement, _ in cursor.statements if statement.startswith("CREATE OR REPLACE TABLE")]
        for expected_name in expected_names:
            assert f'AS "{expected_name}"' in write
        assert ("__ph_incremental_stage" in write) == (since is not None)
        if since is not None:
            guarded = write[write.index("FROM (") :]
            references = re.findall(r'"__ph_incremental"\.("(?:[^"]|"")*")', write)
            assert references
            for reference in references:
                assert f"AS {reference}" in guarded or f".{reference}," in guarded

    def test_compilation_failure_does_not_connect_or_write(self) -> None:
        with (
            patch(
                "products.managed_warehouse.backend.trino_materialization.compile_hogql_to_trino_sql",
                side_effect=ValueError("Unsupported HogQL expression"),
            ),
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            with self.assertRaisesRegex(ValueError, "Unsupported HogQL expression"):
                self.execute()
        connect.assert_not_called()

    def test_rejects_team_outside_organization_before_compilation(self) -> None:
        with (
            patch(
                "products.managed_warehouse.backend.trino_materialization.compile_hogql_to_trino_sql"
            ) as compile_query,
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            with self.assertRaises(Team.DoesNotExist):
                self.execute(organization_id=str(uuid4()))
        compile_query.assert_not_called()
        connect.assert_not_called()

    def test_materialized_dependency_matches_downstream_locator(self) -> None:
        backing_table = DataWarehouseTable.objects.create(
            team=self.team, name="orders", format="Parquet", url_pattern="https://example.com/orders/*.parquet"
        )
        DataWarehouseSavedQuery.objects.create(
            id=self.saved_query_id,
            team=self.team,
            name="orders",
            query=self.query,
            is_materialized=True,
            table=backing_table,
        )
        with (
            patch(
                "products.managed_warehouse.backend.trino_materialization.compile_hogql_to_trino_sql",
                return_value=self.compiled,
            ),
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            connect.return_value.__enter__.return_value = self.connection
            written = self.execute()
        database = MagicMock()
        with patch("products.managed_warehouse.backend.team_state.cp_teams.list_org_teams", return_value=[]):
            locators = build_trino_table_locators(
                database,
                self.team.pk,
                catalog_name=self.connection.catalog,
                table_names=ManagedWarehouseTableNames(
                    events_table="events", persons_table="persons", data_imports_schema="imports"
                ),
            )
        assert locators[TrinoModelLocatorKey(saved_query_id=str(self.saved_query_id))] == (
            self.connection.catalog,
            written.schema_name,
            written.table_name,
        )
        assert written.table_name == f"model_{self.saved_query_id.hex}"


class _ScriptedCursor:
    """Answers each statement by its leading words, and records every statement it ran."""

    def __init__(
        self,
        *,
        table_exists: bool,
        staged: int,
        duplicate: bool = False,
        max_key: Any = None,
        processed_bytes: int = 0,
        cpu_milliseconds: int = 0,
        unreachable_from: str | None = None,
        output_types: list[tuple[str, ...]] | None = None,
        existing_columns: list[tuple[str, str]] | None = None,
    ) -> None:
        self.output_types = output_types
        self.existing_columns = existing_columns or [("id", "bigint"), ("ts", "timestamp(6) with time zone")]
        self.table_exists = table_exists
        self.staged = staged
        self.duplicate = duplicate
        self.max_key = max_key
        self.statements: list[tuple[str, Any]] = []
        self.rowcount = -1
        self.description: list[tuple[str, ...]] | None = None
        self.processed_bytes = processed_bytes
        self.cpu_milliseconds = cpu_milliseconds
        self.unreachable_from = unreachable_from
        self.stats: dict[str, Any] | None = None
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, statement: str, parameters: Any = None) -> None:
        if self.unreachable_from and statement.startswith(self.unreachable_from):
            raise ConnectionError("coordinator unreachable")
        self.statements.append((statement, parameters))
        self.rowcount, self._rows = -1, []
        self.stats = {"processedBytes": self.processed_bytes, "cpuTimeMillis": self.cpu_milliseconds}
        if "information_schema.tables" in statement:
            self._rows = list(self.existing_columns) if self.table_exists else []
        elif statement.startswith("CREATE OR REPLACE TABLE"):
            self.rowcount = self.staged
        elif "HAVING count(*) > 1" in statement:
            self._rows = [(1,)] if self.duplicate else []
        elif statement.endswith("LIMIT 0"):
            self.description = list(self.output_types or [("id",), ("ts",)])
        elif statement.startswith("MERGE"):
            self.rowcount = self.staged
        elif statement.startswith("SELECT max("):
            self._rows = [(self.max_key,)]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def close(self) -> None:
        pass


class TestTrinoIncrementalMaterialization(BaseTest):
    saved_query_id = UUID("12345678-1234-5678-1234-567812345678")
    query = {"kind": "HogQLQuery", "query": "SELECT id, ts FROM orders"}
    since = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)

    def run_build(
        self,
        cursor: _ScriptedCursor,
        since: Any,
        control: TrinoQueryControl | None = None,
        stored_column_types: tuple[StoredColumnType, ...] = (),
    ) -> tuple[DuckLakeTableResult | Exception, list[str], list[Any]]:
        compiled = TrinoCompiledQuery(sql="SELECT id, ts FROM orders", values={})
        connection = MagicMock(catalog="cat")
        connection.cursor.return_value = cursor
        with (
            patch(
                "products.managed_warehouse.backend.trino_materialization.compile_hogql_to_trino_sql",
                return_value=compiled,
            ) as compile_query,
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            connect.return_value.__enter__.return_value = connection
            try:
                result: DuckLakeTableResult | Exception = execute_trino_model_statements(
                    organization_id=str(self.organization.pk),
                    team_id=self.team.pk,
                    saved_query_id=self.saved_query_id,
                    source_query=self.query,
                    incremental=TrinoIncrementalWrite(incremental_key="ts", unique_key=("id",), since=since),
                    stored_column_types=stored_column_types,
                    control=control,
                )
            except Exception as error:
                result = error
        transforms = [call.kwargs["select_transform"] for call in compile_query.call_args_list]
        self.window_starts = [call.args[1].values["incremental_window_start"] for call in compile_query.call_args_list]
        return result, [statement for statement, _ in cursor.statements], transforms

    def test_merges_staged_rows_and_reports_their_watermark(self) -> None:
        latest = dt.datetime(2026, 10, 7, tzinfo=dt.UTC)
        result, statements, transforms = self.run_build(
            _ScriptedCursor(table_exists=True, staged=3, max_key=latest), self.since
        )

        assert isinstance(result, DuckLakeTableResult)
        assert (result.row_count, result.watermark, result.merged) == (3, latest, True)
        assert len(transforms) == 1 and transforms[0] is not None
        assert self.window_starts == [self.since]
        table = f'"cat"."posthog_data_modeling_team_{self.team.pk}"."model_{self.saved_query_id.hex}"'
        stage = table[:-1] + '__ph_incremental_stage"'
        assert f"CREATE OR REPLACE TABLE {stage} AS SELECT id, ts FROM orders" in statements
        assert not any(statement.startswith(f"CREATE OR REPLACE TABLE {table} ") for statement in statements)
        assert (
            f'MERGE INTO {table} t USING {stage} s ON t."id" = s."id" '
            'WHEN MATCHED THEN UPDATE SET "id" = s."id", "ts" = s."ts" '
            'WHEN NOT MATCHED THEN INSERT ("id", "ts") VALUES (s."id", s."ts")'
        ) in statements
        assert f'SELECT max("ts") FROM {stage}' in statements
        assert statements[-1] == f"DROP TABLE IF EXISTS {stage}"

    @parameterized.expand(
        [
            (
                "nested_anonymous_rows",
                "row(varchar(8), varchar(1), array(row(varchar)))",
                'row("1" varchar(8), "2" varchar(1), "3" array(row("1" varchar)))',
            ),
            (
                "rows_inside_a_map",
                "map(varchar, row(timestamp(3) with time zone, decimal(10, 2)))",
                'map(varchar, row("1" timestamp(3) with time zone, "2" decimal(10, 2)))',
            ),
            (
                "named_fields_kept",
                'row("a" bigint, date varchar, row(bigint))',
                'row("a" bigint, "date" varchar, "3" row("1" bigint))',
            ),
            ("named_row", 'row("a" bigint)', None),
            ("named_row_with_percent", 'row("discount %" bigint)', None),
            (
                "named_field_with_percent_kept",
                'row("discount %" bigint, bigint)',
                'row("discount %" bigint, "2" bigint)',
            ),
            (
                "quoted_parenthesis_in_nested_row",
                'row(row("metric)" bigint), row("metric(" bigint), bigint)',
                'row("1" row("metric)" bigint), "2" row("metric(" bigint), "3" bigint)',
            ),
            (
                "quoted_parenthesis_in_nested_array",
                'row(array(row("x)" bigint)), array(row("x(" bigint)))',
                'row("1" array(row("x)" bigint)), "2" array(row("x(" bigint)))',
            ),
            ("plain_column", "array(varchar)", None),
        ]
    )
    def test_names_anonymous_row_fields_in_the_output(self, _name: str, output_type: str, named: str | None) -> None:
        cursor = _ScriptedCursor(table_exists=False, staged=1, output_types=[("tag", output_type), ("id", "bigint")])

        _, statements, _ = self.run_build(cursor, None)

        table = f'"cat"."posthog_data_modeling_team_{self.team.pk}"."model_{self.saved_query_id.hex}"'
        (write,) = [statement for statement in statements if statement.startswith("CREATE OR REPLACE TABLE")]
        if named is None:
            assert write == f"CREATE OR REPLACE TABLE {table} AS SELECT id, ts FROM orders"
        else:
            assert write == (
                f'CREATE OR REPLACE TABLE {table} AS SELECT CAST("__ph_output"."tag" AS {named}) AS "tag", '
                '"__ph_output"."id" AS "id" FROM (SELECT id, ts FROM orders) AS "__ph_output"'
            )

    @parameterized.expand(
        [
            ("comparison", "boolean", "UInt8", "integer"),
            ("nullable_comparison", "boolean", "LowCardinality(Nullable(UInt8))", "integer"),
            ("to_bool", "boolean", "Bool", None),
            ("nullable_bool", "boolean", "Nullable(Bool)", None),
            ("no_stored_type", "boolean", None, None),
            ("array_of_comparisons", "array(boolean)", "Array(UInt8)", "array(integer)"),
            ("array_of_bools", "array(boolean)", "Array(Bool)", None),
            ("tuple_of_both", "row(boolean, boolean)", "Tuple(UInt8, Bool)", 'row("1" integer, "2" boolean)'),
            (
                "named_tuple",
                'row("a" boolean, "b" varchar)',
                "Tuple(a UInt8, b Nullable(String))",
                'row("a" integer, "b" varchar)',
            ),
            (
                "map_of_arrays",
                "map(varchar, array(boolean))",
                "Map(LowCardinality(String), Array(Nullable(UInt8)))",
                "map(varchar, array(integer))",
            ),
            ("shape_differs", "array(boolean)", "UInt8", None),
        ]
    )
    def test_casts_boolean_outputs_to_the_stored_clickhouse_type(
        self, _name: str, output_type: str, stored_type: str | None, cast_type: str | None
    ) -> None:
        cursor = _ScriptedCursor(table_exists=False, staged=1, output_types=[("flag", output_type), ("id", "bigint")])
        stored: tuple[StoredColumnType, ...] = (StoredColumnType(name="id", clickhouse_type="Int64"),)
        if stored_type is not None:
            stored += (StoredColumnType(name="flag", clickhouse_type=stored_type),)

        _, statements, _ = self.run_build(cursor, None, stored_column_types=stored)

        table = f'"cat"."posthog_data_modeling_team_{self.team.pk}"."model_{self.saved_query_id.hex}"'
        (write,) = [statement for statement in statements if statement.startswith("CREATE OR REPLACE TABLE")]
        if cast_type is None:
            assert write == f"CREATE OR REPLACE TABLE {table} AS SELECT id, ts FROM orders"
        else:
            assert write == (
                f'CREATE OR REPLACE TABLE {table} AS SELECT CAST("__ph_output"."flag" AS {cast_type}) AS "flag", '
                '"__ph_output"."id" AS "id" FROM (SELECT id, ts FROM orders) AS "__ph_output"'
            )

    @parameterized.expand([("type_drifted", "boolean", False), ("type_matches", "integer", True)])
    def test_rebuilds_instead_of_merging_when_a_column_type_changes(
        self, _name: str, existing_type: str, merged: bool
    ) -> None:
        latest = dt.datetime(2026, 10, 7, tzinfo=dt.UTC)
        cursor = _ScriptedCursor(
            table_exists=True,
            staged=3,
            max_key=latest,
            output_types=[("id", "bigint"), ("flag", "boolean")],
            existing_columns=[("id", "bigint"), ("flag", existing_type)],
        )

        result, statements, transforms = self.run_build(
            cursor, self.since, stored_column_types=(StoredColumnType(name="flag", clickhouse_type="UInt8"),)
        )

        assert isinstance(result, DuckLakeTableResult)
        assert (result.row_count, result.watermark, result.merged) == (3, latest, merged)
        table = f'"cat"."posthog_data_modeling_team_{self.team.pk}"."model_{self.saved_query_id.hex}"'
        assert any(statement.startswith("MERGE") for statement in statements) is merged
        rebuilt = [statement for statement in statements if statement.startswith(f"CREATE OR REPLACE TABLE {table} ")]
        assert len(rebuilt) == (0 if merged else 1)
        if not merged:
            assert 'CAST("__ph_output"."flag" AS integer)' in rebuilt[0]
            assert transforms[-1](parse_select("SELECT id, ts FROM orders")).where is None

    def test_merges_when_a_probed_varchar_length_differs_from_the_stored_varchar(self) -> None:
        latest = dt.datetime(2026, 10, 7, tzinfo=dt.UTC)
        cursor = _ScriptedCursor(
            table_exists=True,
            staged=3,
            max_key=latest,
            output_types=[("id", "bigint"), ("flag", "boolean"), ("kind", "varchar(1)")],
            existing_columns=[("id", "bigint"), ("flag", "integer"), ("kind", "varchar")],
        )

        result, statements, _ = self.run_build(
            cursor, self.since, stored_column_types=(StoredColumnType(name="flag", clickhouse_type="UInt8"),)
        )

        assert isinstance(result, DuckLakeTableResult)
        assert result.merged
        assert any(statement.startswith("MERGE") for statement in statements)

    def test_skips_the_zero_row_run_when_no_output_can_be_a_row(self) -> None:
        cursor = _ScriptedCursor(table_exists=False, staged=1, output_types=[("tag", "row(bigint)")])
        compiled = TrinoCompiledQuery(sql="SELECT id, ts FROM orders", values={}, needs_row_type_probe=False)
        connection = MagicMock(catalog="cat")
        connection.cursor.return_value = cursor
        with (
            patch(
                "products.managed_warehouse.backend.trino_materialization.compile_hogql_to_trino_sql",
                return_value=compiled,
            ),
            patch(
                "products.managed_warehouse.backend.trino_materialization.connect_managed_warehouse_trino"
            ) as connect,
        ):
            connect.return_value.__enter__.return_value = connection
            execute_trino_model_statements(
                organization_id=str(self.organization.pk),
                team_id=self.team.pk,
                saved_query_id=self.saved_query_id,
                source_query=self.query,
            )

        statements = [statement for statement, _ in cursor.statements]
        assert not any(statement.endswith("LIMIT 0") for statement in statements)
        assert any(statement.startswith("CREATE OR REPLACE TABLE") for statement in statements)

    @parameterized.expand(
        [
            ("quiet_window", _ScriptedCursor(table_exists=True, staged=0), None),
            ("duplicate_keys", _ScriptedCursor(table_exists=True, staged=3, duplicate=True), DuplicateUniqueKeyError),
        ]
    )
    def test_leaves_the_table_untouched(self, _name: str, cursor: _ScriptedCursor, error: type | None) -> None:
        result, statements, _ = self.run_build(cursor, self.since)

        if error is None:
            assert isinstance(result, DuckLakeTableResult)
            assert (result.row_count, result.watermark, result.merged) == (0, None, True)
        else:
            assert isinstance(result, error)
        assert not any(statement.startswith("MERGE") for statement in statements)
        assert statements[-1].startswith("DROP TABLE IF EXISTS") and "__ph_incremental_stage" in statements[-1]

    @parameterized.expand([("first_run", None, True), ("table_missing", since, False)])
    def test_builds_the_whole_table_and_seeds_the_watermark(self, _name: str, since: Any, exists: bool) -> None:
        latest = dt.datetime(2026, 10, 7, tzinfo=dt.UTC)
        result, statements, transforms = self.run_build(
            _ScriptedCursor(table_exists=exists, staged=9, max_key=latest), since
        )

        assert isinstance(result, DuckLakeTableResult)
        assert (result.row_count, result.watermark, result.merged) == (9, latest, False)
        # The table is rebuilt from the unfiltered query.
        assert transforms[-1](parse_select("SELECT id, ts FROM orders")).where is None
        assert self.window_starts[-1] is None
        table = f'"cat"."posthog_data_modeling_team_{self.team.pk}"."model_{self.saved_query_id.hex}"'
        assert f"CREATE OR REPLACE TABLE {table} AS SELECT id, ts FROM orders" in statements
        assert not any("__ph_incremental_stage" in statement for statement in statements)
        assert statements[-1] == f'SELECT max("ts") FROM {table}'

    @parameterized.expand(
        [
            # Schema, table check, stored column read, output type read, stage build, duplicate check, column read,
            # merge and watermark read.
            ("merge_succeeds", False, 9),
            # The run stops at the duplicate check, and its statements still count.
            ("duplicate_keys_fail_the_merge", True, 6),
        ]
    )
    def test_reports_usage_by_every_statement(self, _name: str, duplicate: bool, statements: int) -> None:
        processed: list[int] = []
        cpu: list[int] = []
        cursor = _ScriptedCursor(
            table_exists=True, staged=3, duplicate=duplicate, processed_bytes=100, cpu_milliseconds=25
        )

        self.run_build(
            cursor,
            self.since,
            TrinoQueryControl(on_processed_bytes=processed.append, on_cpu_milliseconds=cpu.append),
        )

        assert processed == [100] * statements
        assert cpu == [25] * statements

    def test_a_statement_that_never_starts_does_not_recount_the_previous_one(self) -> None:
        processed: list[int] = []
        cursor = _ScriptedCursor(table_exists=True, staged=3, processed_bytes=100, unreachable_from="MERGE")

        result, _, _ = self.run_build(cursor, self.since, TrinoQueryControl(on_processed_bytes=processed.append))

        assert isinstance(result, ConnectionError)
        assert processed == [100] * 7
