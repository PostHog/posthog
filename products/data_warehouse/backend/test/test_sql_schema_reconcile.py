import uuid
from collections.abc import Callable
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.data_warehouse.backend.clickhouse_helpers import reconcile_clickhouse_schemas
from products.data_warehouse.backend.direct_query_engines import get_direct_query_engine
from products.data_warehouse.backend.motherduck_helpers import reconcile_motherduck_schemas
from products.data_warehouse.backend.mysql_helpers import reconcile_mysql_schemas
from products.data_warehouse.backend.postgres_helpers import reconcile_postgres_schemas
from products.data_warehouse.backend.redshift_helpers import reconcile_redshift_schemas
from products.data_warehouse.backend.snowflake_helpers import reconcile_snowflake_schemas
from products.data_warehouse.backend.trino_helpers import reconcile_trino_schemas
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_management import SourceSchema
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

ReconcileFn = Callable[..., list[str]]

ENGINES: list[tuple[str, ReconcileFn, ExternalDataSourceType, dict[str, Any]]] = [
    (
        "postgres",
        reconcile_postgres_schemas,
        ExternalDataSourceType.POSTGRES,
        {"host": "localhost", "port": 5432, "database": "app", "schema": "public"},
    ),
    (
        "mysql",
        reconcile_mysql_schemas,
        ExternalDataSourceType.MYSQL,
        {"host": "localhost", "port": 3306, "database": "app_db", "schema": "app_db"},
    ),
    (
        "redshift",
        reconcile_redshift_schemas,
        ExternalDataSourceType.REDSHIFT,
        {"host": "localhost", "port": 5439, "database": "dev", "schema": "public"},
    ),
    (
        "snowflake",
        reconcile_snowflake_schemas,
        ExternalDataSourceType.SNOWFLAKE,
        {"database": "ANALYTICS", "schema": "PUBLIC"},
    ),
    (
        "clickhouse",
        reconcile_clickhouse_schemas,
        ExternalDataSourceType.CLICKHOUSE,
        {"host": "localhost", "database": "default"},
    ),
    (
        "motherduck",
        reconcile_motherduck_schemas,
        ExternalDataSourceType.MOTHERDUCK,
        {"database": "my_db"},
    ),
    (
        "trino",
        reconcile_trino_schemas,
        ExternalDataSourceType.TRINO,
        {"catalog": "hive"},
    ),
]
ENGINES_BY_NAME = {engine[0]: engine for engine in ENGINES}


def _discovered(name: str, catalog: str | None, schema: str | None, table: str) -> SourceSchema:
    return SourceSchema(
        name=name,
        supports_incremental=False,
        supports_append=False,
        columns=[("id", "integer", False)],
        source_catalog=catalog,
        source_schema=schema,
        source_table_name=table,
    )


def _pinned_location(catalog: str | None, schema: str, table: str) -> dict[str, Any]:
    return {
        "schema_metadata": {
            "columns": [],
            "source_catalog": catalog,
            "source_schema": schema,
            "source_table_name": table,
        }
    }


# A row whose name differs from the discovered display name, but whose location matches it. Each case
# uses the discovery shape of that engine's source: Postgres and Snowflake stamp the database as the
# catalog, Redshift and MySQL stamp none, ClickHouse lists bare names, and Trino and MotherDuck qualify
# the name with the schema.
LOCATION_MATCHED_CASES: list[tuple[str, str, dict[str, Any] | None, SourceSchema]] = [
    # Warehouse mode pins the discovered location on the old row and keeps its name.
    (
        "postgres",
        "users",
        _pinned_location("app", "public", "users"),
        _discovered("public.users", "app", "public", "users"),
    ),
    # A legacy bare row resolves through the configured schema.
    ("mysql", "users", None, _discovered("app_db.users", None, "app_db", "users")),
    ("redshift", "users", None, _discovered("public.users", None, "public", "users")),
    ("snowflake", "users", None, _discovered("PUBLIC.users", "ANALYTICS", "PUBLIC", "users")),
    # A legacy qualified row resolves by splitting its own name.
    ("clickhouse", "default.users", None, _discovered("users", None, None, "users")),
    (
        "motherduck",
        "users",
        _pinned_location("my_db", "main", "users"),
        _discovered("main.users", "my_db", "main", "users"),
    ),
    (
        "trino",
        "users",
        _pinned_location("hive", "analytics", "users"),
        _discovered("analytics.users", "hive", "analytics", "users"),
    ),
]


