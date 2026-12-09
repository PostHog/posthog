from posthog.test.base import APIBaseTest

from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable


class TestWarehouseColumnStatistics(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        self.table = DataWarehouseTable.objects.create(
            name="stripe_charges",
            format="Parquet",
            team=self.team,
            credential=self.credential,
            url_pattern="https://bucket.s3/data/*",
        )

    def _url(self, suffix: str = "") -> str:
        return f"/api/projects/{self.team.pk}/warehouse_column_statistics/{suffix}"

    def _make_stat(self, table: DataWarehouseTable, column_name: str, **kwargs) -> WarehouseColumnStatistics:
        return WarehouseColumnStatistics.objects.for_team(self.team.pk).create(
            team=self.team, table=table, column_name=column_name, **kwargs
        )

    def test_list_filters_by_table_id(self):
        other_table = DataWarehouseTable.objects.create(
            name="stripe_customers",
            format="Parquet",
            team=self.team,
            credential=self.credential,
            url_pattern="https://bucket.s3/data/*",
        )
        self._make_stat(self.table, "amount", row_count=100, null_count=5, null_fraction=0.05, min_value="1")
        self._make_stat(other_table, "email", row_count=50)

        response = self.client.get(self._url(f"?table_id={self.table.id}"))
        assert response.status_code == 200, response.json()
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["column_name"] == "amount"
        assert results[0]["row_count"] == 100
        assert results[0]["null_fraction"] == 0.05
        assert results[0]["min_value"] == "1"

    def test_invalid_table_id_returns_empty_not_500(self):
        # A malformed table_id must not 500 (ValueError from the UUID cast) — it should filter to nothing.
        self._make_stat(self.table, "amount", row_count=1)
        response = self.client.get(self._url("?table_id=not-a-uuid"))
        assert response.status_code == 200, response.json()
        assert response.json()["results"] == []

    def test_read_only_rejects_writes(self):
        # Statistics are system-owned: the endpoint must never accept create/update/delete.
        stat = self._make_stat(self.table, "amount", row_count=1)
        assert self.client.post(self._url(), {"table": str(self.table.id), "column_name": "x"}).status_code == 405
        assert self.client.patch(self._url(f"{stat.id}/"), {"row_count": 9}).status_code == 405
        assert self.client.delete(self._url(f"{stat.id}/")).status_code == 405

    def test_list_and_retrieve_hide_deselected_columns(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            external_data_source=source,
            url_pattern="https://bucket.s3/data/*",
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            table=table,
            enabled_columns=["id", "created"],
            should_sync=True,
        )
        id_stat = self._make_stat(table, "id", row_count=10, min_value="cus_1", max_value="cus_9", has_min_max=True)
        email_stat = self._make_stat(
            table, "email", row_count=10, min_value="alice@example.com", max_value="zoe@example.com", has_min_max=True
        )
        dropped_stat = self._make_stat(
            table, "phone", row_count=10, min_value="+15550001111", max_value="+15559999999", has_min_max=True
        )

        list_response = self.client.get(self._url(f"?table_id={table.id}"))
        assert list_response.status_code == 200, list_response.json()
        assert [row["column_name"] for row in list_response.json()["results"]] == ["id"]

        assert self.client.get(self._url(f"{id_stat.id}/")).status_code == 200
        assert self.client.get(self._url(f"{email_stat.id}/")).status_code == 404
        assert self.client.get(self._url(f"{dropped_stat.id}/")).status_code == 404

    def test_list_retrieve_and_facade_suppress_bounds_for_masked_columns(self) -> None:
        from products.warehouse_sources.backend.facade.api import list_column_statistics

        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            external_data_source=source,
            url_pattern="https://bucket.s3/data/*",
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            table=table,
            masked_columns=["email"],
            should_sync=True,
        )
        self._make_stat(table, "id", row_count=10, min_value="cus_1", max_value="cus_9", has_min_max=True)
        email_stat = self._make_stat(
            table,
            "email",
            row_count=10,
            null_fraction=0.1,
            min_value="alice@example.com",
            max_value="zoe@example.com",
            has_min_max=True,
        )

        list_response = self.client.get(self._url(f"?table_id={table.id}"))
        assert list_response.status_code == 200, list_response.json()
        by_name = {row["column_name"]: row for row in list_response.json()["results"]}
        assert by_name["id"]["min_value"] == "cus_1"
        assert by_name["id"]["has_min_max"] is True
        assert by_name["email"]["min_value"] is None
        assert by_name["email"]["max_value"] is None
        assert by_name["email"]["has_min_max"] is False
        assert by_name["email"]["null_fraction"] == 0.1

        detail_response = self.client.get(self._url(f"{email_stat.id}/"))
        assert detail_response.status_code == 200, detail_response.json()
        assert detail_response.json()["min_value"] is None
        assert detail_response.json()["max_value"] is None
        assert detail_response.json()["has_min_max"] is False

        facade_by_name = {stat.column_name: stat for stat in list_column_statistics(self.team.pk)}
        assert facade_by_name["id"].min_value == "cus_1"
        assert facade_by_name["email"].min_value is None
        assert facade_by_name["email"].max_value is None

    def test_colliding_underscore_stat_keys_preserve_identity_and_discard_ambiguous_legacy_rows(self) -> None:
        from products.warehouse_sources.backend.facade.api import list_column_statistics
        from products.warehouse_sources.backend.models.column_statistics import (
            delete_stale_column_statistics,
            stat_column_storage_key,
        )

        assert stat_column_storage_key("_email") == "_email"
        assert stat_column_storage_key("___email") == "___email"

        source = ExternalDataSource.objects.create(team=self.team, source_type="Postgres")
        table = DataWarehouseTable.objects.create(
            name="postgres_contacts_stats",
            format="DeltaS3Wrapper",
            team=self.team,
            external_data_source=source,
            url_pattern="https://bucket.s3/data/*",
            columns={
                "id": {"clickhouse": "String"},
                "_email": {"clickhouse": "Nullable(String)"},
                "___email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="contacts_stats",
            table=table,
            enabled_columns=["id", "Email"],
            should_sync=False,
            sync_type_config={
                "column_source_names": {"id": "id", "_email": "Email", "___email": "EMAIL"},
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "Email", "data_type": "string", "is_nullable": True},
                        {"name": "EMAIL", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )
        self._make_stat(table, "id", row_count=10, min_value="1", max_value="10", has_min_max=True)
        # Legacy single row keyed under `_email` when `___email` had no separate row is ambiguous and must be discarded.
        legacy_alias_stat = self._make_stat(
            table,
            "_email",
            row_count=10,
            min_value="deselected_min@example.com",
            max_value="deselected_max@example.com",
            has_min_max=True,
        )

        list_response = self.client.get(self._url(f"?table_id={table.id}"))
        assert list_response.status_code == 200, list_response.json()
        assert [row["column_name"] for row in list_response.json()["results"]] == ["id"]
        assert self.client.get(self._url(f"{legacy_alias_stat.id}/")).status_code == 404
        assert [stat.column_name for stat in list_column_statistics(self.team.pk) if stat.table_id == table.id] == [
            "id"
        ]

        # Adding a `___email` companion row alone must NOT unhide the existing legacy `_email` row.
        exact_deselected_stat = self._make_stat(
            table,
            "___email",
            row_count=10,
            min_value="deselected_min@example.com",
            max_value="deselected_max@example.com",
            has_min_max=True,
        )
        with_companion_list = self.client.get(self._url(f"?table_id={table.id}"))
        assert with_companion_list.status_code == 200, with_companion_list.json()
        assert [row["column_name"] for row in with_companion_list.json()["results"]] == ["id"]
        assert self.client.get(self._url(f"{legacy_alias_stat.id}/")).status_code == 404
        assert self.client.get(self._url(f"{exact_deselected_stat.id}/")).status_code == 404
        assert [stat.column_name for stat in list_column_statistics(self.team.pk) if stat.table_id == table.id] == [
            "id"
        ]

        # Once `___email` is gone from the table and invalidated, an incremental fold (only bumping
        # `computed_at`) still cannot unhide `_email`, whereas a fresh full scan (`full_scan_at`) can.
        from datetime import timedelta

        from django.utils import timezone

        invalidated_at = timezone.now()
        table.columns = {"id": {"clickhouse": "String"}, "_email": {"clickhouse": "Nullable(String)"}}
        table.save(update_fields=["columns"])
        schema.sync_type_config = {
            **schema.sync_type_config,
            "materialization_invalidated_at": invalidated_at.isoformat(),
        }
        schema.save(update_fields=["sync_type_config"])

        legacy_alias_stat.computed_at = invalidated_at + timedelta(seconds=5)
        legacy_alias_stat.full_scan_at = invalidated_at - timedelta(seconds=5)
        legacy_alias_stat.save(update_fields=["computed_at", "full_scan_at"])
        assert [
            row["column_name"] for row in self.client.get(self._url(f"?table_id={table.id}")).json()["results"]
        ] == ["id"]
        assert self.client.get(self._url(f"{legacy_alias_stat.id}/")).status_code == 404

        legacy_alias_stat.full_scan_at = invalidated_at + timedelta(seconds=10)
        legacy_alias_stat.computed_at = invalidated_at + timedelta(seconds=10)
        legacy_alias_stat.min_value = "selected_min@example.com"
        legacy_alias_stat.max_value = "selected_max@example.com"
        legacy_alias_stat.save(update_fields=["full_scan_at", "computed_at", "min_value", "max_value"])
        exact_list = self.client.get(self._url(f"?table_id={table.id}"))
        assert exact_list.status_code == 200, exact_list.json()
        assert [row["column_name"] for row in exact_list.json()["results"]] == ["_email", "id"]
        assert self.client.get(self._url(f"{legacy_alias_stat.id}/")).status_code == 200
        assert self.client.get(self._url(f"{exact_deselected_stat.id}/")).status_code == 404
        assert sorted(
            stat.column_name for stat in list_column_statistics(self.team.pk) if stat.table_id == table.id
        ) == ["_email", "id"]

        # Deleting stale statistics when `___email` is removed also drops any legacy-colliding `_email` row.
        delete_stale_column_statistics(
            self.team.pk,
            table.id,
            retained_columns=["id", "_email"],
            removed_columns=["___email"],
        )
        remaining = list(
            WarehouseColumnStatistics.objects.for_team(self.team.pk)
            .filter(table=table)
            .values_list("column_name", flat=True)
        )
        assert remaining == ["id"]

    def test_shortened_long_column_stat_keys_are_redacted_and_cleared_when_masked(self) -> None:
        from products.warehouse_sources.backend.facade.api import list_column_statistics
        from products.warehouse_sources.backend.models.column_statistics import (
            clear_masked_column_bounds,
            stat_column_storage_key,
        )

        long_col = "deeply_nested_field_" * 25
        short_key = stat_column_storage_key(long_col)
        assert len(long_col) > 400
        assert len(short_key) == 400

        source = ExternalDataSource.objects.create(team=self.team, source_type="Postgres")
        table = DataWarehouseTable.objects.create(
            name="postgres_long_cols",
            format="DeltaS3Wrapper",
            team=self.team,
            external_data_source=source,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"clickhouse": "String"}, long_col: {"clickhouse": "Nullable(String)"}},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="long_cols",
            table=table,
            masked_columns=[long_col],
            should_sync=True,
        )
        stat = self._make_stat(
            table,
            short_key,
            row_count=10,
            min_value="secret_a@example.com",
            max_value="secret_z@example.com",
            has_min_max=True,
        )

        list_response = self.client.get(self._url(f"?table_id={table.id}"))
        assert list_response.status_code == 200, list_response.json()
        assert len(list_response.json()["results"]) == 1
        assert list_response.json()["results"][0]["min_value"] is None
        assert list_response.json()["results"][0]["max_value"] is None
        assert list_response.json()["results"][0]["has_min_max"] is False

        detail_response = self.client.get(self._url(f"{stat.id}/"))
        assert detail_response.status_code == 200
        assert detail_response.json()["min_value"] is None
        assert detail_response.json()["max_value"] is None

        facade_rows = [row for row in list_column_statistics(self.team.pk) if row.table_id == table.id]
        assert len(facade_rows) == 1
        assert facade_rows[0].min_value is None
        assert facade_rows[0].max_value is None

        clear_masked_column_bounds(self.team.pk, table.id, [long_col])
        stat.refresh_from_db()
        assert stat.has_min_max is False
        assert stat.min_value is None
        assert stat.max_value is None

    def test_shortened_key_colliding_with_literal_column_is_discarded_and_deleted(self) -> None:
        from products.warehouse_sources.backend.facade.api import list_column_statistics
        from products.warehouse_sources.backend.models.column_statistics import (
            delete_stale_column_statistics,
            stat_column_storage_key,
        )

        long_col = "deeply_nested_field_" * 25
        short_key = stat_column_storage_key(long_col)

        source = ExternalDataSource.objects.create(team=self.team, source_type="Postgres")
        table = DataWarehouseTable.objects.create(
            name="postgres_short_key_collision",
            format="DeltaS3Wrapper",
            team=self.team,
            external_data_source=source,
            url_pattern="https://bucket.s3/data/*",
            columns={
                "id": {"clickhouse": "String"},
                long_col: {"clickhouse": "Nullable(String)"},
                short_key: {"clickhouse": "Nullable(String)"},
            },
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="short_key_collision",
            table=table,
            enabled_columns=["id", short_key],
            should_sync=False,
        )
        self._make_stat(table, "id", row_count=10, min_value="1", max_value="10", has_min_max=True)
        colliding_stat = self._make_stat(
            table,
            short_key,
            row_count=10,
            min_value="long_secret_a",
            max_value="long_secret_z",
            has_min_max=True,
        )

        list_response = self.client.get(self._url(f"?table_id={table.id}"))
        assert list_response.status_code == 200, list_response.json()
        assert [row["column_name"] for row in list_response.json()["results"]] == ["id"]
        assert self.client.get(self._url(f"{colliding_stat.id}/")).status_code == 404
        assert [stat.column_name for stat in list_column_statistics(self.team.pk) if stat.table_id == table.id] == [
            "id"
        ]

        delete_stale_column_statistics(
            self.team.pk,
            table.id,
            retained_columns=["id", short_key],
            removed_columns=[long_col],
        )
        remaining = list(
            WarehouseColumnStatistics.objects.for_team(self.team.pk)
            .filter(table=table)
            .values_list("column_name", flat=True)
        )
        assert remaining == ["id"]

    def test_concurrently_inserted_masked_stat_row_cannot_bypass_redaction(self) -> None:
        from unittest import mock

        from products.warehouse_sources.backend.facade.api import (
            visible_stat_columns_by_table as real_visible_stat_columns_by_table,
        )
        from products.warehouse_sources.backend.facade.contracts import ColumnStatisticsVisibility

        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        table = DataWarehouseTable.objects.create(
            name="stripe_concurrent_stats",
            format="DeltaS3Wrapper",
            team=self.team,
            external_data_source=source,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            table=table,
            masked_columns=["email"],
            should_sync=True,
        )
        self._make_stat(table, "id", row_count=10, min_value="cus_1", max_value="cus_9", has_min_max=True)

        def classify_then_insert(team_id: int, stat_rows: list) -> ColumnStatisticsVisibility:
            result = real_visible_stat_columns_by_table(team_id, stat_rows)
            self._make_stat(
                table,
                "email",
                row_count=10,
                min_value="plain_a@example.com",
                max_value="plain_z@example.com",
                has_min_max=True,
            )
            return result

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.column_statistics.visible_stat_columns_by_table",
            side_effect=classify_then_insert,
        ):
            response = self.client.get(self._url(f"?table_id={table.id}"))

        assert response.status_code == 200, response.json()
        assert [row["column_name"] for row in response.json()["results"]] == ["id"]

    def test_detail_and_limited_list_bound_classification_work(self) -> None:
        from unittest import mock

        from products.warehouse_sources.backend.facade.api import (
            visible_stat_columns_by_table as real_visible_stat_columns_by_table,
        )
        from products.warehouse_sources.backend.facade.contracts import ColumnStatisticsVisibility

        other_table = DataWarehouseTable.objects.create(
            name="stripe_other_bounded",
            format="Parquet",
            team=self.team,
            credential=self.credential,
            url_pattern="https://bucket.s3/other/*",
        )
        target_stat = self._make_stat(self.table, "col_000", row_count=10, min_value="a", max_value="z")
        for idx in range(1, 130):
            self._make_stat(other_table, f"col_{idx:03d}", row_count=10)

        classified_counts: list[int] = []

        def spy_classify(team_id: int, stat_rows: list) -> ColumnStatisticsVisibility:
            classified_counts.append(len(stat_rows))
            return real_visible_stat_columns_by_table(team_id, stat_rows)

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.column_statistics.visible_stat_columns_by_table",
            side_effect=spy_classify,
        ):
            detail_response = self.client.get(self._url(f"{target_stat.id}/"))
            assert detail_response.status_code == 200, detail_response.json()
            assert classified_counts == [1]

            classified_counts.clear()
            list_response = self.client.get(self._url("?limit=1"))
            assert list_response.status_code == 200, list_response.json()
            assert len(list_response.json()["results"]) == 1
            assert list_response.json()["next"] is not None
            # Only the first bounded chunk (100 rows) is classified, not all 130 project rows.
            assert sum(classified_counts) == 100
