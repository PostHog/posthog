import dataclasses
from datetime import date
from typing import Any

from django.test import SimpleTestCase

from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionResult,
    DescribeSchemaResult,
    ListAccountsResult,
    PreviewResourceResult,
)
from products.warehouse_sources.backend.connector_gateway.source_models import (
    accounts_from_contract,
    accounts_to_contract,
    preview_from_contract,
    preview_to_contract,
    schema_from_contract,
    schema_to_contract,
    to_json_object,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.types import IncrementalFieldType

# A value for every field of `SourceSchema`. A new field must get a value here, so that the round trip covers it.
FULL_SCHEMA_VALUES: dict[str, Any] = {
    "name": "orders",
    "supports_incremental": True,
    "supports_append": True,
    "incremental_fields": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Timestamp,
            "nullable": False,
            "is_indexed": True,
            "recommended": True,
            "picked_by_model": False,
            "notes": ["Changes when a row is updated, so edited rows sync again."],
        }
    ],
    "row_count": 1200,
    "supports_webhooks": True,
    "webhook_only": True,
    "supports_cdc": True,
    "supports_xmin": True,
    "columns": [("id", "integer", False), ("note", "text", True)],
    "foreign_keys": [("customer_id", "customers", "id")],
    "description": "Customer orders",
    "source_catalog": "shop",
    "source_schema": "public",
    "source_table_name": "orders",
    "should_sync_default": False,
    "label": "Orders",
    "detected_primary_keys": ["id"],
    "rls_warning": "Row level security is on",
    "default_incremental_lookback_seconds": 86400,
    "schema_metadata": {"source_repository": "acme/shop", "nested": {"keys": [1, 2, None]}},
    "prefers_full_refresh": True,
    "declares_primary_keys": True,
    "resync_history_limit_days": 30,
}


def _through_the_wire[R: ActionResult](result: R) -> R:
    return type(result).model_validate_json(result.model_dump_json())


class TestSchemaConversion(SimpleTestCase):
    def test_the_values_cover_every_field_of_the_schema(self) -> None:
        assert {field.name for field in dataclasses.fields(SourceSchema)} == set(FULL_SCHEMA_VALUES)

    def test_a_schema_with_every_field_set_survives_the_wire(self) -> None:
        schema = SourceSchema(**FULL_SCHEMA_VALUES)

        wire = _through_the_wire(DescribeSchemaResult(source_schema=schema_to_contract(schema)))
        assert wire.source_schema is not None
        decoded = schema_from_contract(wire.source_schema)

        assert decoded == schema
        assert all(isinstance(column, tuple) for column in decoded.columns)
        assert all(isinstance(key, tuple) for key in decoded.foreign_keys)
        assert decoded.incremental_fields[0]["type"] is IncrementalFieldType.DateTime
        assert decoded.incremental_fields[0]["field_type"] is IncrementalFieldType.Timestamp

    def test_a_schema_with_only_the_required_fields_gets_the_defaults(self) -> None:
        schema = SourceSchema(name="events", supports_incremental=False, supports_append=False)

        assert schema_from_contract(schema_to_contract(schema)) == schema

    def test_an_incremental_field_keeps_the_keys_that_the_source_left_out_unset(self) -> None:
        field = {
            "label": "id",
            "type": IncrementalFieldType.Integer,
            "field": "id",
            "field_type": IncrementalFieldType.Integer,
        }
        schema = SourceSchema(name="t", supports_incremental=True, supports_append=True, incremental_fields=[field])  # type: ignore[list-item]

        assert schema_from_contract(schema_to_contract(schema)).incremental_fields == [field]


class TestOtherConversions(SimpleTestCase):
    def test_accounts_survive_the_wire(self) -> None:
        accounts = [
            IntegrationAccount(value="1", display_name="Main"),
            IntegrationAccount(
                value="2",
                display_name="Child",
                is_primary=True,
                badges=("Active", "Beta"),
                group="Parent",
                secondary_text="No. 2",
            ),
        ]

        wire = _through_the_wire(ListAccountsResult(accounts=accounts_to_contract(accounts)))

        assert accounts_from_contract(wire.accounts) == accounts

    def test_a_preview_survives_the_wire(self) -> None:
        preview = PreviewResult(
            rows=[{"id": 1, "tags": ["a"], "owner": None}],
            row_count=1,
            columns=[{"name": "id", "type": "integer"}],
            error=None,
        )

        wire = _through_the_wire(preview_to_contract(preview))

        assert isinstance(wire, PreviewResourceResult)
        assert preview_from_contract(wire) == preview

    def test_a_value_that_json_cannot_hold_becomes_its_text(self) -> None:
        preview = PreviewResult(rows=[{"day": date(2024, 1, 2)}], row_count=1, columns=[], error=None)

        assert preview_to_contract(preview).rows == [{"day": "2024-01-02"}]

    def test_a_metadata_value_that_is_an_enum_becomes_its_plain_value(self) -> None:
        assert to_json_object({"type": IncrementalFieldType.Date, "nested": [IncrementalFieldType.XID]}) == {
            "type": "date",
            "nested": ["xid"],
        }