class TestReconcileSqlSchemas(APIBaseTest):
    def _create_source(
        self, source_type: ExternalDataSourceType, access_method: Any, job_inputs: dict[str, Any]
    ) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type=source_type,
            created_by=self.user,
            access_method=access_method,
            job_inputs=job_inputs,
        )

    @parameterized.expand(
        [
            (name, access_method)
            for name, *_ in ENGINES
            for access_method in (ExternalDataSource.AccessMethod.WAREHOUSE, ExternalDataSource.AccessMethod.DIRECT)
        ]
    )
    def test_updates_rows_in_ascending_id_order_regardless_of_input_order(
        self, engine_name: str, access_method: Any
    ) -> None:
        # Two concurrent refreshes touching an overlapping set of these rows must take their row
        # locks in the same order, or they can deadlock (seen in production: "deadlock detected
        # ... while updating tuple ... in relation posthog_externaldataschema"). The source
        # database's own catalog query doesn't guarantee row order, so `source_schemas` can arrive
        # in a different order on each call. The reconcile must impose its own stable order
        # rather than following it.
        _, reconcile, source_type, job_inputs = ENGINES_BY_NAME[engine_name]
        source = self._create_source(source_type, access_method, job_inputs)
        schema_a = ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.pk, name="table_a", should_sync=True
        )
        schema_b = ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.pk, name="table_b", should_sync=True
        )
        assert schema_a.id < schema_b.id

        # Discovery order is the reverse of row-id order.
        source_schemas = [
            SourceSchema(
                name="table_b", supports_incremental=False, supports_append=False, columns=[("id", "integer", False)]
            ),
            SourceSchema(
                name="table_a", supports_incremental=False, supports_append=False, columns=[("id", "integer", False)]
            ),
        ]

        saved_names: list[str] = []
        original_save = ExternalDataSchema.save

        def _tracking_save(self: ExternalDataSchema, *args, **kwargs):
            saved_names.append(self.name)
            return original_save(self, *args, **kwargs)

        with patch.object(ExternalDataSchema, "save", _tracking_save):
            reconcile(source=source, source_schemas=source_schemas, team_id=self.team.pk)

        # Direct mode saves each row twice (metadata, then the table link); the first save of
        # each row must follow row-id order.
        assert list(dict.fromkeys(saved_names)) == ["table_a", "table_b"]

    @parameterized.expand(LOCATION_MATCHED_CASES)
    def test_direct_query_keeps_row_matched_by_location_under_another_name(
        self,
        engine_name: str,
        row_name: str,
        row_sync_type_config: dict[str, Any] | None,
        discovered: SourceSchema,
    ) -> None:
        _, reconcile, source_type, job_inputs = ENGINES_BY_NAME[engine_name]
        source = self._create_source(source_type, ExternalDataSource.AccessMethod.DIRECT, job_inputs)
        matched = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name=row_name,
            should_sync=True,
            sync_type_config=row_sync_type_config or {},
        )
        orders = ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.pk, name="orders", should_sync=True
        )

        stale_names = reconcile(source=source, source_schemas=[discovered], team_id=self.team.pk)

        assert stale_names == ["orders"]
        matched.refresh_from_db()
        orders.refresh_from_db()
        assert matched.deleted is False
        assert matched.table is not None
        assert matched.table.deleted is False
        assert matched.schema_metadata is not None
        assert matched.schema_metadata["source_table_name"] == "users"
        assert orders.deleted is True

        # Refresh and column-picker reprojection must agree on the live table's name.
        assert matched.table.name == row_name
        engine = get_direct_query_engine(engine_name)
        assert engine is not None
        engine.reproject_table(matched, source=source, enabled_columns=None)
        reconcile(source=source, source_schemas=[discovered], team_id=self.team.pk)
        matched.refresh_from_db()
        assert matched.table is not None
        assert matched.table.name == row_name
