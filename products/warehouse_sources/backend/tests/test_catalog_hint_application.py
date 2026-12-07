import uuid

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.utils import timezone

from products.warehouse_sources.backend.logic.catalog_hint_application import (
    apply_hints,
    apply_hints_to_synced_tables,
    decide,
)
from products.warehouse_sources.backend.logic.catalog_hints import hints_pending, hints_waiting
from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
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
            )

        apply_hints(self.team.pk, schema.id)

        annotations = {
            a.column_name: (a.description_source, a.description)
            for a in WarehouseColumnAnnotation.objects.for_team(self.team.pk).filter(table=table)
        }
        assert annotations == {
            "": (Source.CODE_DERIVED, "From code: table"),
            "status": (Source.CODE_DERIVED, "From code: status"),
            "amount": (Source.CANONICAL, "old"),
            "user_id": (Source.CODE_DERIVED, "From code: userId"),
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

    def test_a_curated_table_keeps_its_curated_descriptions_under_renamed_columns(self) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
        )
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=source,
            columns={name: {"clickhouse": "Nullable(String)"} for name in ("created", "custom_note")},
        )
        schema = ExternalDataSchema.objects.create(name="Customer", team_id=self.team.pk, source=source, table=table)
        for column in ("", "created", "custom_note"):
            WarehouseCatalogHint.objects.for_team(self.team.pk).create(
                team=self.team,
                source=source,
                table_name="Customer",
                column_name=column,
                description="From code.",
            )

        apply_hints(self.team.pk, schema.id)

        statuses = {
            h.column_name: (h.status, h.drop_reason) for h in WarehouseCatalogHint.objects.for_team(self.team.pk)
        }
        assert statuses == {
            "": ("dropped", "outranked"),
            "created": ("dropped", "outranked"),
            "custom_note": ("applied", ""),
        }

    def test_a_slow_run_never_writes_old_text_over_a_re_sent_hint(self) -> None:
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
            columns={"status": {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(name="orders", team_id=self.team.pk, source=source, table=table)
        hints = WarehouseCatalogHint.objects.for_team(self.team.pk)
        hint = hints.create(team=self.team, source=source, table_name="orders", column_name="", description="Old.")
        read_by_the_slow_run = list(hints.filter(id=hint.id))
        hints.filter(id=hint.id).update(description="New.", updated_at=timezone.now())

        def slow_run() -> None:
            with patch(
                "products.warehouse_sources.backend.logic.catalog_hint_application.waiting_hints",
                return_value=read_by_the_slow_run,
            ):
                apply_hints(self.team.pk, schema.id)

        def state() -> tuple[str, list[str]]:
            annotations = WarehouseColumnAnnotation.objects.for_team(self.team.pk).filter(table=table)
            return hints.get(id=hint.id).status, list(annotations.values_list("description", flat=True))

        slow_run()
        assert state() == ("pending", [])

        apply_hints(self.team.pk, schema.id)
        slow_run()
        assert state() == ("applied", ["New."])

    def test_a_hint_for_a_column_the_sync_skips_keeps_retrying_without_blocking_a_fast_return(self) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
        )
        WarehouseCatalogHint.objects.for_team(self.team.pk).create(
            team=self.team,
            source=source,
            table_name="orders",
            column_name="ssn",
            description="Social security number.",
            status="dropped",
            drop_reason="column_not_synced",
        )

        assert (hints_waiting(self.team.pk, source.id, "orders"), hints_pending(self.team.pk, source.id, "orders")) == (
            True,
            False,
        )

    def test_a_send_applies_only_the_new_hints_of_its_own_tables(self) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
        )
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        for name in ("orders", "payroll"):
            table = DataWarehouseTable.objects.create(
                name=f"postgres_{name}",
                format="Parquet",
                team=self.team,
                credential=credential,
                url_pattern="https://bucket.s3/data/*",
                external_data_source=source,
                # The column of the dropped hint exists now, but only the next sync looks at it again.
                columns={column: {"clickhouse": "Nullable(String)"} for column in ("status", "missing")},
            )
            ExternalDataSchema.objects.create(
                name=name, team_id=self.team.pk, source=source, table=table, initial_sync_complete=True
            )
        hints = WarehouseCatalogHint.objects.for_team(self.team.pk)
        for table_name, column, status in (
            ("orders", "status", "pending"),
            ("orders", "missing", "dropped"),
            ("payroll", "status", "pending"),
        ):
            hints.create(
                team=self.team,
                source=source,
                table_name=table_name,
                column_name=column,
                description="From code.",
                status=status,
                drop_reason="column_not_synced" if status == "dropped" else "",
            )

        apply_hints_to_synced_tables(self.team.pk, source.id, ["orders"])

        assert sorted(hints.values_list("table_name", "column_name", "status")) == [
            ("orders", "missing", "dropped"),
            ("orders", "status", "applied"),
            ("payroll", "status", "pending"),
        ]

    def test_a_column_name_longer_than_an_annotation_allows_is_dropped(self) -> None:
        source_name = "aB" * 134  # Snake case turns this 268-character name into a 401-character one.
        synced_name = NamingConvention.normalize_identifier(source_name)
        assert len(synced_name) > 400
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
        )
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        table = DataWarehouseTable.objects.create(
            name="postgres_wide",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=source,
            columns={synced_name: {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(name="wide", team_id=self.team.pk, source=source, table=table)
        hint = WarehouseCatalogHint.objects.for_team(self.team.pk).create(
            team=self.team, source=source, table_name="wide", column_name=source_name, description="From code."
        )

        apply_hints(self.team.pk, schema.id)

        hint.refresh_from_db()
        assert (hint.status, hint.drop_reason) == ("dropped", "column_not_synced")
