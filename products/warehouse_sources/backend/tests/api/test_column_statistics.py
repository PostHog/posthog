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
