from collections.abc import Callable

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from clickhouse_driver.errors import ServerException
from parameterized import parameterized

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import _preload_active_external_data_schemas
from posthog.hogql.database.direct_clickhouse_table import DirectClickHouseTable
from posthog.hogql.database.direct_mysql_table import DirectMySQLTable
from posthog.hogql.database.direct_postgres_table import DirectPostgresTable
from posthog.hogql.database.direct_snowflake_table import DirectSnowflakeTable
from posthog.hogql.database.models import (
    DateTimeDatabaseField,
    IntegerDatabaseField,
    StringDatabaseField,
    StructDatabaseField,
)
from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable
from posthog.hogql.errors import ExposedHogQLError, QueryError

from posthog.models import Organization, Team

from products.data_warehouse.backend.direct_mysql import DIRECT_MYSQL_SCHEMA_OPTION, DIRECT_MYSQL_TABLE_OPTION
from products.data_warehouse.backend.direct_postgres import (
    DIRECT_POSTGRES_CATALOG_OPTION,
    DIRECT_POSTGRES_SCHEMA_OPTION,
    DIRECT_POSTGRES_TABLE_OPTION,
)
from products.data_warehouse.backend.direct_snowflake import (
    DIRECT_SNOWFLAKE_CATALOG_OPTION,
    DIRECT_SNOWFLAKE_SCHEMA_OPTION,
    DIRECT_SNOWFLAKE_TABLE_OPTION,
)
from products.warehouse_sources.backend.facade.models import (
    SERIALIZED_FIELD_TO_CLICKHOUSE_MAPPING,
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
    postgres_column_to_dwh_column,
)
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class TestTable(BaseTest):
    @parameterized.expand(
        [
            ("lowercase", "posthog_dashboard"),
            ("mixed_case", "Accounts"),
        ]
    )
    def test_direct_postgres_table_uses_schema_name(self, _name: str, table_name: str):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
        )
        table = DataWarehouseTable.objects.create(
            name=table_name,
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        definition = table.hogql_definition()

        assert isinstance(definition, DirectPostgresTable)
        assert definition.postgres_table_name == table_name

    def test_direct_postgres_table_uses_physical_schema_and_table_options(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": ""},
        )
        table = DataWarehouseTable.objects.create(
            name="public.accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            options={
                DIRECT_POSTGRES_SCHEMA_OPTION: "public",
                DIRECT_POSTGRES_TABLE_OPTION: "accounts",
            },
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        definition = table.hogql_definition()

        assert isinstance(definition, DirectPostgresTable)
        assert definition.name == "public.accounts"
        assert definition.postgres_schema == "public"
        assert definition.postgres_table_name == "accounts"

    def test_direct_postgres_table_supports_catalog_options(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": ""},
        )
        table = DataWarehouseTable.objects.create(
            name="system.query_log",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            options={
                DIRECT_POSTGRES_CATALOG_OPTION: "ducklake",
                DIRECT_POSTGRES_SCHEMA_OPTION: "system",
                DIRECT_POSTGRES_TABLE_OPTION: "query_log",
            },
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        _preload_active_external_data_schemas([table])
        definition = table.hogql_definition()

        assert isinstance(definition, DirectPostgresTable)
        assert definition.postgres_catalog == "ducklake"
        assert definition.to_printed_postgres(context=None) == "ducklake.system.query_log"

    def test_direct_postgres_table_cannot_be_printed_to_clickhouse(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
        )
        table = DataWarehouseTable.objects.create(
            name="accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        definition = table.hogql_definition()

        with pytest.raises(QueryError, match="Direct Postgres tables cannot be printed into ClickHouse SQL"):
            definition.to_printed_clickhouse(context=None)

    @parameterized.expand(
        [
            (
                "direct",
                ExternalDataSourceType.CLICKHOUSE,
                ExternalDataSource.AccessMethod.DIRECT,
                DirectClickHouseTable,
            ),
            (
                "synced",
                ExternalDataSourceType.CLICKHOUSE,
                ExternalDataSource.AccessMethod.WAREHOUSE,
                HogQLDataWarehouseTable,
            ),
            # Both ClickHouse source types share the "clickhouse" engine, so both must resolve alike.
            (
                "direct_cloud",
                ExternalDataSourceType.CLICKHOUSECLOUD,
                ExternalDataSource.AccessMethod.DIRECT,
                DirectClickHouseTable,
            ),
            (
                "synced_cloud",
                ExternalDataSourceType.CLICKHOUSECLOUD,
                ExternalDataSource.AccessMethod.WAREHOUSE,
                HogQLDataWarehouseTable,
            ),
        ]
    )
    def test_clickhouse_table_is_direct_only_for_a_direct_source(
        self, _name: str, source_type: str, access_method: str, expected_type: type
    ):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=source_type,
            prefix="Readable Name",
            access_method=access_method,
            job_inputs={"database": "mydb"},
        )
        table = DataWarehouseTable.objects.create(
            name="events",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        assert isinstance(table.hogql_definition(), expected_type)

    def test_direct_mysql_table_uses_physical_schema_and_table_options(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.MYSQL,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"schema": ""},
        )
        table = DataWarehouseTable.objects.create(
            name="shop.orders",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            options={
                DIRECT_MYSQL_SCHEMA_OPTION: "shop",
                DIRECT_MYSQL_TABLE_OPTION: "orders",
            },
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        _preload_active_external_data_schemas([table])
        definition = table.hogql_definition()

        assert isinstance(definition, DirectMySQLTable)
        assert definition.name == "shop.orders"
        assert definition.mysql_schema == "shop"
        assert definition.mysql_table_name == "orders"
        assert definition.to_printed_mysql(context=None) == "shop.orders"

    def test_direct_mysql_table_requires_schema_when_printing(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.MYSQL,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        table = DataWarehouseTable.objects.create(
            name="orders",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        definition = table.hogql_definition()

        assert isinstance(definition, DirectMySQLTable)
        with pytest.raises(QueryError, match="Direct MySQL tables require a database name."):
            definition.to_printed_mysql(context=None)

    def test_direct_snowflake_table_uses_physical_catalog_schema_and_table_options(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.SNOWFLAKE,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"database": "ANALYTICS", "schema": ""},
        )
        table = DataWarehouseTable.objects.create(
            name="SALES.ORDERS",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            options={
                DIRECT_SNOWFLAKE_CATALOG_OPTION: "ANALYTICS",
                DIRECT_SNOWFLAKE_SCHEMA_OPTION: "SALES",
                DIRECT_SNOWFLAKE_TABLE_OPTION: "ORDERS",
            },
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        _preload_active_external_data_schemas([table])
        definition = table.hogql_definition()

        assert isinstance(definition, DirectSnowflakeTable)
        assert definition.name == "SALES.ORDERS"
        assert definition.snowflake_catalog == "ANALYTICS"
        assert definition.snowflake_schema == "SALES"
        assert definition.snowflake_table_name == "ORDERS"
        assert definition.to_printed_snowflake(context=None) == '"ANALYTICS"."SALES"."ORDERS"'

    def test_direct_snowflake_table_requires_schema_when_printing(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.SNOWFLAKE,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        table = DataWarehouseTable.objects.create(
            name="ORDERS",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
        )

        definition = table.hogql_definition()

        assert isinstance(definition, DirectSnowflakeTable)
        with pytest.raises(QueryError, match="Direct Snowflake tables require a schema name."):
            definition.to_printed_snowflake(context=None)

    def test_postgres_column_to_dwh_column_supports_struct_types(self):
        column = postgres_column_to_dwh_column(
            "membership",
            'STRUCT("type" VARCHAR, tier VARCHAR, frequency VARCHAR, provider VARCHAR)',
            False,
        )

        assert column == {
            "clickhouse": "Tuple(String, String, String, String)",
            "hogql": "StructDatabaseField",
            "valid": True,
            "fields": {
                "type": {"clickhouse": "String", "hogql": "string", "valid": True},
                "tier": {"clickhouse": "String", "hogql": "string", "valid": True},
                "frequency": {"clickhouse": "String", "hogql": "string", "valid": True},
                "provider": {"clickhouse": "String", "hogql": "string", "valid": True},
            },
        }

    def test_direct_postgres_table_supports_struct_columns(self):
        source = ExternalDataSource.objects.create(
            source_id="source-id",
            connection_id="connection-id",
            destination_id="destination-id",
            team=self.team,
            sync_frequency=ExternalDataSource.SyncFrequency.DAILY,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix="Readable Name",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
        )
        table = DataWarehouseTable.objects.create(
            name="accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=source,
            columns={
                "membership": {
                    "clickhouse": "Tuple(String, String, String, String)",
                    "hogql": "StructDatabaseField",
                    "fields": {
                        "type": {"clickhouse": "String", "hogql": "string", "valid": True},
                        "tier": {"clickhouse": "String", "hogql": "string", "valid": True},
                        "frequency": {"clickhouse": "String", "hogql": "string", "valid": True},
                        "provider": {"clickhouse": "String", "hogql": "string", "valid": True},
                    },
                }
            },
        )

        definition = table.hogql_definition()

        assert isinstance(definition, DirectPostgresTable)
        assert isinstance(definition.fields["membership"], StructDatabaseField)
        assert set(definition.fields["membership"].fields.keys()) == {"type", "tier", "frequency", "provider"}

    def test_get_columns(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "Int64"]]
            columns = table.get_columns()
            assert columns == {"id": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField", "valid": True}}

    @parameterized.expand(
        [
            ("get_columns", lambda table: table.get_columns()),
            ("get_count", lambda table: table.get_count()),
            ("get_max_value_for_column", lambda table: table.get_max_value_for_column("id")),
            ("get_function_call", lambda table: table.get_function_call()),
            (
                "hogql_definition",
                lambda table: table.hogql_definition().to_printed_clickhouse(HogQLContext(team_id=table.team_id)),
            ),
        ]
    )
    def test_a_credential_of_another_team_is_never_used(
        self, _name: str, read: Callable[[DataWarehouseTable], object]
    ) -> None:
        other_team = Team.objects.create(organization=Organization.objects.create(name="other_org"))
        credential = DataWarehouseCredential.objects.create(
            access_key="other_key", access_secret="other_secret", team=other_team
        )
        created = DataWarehouseTable.objects.create(
            name="test_table",
            url_pattern="https://bucket.s3.amazonaws.com/data/*.parquet",
            credential=credential,
            format="Parquet",
            team=self.team,
            columns={"id": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField", "valid": True}},
        )
        table = DataWarehouseTable.objects.get(pk=created.pk)

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute:
            try:
                result = read(table)
            except ExposedHogQLError:
                result = None

        assert result is None
        sync_execute.assert_not_called()

    def test_get_columns_with_nullable(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "Nullable(Int64)"]]
            columns = table.get_columns()
            assert columns == {"id": {"clickhouse": "Nullable(Int64)", "hogql": "IntegerDatabaseField", "valid": True}}

    def test_get_columns_with_unknown_field(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "Nothing"]]
            columns = table.get_columns()
            assert columns == {"id": {"clickhouse": "Nothing", "hogql": "UnknownDatabaseField", "valid": True}}

    def test_get_columns_with_type_args(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "DateTime(6, 'UTC')"]]
            columns = table.get_columns()
            assert columns == {
                "id": {"clickhouse": "DateTime(6, 'UTC')", "hogql": "DateTimeDatabaseField", "valid": True}
            }

    def test_get_columns_with_array(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "Array(String)"]]
            columns = table.get_columns()
            assert columns == {
                "id": {"clickhouse": "Array(String)", "hogql": "StringArrayDatabaseField", "valid": True}
            }

    def test_get_columns_with_nullable_and_args(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "Nullable(DateTime(6, 'UTC'))"]]
            columns = table.get_columns()
            assert columns == {
                "id": {"clickhouse": "Nullable(DateTime(6, 'UTC'))", "hogql": "DateTimeDatabaseField", "valid": True}
            }

    def test_get_columns_with_complex_tuples(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", "Map(String, Map(String, Array(UInt64)))"]]
            columns = table.get_columns()
            assert columns == {
                "id": {
                    "clickhouse": "Map(String, Map(String, Array(UInt64)))",
                    "hogql": "StringJSONDatabaseField",
                    "valid": True,
                }
            }

    def test_get_columns_with_even_more_complex_tuples(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        clickhouse_type = "Tuple(data Tuple(`$event_schema` Tuple(version Nullable(String)), client_id Nullable(String), client_name Nullable(String), connection Nullable(String), connection_id Nullable(String), date Nullable(String), details Tuple(actions Tuple(executions Array(Nullable(String))), completedAt Nullable(Int64), elapsedTime Nullable(Int64), initiatedAt Nullable(Int64), prompts Array(Tuple(completedAt Nullable(Int64), connection Nullable(String), connection_id Nullable(String), elapsedTime Nullable(Int64), flow Nullable(String), identity Nullable(String), initiatedAt Nullable(Int64), name Nullable(String), stats Tuple(loginsCount Nullable(Int64)), strategy Nullable(String), timers Tuple(rules Nullable(Int64)), url Nullable(String), user_id Nullable(String), user_name Nullable(String))), session_id Nullable(String), stats Tuple(loginsCount Nullable(Int64))), hostname Nullable(String), ip Nullable(String), log_id Nullable(String), strategy Nullable(String), strategy_type Nullable(String), type Nullable(String), user_agent Nullable(String), user_id Nullable(String), user_name Nullable(String)), log_id Nullable(String))"

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id", clickhouse_type]]
            columns = table.get_columns()
            assert columns == {
                "id": {
                    "clickhouse": clickhouse_type,
                    "hogql": "StringJSONDatabaseField",
                    "valid": True,
                }
            }

    @parameterized.expand(
        [
            # A JSON file's object keys vary per row, so the described key list is only a sample.
            ("json", DataWarehouseTable.TableFormat.JSON, "JSON", "StringJSONDatabaseField"),
            # A Parquet file declares its struct fields, so the Tuple is accurate.
            ("parquet", DataWarehouseTable.TableFormat.Parquet, None, "StringJSONDatabaseField"),
        ]
    )
    def test_get_columns_stores_a_json_object_as_the_json_type(
        self, _name: str, table_format: str, expected_clickhouse: str | None, expected_hogql: str
    ):
        described = "Tuple(inputContentType Nullable(String), inputTokenCount Nullable(Int64))"
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format=table_format, team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["input", described]]
            columns = table.get_columns()

        assert columns == {
            "input": {"clickhouse": expected_clickhouse or described, "hogql": expected_hogql, "valid": True}
        }

    def test_get_columns_with_hyphened_names(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [["id-hype", "String"]]
            columns = table.get_columns()
            assert columns == {
                "id-hype": {
                    "clickhouse": "String",
                    "hogql": "StringDatabaseField",
                    "valid": True,
                }
            }

    @parameterized.expand(
        [
            ("backtick", "id`"),
            ("backslash", "id\\"),
            ("newline", "id\n"),
            ("carriage_return", "id\r"),
            ("null_byte", "id\0"),
        ]
    )
    def test_get_columns_rejects_unquotable_column_names(self, _name: str, column_name: str):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table", url_pattern="", credential=credential, format="Parquet", team=self.team
        )

        with patch("products.warehouse_sources.backend.models.table.sync_execute") as sync_execute_results:
            sync_execute_results.return_value = [[column_name, "String"]]
            with pytest.raises(Exception, match="PostHog can't use the column name"):
                table.get_columns()

    @parameterized.expand(
        [
            ("get_columns", "id,Int64\n"),
            ("get_count", "42\n"),
        ]
    )
    def test_chdb_introspection_escapes_single_quotes_in_placeholders(self, method_name: str, chdb_csv: str):
        # Regression test: placeholder values flowing into the chdb query must be
        # escaped, otherwise a single quote in a credential or url_pattern breaks
        # out of the string literal and chdb (multi-statement) runs attacker SQL.
        malicious_secret = "s3cr'; SELECT 1--"
        credential = DataWarehouseCredential.objects.create(
            access_key="key", access_secret=malicious_secret, team=self.team
        )
        table = DataWarehouseTable.objects.create(
            name="test_table",
            url_pattern="https://example.com/data.parquet",
            credential=credential,
            format="Parquet",
            team=self.team,
        )

        with (
            patch("products.warehouse_sources.backend.models.table.TEST", False),
            patch("products.warehouse_sources.backend.models.table.run_chdb_query", return_value=chdb_csv) as mock_run,
        ):
            getattr(table, method_name)()

        assert mock_run.called, "run_chdb_query should have been invoked on the chdb path"
        rendered_query: str = mock_run.call_args.args[0]
        assert malicious_secret not in rendered_query, (
            f"Unescaped secret leaked into chdb query, enabling SQL injection: {rendered_query}"
        )
        assert "s3cr\\'; SELECT 1--" in rendered_query, (
            f"Expected single quote to be escaped as \\' in chdb query: {rendered_query}"
        )

    def test_hogql_definition_old_style(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": "String",
                "timestamp": "DateTime64(3, 'UTC')",
                "mrr": "Nullable(Int64)",
                "offset": "UInt32",
            },
            credential=credential,
        )
        self.assertEqual(
            list(table.hogql_definition().fields.keys()),
            ["id", "timestamp", "mrr", "offset"],
        )

        self.assertEqual(
            list(table.hogql_definition().fields.values()),
            [
                StringDatabaseField(name="id", nullable=False),
                DateTimeDatabaseField(name="timestamp", nullable=False),
                IntegerDatabaseField(name="mrr", nullable=True),
                IntegerDatabaseField(name="offset", nullable=False),
            ],
        )

    @parameterized.expand(
        [
            ("history_table", {"history_table": True}, {"id", "_ph_deleted", "valid_from", "valid_to"}),
            (
                "consolidated_table_whose_source_has_validity_columns",
                {},
                {
                    "id",
                    "_ph_deleted",
                    "valid_from",
                    "valid_to",
                    "_ph_cdc_op",
                    "_ph_cdc_seq",
                    "_ph_cdc_timestamp",
                    "_ph_deleted_at",
                },
            ),
        ]
    )
    def test_history_table_hides_capture_bookkeeping_columns(
        self, _name: str, options: dict, expected_visible: set[str]
    ):
        capture_columns = ["_ph_cdc_op", "_ph_cdc_seq", "_ph_cdc_timestamp", "_ph_deleted", "_ph_deleted_at"]
        table = DataWarehouseTable.objects.create(
            name="orders",
            url_pattern="https://bucket.s3.amazonaws.com/orders",
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            team=self.team,
            options=options,
            columns={
                name: {"clickhouse": "String", "hogql": "StringDatabaseField"}
                for name in ["id", *capture_columns, "valid_from", "valid_to"]
            },
        )

        fields = table.hogql_definition().fields
        assert {name for name, field in fields.items() if not field.hidden} == expected_visible
        assert {column["name"] for column in table.get_user_facing_columns()} == expected_visible
        # A hidden column must still resolve, so a query saved before it was hidden keeps running.
        assert set(capture_columns) <= set(fields)

    def test_hogql_definition_degrades_masked_curated_fields_and_omits_dropped_ones(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, status="Completed"
        )
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            url_pattern="https://bucket.s3.amazonaws.com/stripe_customer",
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            team=self.team,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String", "hogql": "StringDatabaseField"},
                "created": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"},
                "balance": {"clickhouse": "Nullable(String)", "hogql": "StringDatabaseField"},
                "address": {"clickhouse": "Nullable(String)", "hogql": "StringDatabaseField"},
            },
        )
        ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=table,
            masked_columns=["address", "balance"],
        )

        _preload_active_external_data_schemas([table])
        with self.assertNumQueries(0):
            fields = table.hogql_definition().fields

        assert type(fields["address"]) is StringDatabaseField
        assert type(fields["balance"]) is StringDatabaseField
        assert "created_at" in fields
        assert "email" not in fields

    def test_hogql_definition_new_style(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": {"clickhouse": "String", "hogql": "StringDatabaseField"},
                "timestamp": {"clickhouse": "DateTime64(3, 'UTC')", "hogql": "DateTimeDatabaseField"},
                "mrr": {"clickhouse": "Nullable(Int64)", "hogql": "IntegerDatabaseField"},
                "offset": {"clickhouse": "UInt32", "hogql": "IntegerDatabaseField"},
            },
            credential=credential,
        )
        self.assertEqual(
            list(table.hogql_definition().fields.keys()),
            ["id", "timestamp", "mrr", "offset"],
        )

        self.assertEqual(
            list(table.hogql_definition().fields.values()),
            [
                StringDatabaseField(name="id", nullable=False),
                DateTimeDatabaseField(name="timestamp", nullable=False),
                IntegerDatabaseField(name="mrr", nullable=True),
                IntegerDatabaseField(name="offset", nullable=False),
            ],
        )

    def test_hogql_definition_new_style_with_lowercase_hogql_type(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": {"clickhouse": "Int64", "hogql": "integer"},
            },
            credential=credential,
        )

        self.assertEqual(
            list(table.hogql_definition().fields.values()),
            [IntegerDatabaseField(name="id", nullable=False)],
        )

    @parameterized.expand(
        [
            (
                "hyphen",
                "timestamp-dash",
                "`id` String, `timestamp-dash` DateTime64(3, 'UTC')",
            ),
            (
                "backtick_closing_the_identifier",
                "x` String DEFAULT hostName(), y",
                "`id` String, `x`` String DEFAULT hostName(), y` DateTime64(3, 'UTC')",
            ),
            (
                "backslash",
                "a\\b",
                "`id` String, `a\\\\b` DateTime64(3, 'UTC')",
            ),
        ]
    )
    def test_hogql_definition_quotes_special_column_names(self, _name: str, column_name: str, expected_structure: str):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": {"clickhouse": "String", "hogql": "StringDatabaseField"},
                column_name: {"clickhouse": "DateTime64(3, 'UTC')", "hogql": "DateTimeDatabaseField"},
            },
            credential=credential,
        )

        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        assert list(definition.fields.keys()) == ["id", column_name]
        assert definition.structure == expected_structure

    def test_complex_type_with_array_nested_datetime_fields(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/peter_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": {"clickhouse": "Nullable(String)", "hogql": "StringDatabaseField", "valid": True},
                "nested": {
                    "clickhouse": "Array(Tuple(url Nullable(String), date Tuple(member0 Nullable(DateTime64(6, 'UTC')), member1 Nullable(String)), text Nullable(String), type Nullable(String), email Nullable(String), field Tuple(id Nullable(String), _airbyte_additional_properties Map(String, Nullable(String))), choice Tuple(id Nullable(String), label Nullable(String), _airbyte_additional_properties Map(String, Nullable(String))), number Nullable(Float64), boolean Nullable(Bool), choices Tuple(ids Array(Nullable(String)), labels Array(Nullable(String)), _airbyte_additional_properties Map(String, Nullable(String))), payment Tuple(name Nullable(String), last4 Nullable(String), amount Nullable(String), success Nullable(Bool), _airbyte_additional_properties Map(String, Nullable(String))), file_url Nullable(String), phone_number Nullable(String), _airbyte_additional_properties Map(String, Nullable(String))))",
                    "hogql": "StringArrayDatabaseField",
                    "valid": True,
                },
            },
            credential=credential,
        )

        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        assert len(definition.fields) == 2
        assert (
            definition.structure
            == "`id` Nullable(String), `nested` Array(Tuple( Nullable(String),  Tuple( Nullable(DateTime64(6, 'UTC')),  Nullable(String)),  Nullable(String),  Nullable(String),  Nullable(String),  Tuple( Nullable(String),  Map(String, Nullable(String))),  Tuple( Nullable(String),  Nullable(String),  Map(String, Nullable(String))),  Nullable(Float64),  Nullable(Bool),  Tuple( Array(Nullable(String)),  Array(Nullable(String)),  Map(String, Nullable(String))),  Tuple( Nullable(String),  Nullable(String),  Nullable(String),  Nullable(Bool),  Map(String, Nullable(String))),  Nullable(String),  Nullable(String),  Map(String, Nullable(String))))"
        )

    def test_hogql_definition_tuple_patch(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": "String",
                "timestamp": "DateTime64(3, 'UTC')",
                "mrr": "Nullable(Int64)",
                "complex_field": "Array(Tuple(type Nullable(String), value Nullable(String), _airbyte_additional_properties Map(String, Nullable(String))))",
                "tuple_field": "Tuple(type Nullable(String), value Nullable(String), _airbyte_additional_properties Map(String, Nullable(String)))",
                "offset": "UInt32",
            },
            credential=credential,
        )
        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        self.assertEqual(
            list(definition.fields.keys()),
            ["id", "timestamp", "mrr", "complex_field", "tuple_field", "offset"],
        )
        self.assertEqual(
            definition.structure,
            "`id` String, `timestamp` DateTime64(3, 'UTC'), `mrr` Nullable(Int64), `complex_field` Array(Tuple( Nullable(String),  Nullable(String),  Map(String, Nullable(String)))), `tuple_field` Tuple(type Nullable(String), value Nullable(String), _airbyte_additional_properties Map(String, Nullable(String))), `offset` UInt32",
        )

    def test_hogql_definition_nullable(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": {"clickhouse": "String", "hogql": "StringDatabaseField"},
                "mrr": {"clickhouse": "Nullable(Int64)", "hogql": "IntegerDatabaseField"},
            },
            credential=credential,
        )
        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        self.assertEqual(
            list(definition.fields.keys()),
            ["id", "mrr"],
        )

        self.assertEqual(
            list(definition.fields.values()),
            [
                StringDatabaseField(name="id", nullable=False),
                IntegerDatabaseField(name="mrr", nullable=True),
            ],
        )

        self.assertEqual(
            definition.structure,
            "`id` String, `mrr` Nullable(Int64)",
        )

    def test_comprehensive_table_definition(self):
        base_columns = {
            "int64": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"},
            "float64": {"clickhouse": "Float64", "hogql": "FloatDatabaseField"},
            "decimal": {"clickhouse": "Decimal(10, 2)", "hogql": "DecimalDatabaseField"},
            "string": {"clickhouse": "String", "hogql": "StringDatabaseField"},
            "datetime": {"clickhouse": "DateTime64(3, 'UTC')", "hogql": "DateTimeDatabaseField"},
            "date": {"clickhouse": "Date", "hogql": "DateDatabaseField"},
            "boolean": {"clickhouse": "Bool", "hogql": "BooleanDatabaseField"},
            "array": {"clickhouse": "Array(String)", "hogql": "StringArrayDatabaseField"},
            "map": {"clickhouse": "Map(String, String)", "hogql": "StringJSONDatabaseField"},
        }

        # Assert this is a comprehensive list of all possible ClickHouse types
        assert len({val["clickhouse"] for key, val in base_columns.items()}) == len(
            SERIALIZED_FIELD_TO_CLICKHOUSE_MAPPING
        )

        # Create a nullable copy for each of the above
        nullable_columns = {
            f"{key}_nullable": {"clickhouse": f"Nullable({val['clickhouse']})", "hogql": val["hogql"]}
            for key, val in base_columns.items()
        }

        # Merge the two dictionaries
        columns = {**base_columns, **nullable_columns}

        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns=columns,
            credential=credential,
        )

        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        assert len(definition.fields) == len(columns)
        assert (
            definition.structure == "`int64` Int64, `float64` Float64, `decimal` Decimal(10, 2), "
            "`string` String, `datetime` DateTime64(3, 'UTC'), `date` Date, "
            "`boolean` Bool, `array` Array(String), `map` Map(String, String), "
            "`int64_nullable` Nullable(Int64), `float64_nullable` Nullable(Float64), "
            "`decimal_nullable` Nullable(Decimal(10, 2)), `string_nullable` Nullable(String), "
            "`datetime_nullable` Nullable(DateTime64(3, 'UTC')), `date_nullable` Nullable(Date), "
            "`boolean_nullable` Nullable(Bool), `array_nullable` Nullable(Array(String)), "
            "`map_nullable` Nullable(Map(String, String))"
        )

    def test_csv_allow_double_quotes_persisted_via_options(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            options={"csv_allow_double_quotes": False},
            team=self.team,
        )

        assert table.csv_allow_double_quotes is False
        table.refresh_from_db()
        assert table.csv_allow_double_quotes is False

    def test_csv_allow_double_quotes_defaults_to_none(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            team=self.team,
        )
        assert table.csv_allow_double_quotes is None

    @parameterized.expand([27, 117, 636])
    def test_validate_csv_double_quotes_raises_on_parse_failure(self, code):
        from clickhouse_driver.errors import ServerException

        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            options={"csv_allow_double_quotes": True},
            team=self.team,
        )

        with patch(
            "products.warehouse_sources.backend.models.table.sync_execute",
            side_effect=ServerException("Expected end of line", code=code),
        ):
            with pytest.raises(Exception, match="didn't parse with either quote setting"):
                table._validate_csv_double_quotes_setting()

    @parameterized.expand(
        [
            (True, "Literal quotes"),
            (False, "RFC 4180 double quotes"),
        ]
    )
    def test_validate_csv_double_quotes_names_the_setting_that_parses(self, selected, expected_label):
        from clickhouse_driver.errors import ServerException

        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            options={"csv_allow_double_quotes": selected},
            team=self.team,
        )

        with patch(
            "products.warehouse_sources.backend.models.table.sync_execute",
            side_effect=[ServerException("Expected end of line", code=117), None],
        ):
            with pytest.raises(Exception, match=f"Set CSV quote handling to '{expected_label}'"):
                table._validate_csv_double_quotes_setting()

    @parameterized.expand(
        [
            (
                "Cannot extract table structure from CSV format file, because there are no files with "
                "provided path in S3 or all files are empty",
                "No files match your Files URL pattern",
            ),
            ("Cannot extract table structure: the file is empty", "contains no data"),
        ]
    )
    def test_validate_csv_double_quotes_does_not_blame_quoting_for_missing_data(self, message, expected):
        from clickhouse_driver.errors import ServerException

        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            options={"csv_allow_double_quotes": True},
            team=self.team,
        )

        with patch(
            "products.warehouse_sources.backend.models.table.sync_execute",
            side_effect=ServerException(message, code=636),
        ):
            with pytest.raises(Exception, match=expected):
                table._validate_csv_double_quotes_setting()

    @parameterized.expand(
        [
            ("rfc_4180_parses", [None], True),
            ("literal_quotes_parses", ["parse_error", None], False),
            ("neither_parses", ["parse_error", "parse_error"], None),
        ]
    )
    def test_detect_csv_double_quotes_setting(self, _name, outcomes, expected):
        from clickhouse_driver.errors import ServerException

        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            team=self.team,
        )
        side_effect = [
            ServerException("Expected end of line", code=117) if outcome == "parse_error" else outcome
            for outcome in outcomes
        ]

        with patch("products.warehouse_sources.backend.models.table.sync_execute", side_effect=side_effect):
            assert table.detect_csv_double_quotes_setting() is expected

    def test_validate_csv_double_quotes_hides_the_raw_error_for_a_non_parse_failure(self):
        from clickhouse_driver.errors import ServerException

        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_csv",
            url_pattern="https://example.com/test.csv",
            credential=credential,
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            options={"csv_allow_double_quotes": True},
            team=self.team,
        )

        with patch(
            "products.warehouse_sources.backend.models.table.sync_execute",
            side_effect=ServerException(
                "S3 error occurred. (DB::Exception: Failed to get object info: No response body.. "
                "HTTP response code: 403: while reading 'exports/test.csv')",
                code=499,
            ),
        ):
            with pytest.raises(Exception) as exc_info:
                table._validate_csv_double_quotes_setting()

        assert not isinstance(exc_info.value, ServerException)
        assert "s3:GetObject" in str(exc_info.value)
        assert "exports/test.csv" not in str(exc_info.value)

    @parameterized.expand(
        [
            ("empty_folder_code_636_silent", 636, False),
            ("other_server_error_captured", 499, True),
        ]
    )
    def test_get_max_value_for_column_handles_clickhouse_errors(
        self, _name: str, error_code: int, should_capture: bool
    ):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_parquet",
            url_pattern="https://example.com/test.parquet",
            credential=credential,
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={"id": {"clickhouse": "Int64", "hogql": "IntegerDatabaseField"}},
        )

        with (
            patch(
                "products.warehouse_sources.backend.models.table.sync_execute",
                side_effect=ServerException("boom", code=error_code),
            ),
            patch("products.warehouse_sources.backend.models.table.capture_exception") as mock_capture,
        ):
            result = table.get_max_value_for_column("id")

        assert result is None
        assert mock_capture.called is should_capture

    def test_is_csv_format_for_non_csv(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_parquet",
            url_pattern="https://example.com/test.parquet",
            credential=credential,
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
        )
        assert table._is_csv_format() is False

    def test_is_csv_format_for_csv(self):
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        with patch("products.warehouse_sources.backend.models.table.sync_execute", return_value=[]):
            table = DataWarehouseTable.objects.create(
                name="test_csv",
                url_pattern="https://example.com/test.csv",
                credential=credential,
                format=DataWarehouseTable.TableFormat.CSV,
                team=self.team,
            )
        assert table._is_csv_format() is True

    def test_hogql_definition_sets_raw_settings_for_csv_with_double_quotes(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        with patch("products.warehouse_sources.backend.models.table.sync_execute", return_value=[]):
            table = DataWarehouseTable.objects.create(
                name="rfc_csv",
                url_pattern="https://example.com/test.csv",
                format=DataWarehouseTable.TableFormat.CSVWithNames,
                team=self.team,
                columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
                credential=credential,
            )
        # Simulate detection having found RFC 4180 quoting
        table.options["csv_allow_double_quotes"] = True
        table.save_base(raw=True)

        definition = table.hogql_definition()
        assert definition.top_level_settings is not None
        assert definition.top_level_settings.format_csv_allow_double_quotes is True

    def test_hogql_definition_sends_no_quote_setting_for_csv_with_none(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        with patch("products.warehouse_sources.backend.models.table.sync_execute", return_value=[]):
            table = DataWarehouseTable.objects.create(
                name="legacy_csv",
                url_pattern="https://example.com/test.csv",
                format=DataWarehouseTable.TableFormat.CSVWithNames,
                team=self.team,
                columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
                credential=credential,
            )
        table.options.pop("csv_allow_double_quotes", None)
        table.save_base(raw=True)

        definition = table.hogql_definition()
        assert definition.top_level_settings is None

    def test_hogql_definition_reads_a_json_column_as_the_json_type(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="runs",
            url_pattern="https://example.com/runs/*.json",
            format=DataWarehouseTable.TableFormat.JSON,
            team=self.team,
            columns={"usage": {"clickhouse": "JSON", "hogql": "StringJSONDatabaseField"}},
            credential=credential,
        )

        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        assert definition.structure == "`usage` JSON"

    def test_hogql_definition_no_raw_settings_for_parquet(self):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="parquet_table",
            url_pattern="https://example.com/test.parquet",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
            credential=credential,
        )

        definition = table.hogql_definition()
        assert definition.top_level_settings is None

    @parameterized.expand(
        [
            (
                "backtick_quoted",
                "Array(Tuple(`1` String, `2` String, `3` Nullable(String)))",
                "Array(Tuple( String,  String,  Nullable(String)))",
            ),
            ("escaped_backtick_in_name", r"Array(Tuple(`a\` Int64, b` String))", "Array(Tuple( String))"),
            (
                "escaped_backslash_ends_name",
                r"Array(Tuple(`a\\` String, `b` Nullable(DateTime64(6, 'UTC'))))",
                "Array(Tuple( String,  Nullable(DateTime64(6, 'UTC'))))",
            ),
            ("datetime_timezone", "Array(Tuple(`a` DateTime('UTC')))", "Array(Tuple( DateTime('UTC')))"),
        ]
    )
    def test_remove_named_tuples(self, _name: str, clickhouse_type: str, expected: str):
        from products.warehouse_sources.backend.facade.models import remove_named_tuples

        assert remove_named_tuples(clickhouse_type) == expected

    @parameterized.expand(
        [
            # A parquet reader given element names matches the nested fields by name, so a renamed
            # nested field comes back as an empty array. Positional matching still returns the data.
            (
                "parquet_stays_positional",
                DataWarehouseTable.TableFormat.Parquet,
                "`id` String, `deal_details` Array(Tuple( String,  String,  Nullable(String)))",
            ),
            # JSONEachRow has no positional reading of a nested object: without the names ClickHouse
            # expects an array and every read of the table raises code 27.
            (
                "json_keeps_names",
                DataWarehouseTable.TableFormat.JSON,
                "`id` String, `deal_details` Array(Tuple(`1` String, `2` String, `3` Nullable(String)))",
            ),
        ]
    )
    def test_hogql_definition_tuple_element_names_follow_the_format(
        self, _name: str, table_format: str, expected_structure: str
    ):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table",
            url_pattern="https://example.com",
            format=table_format,
            team=self.team,
            columns={
                "id": "String",
                "deal_details": {
                    "clickhouse": "Array(Tuple(`1` String, `2` String, `3` Nullable(String)))",
                    "hogql": "StringArrayDatabaseField",
                    "valid": True,
                },
            },
            credential=credential,
        )
        definition = table.hogql_definition()
        assert isinstance(definition, HogQLDataWarehouseTable)
        assert definition.structure == expected_structure

    def assert_raises_with_invalid_hog_column_type(self, column_type):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="bla",
            url_pattern="https://databeach-hackathon.s3.amazonaws.com/tim_test/test_events6.pqt",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={
                "id": {"clickhouse": column_type, "hogql": "RandomUnknownDatabaseField"},
            },
            credential=credential,
        )

        with self.assertRaises(Exception):
            table.hogql_definition()

    @parameterized.expand(
        [
            (
                "credential_error",
                "DB::Exception: The AWS Access Key Id you provided does not exist in our records.",
                499,
                "The Access Key you provided does not exist",
            ),
            (
                "archived_storage_class",
                "DB::Exception: The operation is not valid for the object's storage class. (S3_ERROR)",
                499,
                "Some files in the bucket are archived",
            ),
            (
                "access_denied",
                "DB::Exception: Access Denied: while reading key: some/path/file.parquet",
                499,
                "s3:GetObject",
            ),
            (
                "no_such_bucket",
                "DB::Exception: S3 exception: `NoSuchBucket`, message: 'The specified bucket does not exist.'",
                499,
                "The provided bucket doesn't exist",
            ),
            (
                "empty_csv",
                "Cannot extract table structure from CSV format file, because there are no files with provided path in S3 or all files are empty",
                499,
                "No files match your Files URL pattern",
            ),
            (
                "empty_csv_with_names",
                "Cannot extract table structure from CSVWithNames format file, because there are no files with provided path in S3 or all files are empty",
                499,
                "No files match your Files URL pattern",
            ),
            (
                "corrupted_parquet_thrift",
                "DB::Exception: parquet::ParquetException: Couldn't deserialize thrift: TProtocolException: Exceeded size limit",
                1001,
                "corrupted or oversized metadata",
            ),
        ]
    )
    def test_safe_expose_ch_error(self, _name, error_message, error_code, expected_message):
        credential = DataWarehouseCredential.objects.create(access_key="test", access_secret="test", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="test_table",
            url_pattern="https://example.com/test.parquet",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            columns={"id": {"clickhouse": "String", "hogql": "StringDatabaseField"}},
            credential=credential,
        )

        with pytest.raises(Exception, match=expected_message):
            table._safe_expose_ch_error(ServerException(message=error_message, code=error_code))
