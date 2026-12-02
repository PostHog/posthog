import uuid
from collections.abc import Callable
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.data_warehouse.backend.mysql_helpers import reconcile_mysql_schemas
from products.data_warehouse.backend.postgres_helpers import reconcile_postgres_schemas
from products.data_warehouse.backend.snowflake_helpers import reconcile_snowflake_schemas
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_management import SourceSchema
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

ReconcileFn = Callable[..., list[str]]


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
            (
                "postgres",
                reconcile_postgres_schemas,
                ExternalDataSourceType.POSTGRES,
                {"host": "localhost", "port": 5432, "schema": "public"},
            ),
            (
                "snowflake",
                reconcile_snowflake_schemas,
                ExternalDataSourceType.SNOWFLAKE,
                {"database": "ANALYTICS", "schema": "PUBLIC"},
            ),
        ]
    )
    def test_updates_rows_in_ascending_id_order_regardless_of_input_order(
        self,
        _name: str,
        reconcile: ReconcileFn,
        source_type: ExternalDataSourceType,
        job_inputs: dict[str, Any],
    ) -> None:
        # Two concurrent refreshes touching an overlapping set of these rows must take their row
        # locks in the same order, or they can deadlock (seen in production: "deadlock detected
        # ... while updating tuple ... in relation posthog_externaldataschema"). The source
        # database's own catalog query doesn't guarantee row order, so `source_schemas` can arrive
        # in a different order on each call. The reconcile must impose its own stable order
        # rather than following it.
        source = self._create_source(source_type, ExternalDataSource.AccessMethod.WAREHOUSE, job_inputs)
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

        assert saved_names == ["table_a", "table_b"]

    @parameterized.expand(
        [
            (
                "mysql",
                reconcile_mysql_schemas,
                ExternalDataSourceType.MYSQL,
                {"host": "localhost", "port": 3306, "database": "app_db", "schema": "app_db"},
                SourceSchema(
                    name="app_db.users",
                    supports_incremental=False,
                    supports_append=False,
                    columns=[("id", "int", False)],
                    source_schema="app_db",
                    source_table_name="users",
                ),
            ),
            (
                "snowflake",
                reconcile_snowflake_schemas,
                ExternalDataSourceType.SNOWFLAKE,
                {"database": "ANALYTICS", "schema": "PUBLIC"},
                SourceSchema(
                    name="PUBLIC.users",
                    supports_incremental=False,
                    supports_append=False,
                    columns=[("id", "NUMBER", False)],
                    source_catalog="ANALYTICS",
                    source_schema="PUBLIC",
                    source_table_name="users",
                ),
            ),
        ]
    )
    def test_direct_query_keeps_bare_row_matched_by_qualified_discovered_name(
        self,
        _name: str,
        reconcile: ReconcileFn,
        source_type: ExternalDataSourceType,
        job_inputs: dict[str, Any],
        discovered: SourceSchema,
    ) -> None:
        source = self._create_source(source_type, ExternalDataSource.AccessMethod.DIRECT, job_inputs)
        users = ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.pk, name="users", should_sync=True
        )
        orders = ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.pk, name="orders", should_sync=True
        )

        stale_names = reconcile(source=source, source_schemas=[discovered], team_id=self.team.pk)

        assert stale_names == ["orders"]
        users.refresh_from_db()
        orders.refresh_from_db()
        assert users.deleted is False
        assert users.table is not None
        assert users.table.deleted is False
        assert orders.deleted is True
