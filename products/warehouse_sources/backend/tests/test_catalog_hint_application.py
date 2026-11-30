import uuid

import pytest
from posthog.test.base import BaseTest

from products.warehouse_sources.backend.logic.catalog_hint_application import apply_hints, decide
from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.types import WarehouseColumnAnnotationDescriptionSource as Source


@pytest.mark.parametrize(
    "column_synced, existing_source, status, drop_reason",
    [
        (True, None, "applied", None),
        (True, Source.AI_GENERATED, "applied", None),
        (True, Source.CODE_DERIVED, "applied", None),
        (True, Source.CANONICAL, "dropped", "outranked"),
        (True, Source.USER_EDITED, "dropped", "outranked"),
        (False, None, "dropped", "column_not_synced"),
    ],
)
def test_decide(column_synced: bool, existing_source: str | None, status: str, drop_reason: str | None) -> None:
    outcome = decide(column_synced=column_synced, existing_source=existing_source)
    assert (outcome.status, outcome.drop_reason) == (status, drop_reason)


class TestApplyHints(BaseTest):
    def test_hints_become_code_derived_descriptions_below_curated_text(self) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
        )
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="postgres_orders",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=source,
            columns={name: {"clickhouse": "Nullable(String)"} for name in ("status", "amount", "user_id")},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders", team_id=self.team.pk, source=source, table=table
        )
        for column, origin in (("status", Source.AI_GENERATED), ("amount", Source.CANONICAL)):
            WarehouseColumnAnnotation.objects.for_team(self.team.pk).create(
                team=self.team, table=table, column_name=column, description="old", description_source=origin
            )
        for column in ("", "status", "amount", "userId", "missing"):
            WarehouseCatalogHint.objects.for_team(self.team.pk).create(
                team=self.team,
                source=source,
                table_name="public.orders",
                column_name=column,
                description=f"From code: {column or 'table'}",
                code_path="app/models.py",
                code_line=7,
            )

        apply_hints(self.team.pk, schema.id)

        annotations = {
            a.column_name: (a.description_source, a.description, a.code_ref)
            for a in WarehouseColumnAnnotation.objects.for_team(self.team.pk).filter(table=table)
        }
        ref = {"path": "app/models.py", "line": 7, "commit_sha": None}
        assert annotations == {
            "": (Source.CODE_DERIVED, "From code: table", ref),
            "status": (Source.CODE_DERIVED, "From code: status", ref),
            "amount": (Source.CANONICAL, "old", None),
            "user_id": (Source.CODE_DERIVED, "From code: userId", ref),
        }
        statuses = {
            h.column_name: (h.status, h.drop_reason) for h in WarehouseCatalogHint.objects.for_team(self.team.pk)
        }
        assert statuses == {
            "": ("applied", ""),
            "status": ("applied", ""),
            "amount": ("dropped", "outranked"),
            "userId": ("applied", ""),
            "missing": ("dropped", "column_not_synced"),
        }
