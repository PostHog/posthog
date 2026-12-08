import dataclasses
from collections.abc import Callable
from datetime import date
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway import webhook_cdc_destination_codecs as wcd
from products.warehouse_sources.backend.connector_gateway.codecs import (
    _SCHEMA_BOOL_FIELDS,
    _SCHEMA_OPTIONAL_INT_FIELDS,
    _SCHEMA_OPTIONAL_STR_FIELDS,
    _SCHEMA_STR_FIELDS,
    SCHEMA_CHECKED_BY_HAND,
    HostChecks,
    decode_accounts,
    decode_connection_metadata,
    decode_credential_check,
    decode_endpoint_permissions,
    decode_host_checks,
    decode_optional_schema,
    decode_preview_result,
    decode_schema,
    decode_schemas,
    encode_accounts,
    encode_connection_metadata,
    encode_credential_check,
    encode_endpoint_permissions,
    encode_host_checks,
    encode_optional_schema,
    encode_preview_result,
    encode_schema,
    encode_schemas,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionResponse,
    MalformedPayload,
    decode_response,
    encode_response,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.types import IncrementalFieldType

# A value for every field of `SourceSchema`. A new field must get a value here, so that the round trip covers it.
_FULL_SCHEMA_VALUES: dict[str, Any] = {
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
}


_MALFORMED_RESULTS: list[tuple[str, Callable[[Any], Any], Any]] = [
    ("credential_check_not_object", decode_credential_check, [True, None]),
    ("credential_check_valid_not_bool", decode_credential_check, {"valid": "yes", "message": None}),
    ("credential_check_message_not_text", decode_credential_check, {"valid": True, "message": 5}),
    ("permissions_reason_not_text", decode_endpoint_permissions, {"orders": 3}),
    ("metadata_not_object", decode_connection_metadata, ["a"]),
    ("accounts_not_list", decode_accounts, {"value": "1"}),
    ("account_without_name", decode_accounts, [{"value": "1"}]),
    ("account_badges_not_text", decode_accounts, [{"value": "1", "display_name": "A", "badges": [1]}]),
    ("preview_row_not_object", decode_preview_result, {"rows": [1], "row_count": 1, "columns": []}),
    ("preview_count_is_bool", decode_preview_result, {"rows": [], "row_count": True, "columns": []}),
    ("host_checks_not_object", decode_host_checks, None),
    ("webhook_info_exists_not_bool", wcd.decode_webhook_info, {"exists": "yes"}),
    ("webhook_pending_inputs_not_text", wcd.decode_webhook_creation, {"success": True, "pending_inputs": [1]}),
    ("cdc_setup_fields_not_object", wcd.decode_cdc_setup, {"fields": None, "error": None}),
    ("cdc_cleanup_returns_a_value", wcd.decode_nothing, {"dropped": True}),
    ("destination_step_without_name", wcd.decode_destination_test_step, {"description": "Connect"}),
]


def _through_the_wire(result: Any) -> Any:
    """The result as the web process receives it: encoded into a response and decoded again."""
    response = ActionResponse(ok=True, result=result, error=None, duration_ms=1)
    return decode_response(encode_response(response)).result


class TestSchemaCodec(SimpleTestCase):
    def test_the_values_cover_every_field_of_the_schema(self) -> None:
        assert {field.name for field in dataclasses.fields(SourceSchema)} == set(_FULL_SCHEMA_VALUES)

    def test_the_decoder_checks_every_field_of_the_schema(self) -> None:
        checked = (
            _SCHEMA_STR_FIELDS
            | _SCHEMA_BOOL_FIELDS
            | _SCHEMA_OPTIONAL_STR_FIELDS
            | _SCHEMA_OPTIONAL_INT_FIELDS
            | SCHEMA_CHECKED_BY_HAND
        )

        assert {field.name for field in dataclasses.fields(SourceSchema)} == checked

    def test_a_schema_with_every_field_set_survives_the_wire(self) -> None:
        schema = SourceSchema(**_FULL_SCHEMA_VALUES)

        decoded = decode_schema(_through_the_wire(encode_schema(schema)))

        assert decoded == schema
        assert decoded.columns == [("id", "integer", False), ("note", "text", True)]
        assert all(isinstance(column, tuple) for column in decoded.columns)
        assert all(isinstance(key, tuple) for key in decoded.foreign_keys)
        assert decoded.incremental_fields[0]["type"] is IncrementalFieldType.DateTime
        assert decoded.incremental_fields[0]["field_type"] is IncrementalFieldType.Timestamp

    def test_a_schema_with_only_the_required_fields_gets_the_defaults(self) -> None:
        schema = SourceSchema(name="events", supports_incremental=False, supports_append=False)

        assert decode_schema(_through_the_wire(encode_schema(schema))) == schema

    def test_the_schema_list_keeps_its_order(self) -> None:
        schemas = [
            SourceSchema(name=name, supports_incremental=False, supports_append=False) for name in ("b", "a", "c")
        ]

        assert decode_schemas(_through_the_wire(encode_schemas(schemas))) == schemas

    def test_a_missing_optional_schema_is_none(self) -> None:
        assert decode_optional_schema(_through_the_wire(encode_optional_schema(None))) is None

    def test_a_field_that_this_version_does_not_know_is_ignored(self) -> None:
        payload = encode_schema(SourceSchema(name="events", supports_incremental=False, supports_append=False))
        assert isinstance(payload, dict)

        assert decode_schema({**payload, "added_by_a_later_version": 1}).name == "events"

    @parameterized.expand(
        [
            ("not_an_object", ["events"]),
            ("missing_name", {"supports_incremental": False, "supports_append": False}),
            ("unknown_incremental_type", {**_FULL_SCHEMA_VALUES, "incremental_fields": [{"type": "money"}]}),
            ("columns_not_lists", {**_FULL_SCHEMA_VALUES, "columns": ["id"]}),
            ("empty_column", {**_FULL_SCHEMA_VALUES, "columns": [[]]}),
            ("column_nullable_not_bool", {**_FULL_SCHEMA_VALUES, "columns": [["id", "integer", "false"]]}),
            ("foreign_key_too_short", {**_FULL_SCHEMA_VALUES, "foreign_keys": [["a", "b"]]}),
            ("flag_as_text", {**_FULL_SCHEMA_VALUES, "supports_incremental": "false"}),
            ("row_count_as_bool", {**_FULL_SCHEMA_VALUES, "row_count": True}),
            ("primary_keys_not_text", {**_FULL_SCHEMA_VALUES, "detected_primary_keys": [1]}),
            ("metadata_as_list", {**_FULL_SCHEMA_VALUES, "schema_metadata": []}),
            ("name_as_number", {**_FULL_SCHEMA_VALUES, "name": 3}),
        ]
    )
    def test_a_malformed_schema_is_refused(self, _name: str, payload: Any) -> None:
        with self.assertRaises(MalformedPayload):
            decode_schema(payload)


class TestResultCodecs(SimpleTestCase):
    @parameterized.expand(
        [
            ("valid", encode_credential_check, decode_credential_check, (True, None)),
            ("rejected", encode_credential_check, decode_credential_check, (False, "Invalid password")),
            ("no_permissions", encode_endpoint_permissions, decode_endpoint_permissions, {"orders": None, "x": "no"}),
            ("no_endpoints", encode_endpoint_permissions, decode_endpoint_permissions, {}),
            ("metadata", encode_connection_metadata, decode_connection_metadata, {"version": "16.2", "ssl": True}),
            ("no_metadata", encode_connection_metadata, decode_connection_metadata, None),
            (
                "accounts",
                encode_accounts,
                decode_accounts,
                [
                    IntegrationAccount(value="1", display_name="Main"),
                    IntegrationAccount(
                        value="2",
                        display_name="Child",
                        is_primary=True,
                        badges=("Active", "Beta"),
                        group="Parent",
                        secondary_text="No. 2",
                    ),
                ],
            ),
            ("no_accounts", encode_accounts, decode_accounts, []),
            (
                "preview",
                encode_preview_result,
                decode_preview_result,
                PreviewResult(
                    rows=[{"id": 1, "tags": ["a"], "owner": None}],
                    row_count=1,
                    columns=[{"name": "id", "type": "integer"}],
                    error=None,
                ),
            ),
            (
                "failed_preview",
                encode_preview_result,
                decode_preview_result,
                PreviewResult(rows=[], row_count=0, columns=[], error="could not reach host"),
            ),
            (
                "both_host_checks",
                encode_host_checks,
                decode_host_checks,
                HostChecks(ssh_tunnel=(True, None), host=(False, "Host not allowed")),
            ),
            (
                "ssh_failed_first",
                encode_host_checks,
                decode_host_checks,
                HostChecks(ssh_tunnel=(False, "SSH tunnel host is required"), host=None),
            ),
            ("no_ssh_check", encode_host_checks, decode_host_checks, HostChecks(ssh_tunnel=None, host=(True, None))),
            ("no_webhook", wcd.encode_webhook_info, wcd.decode_webhook_info, None),
            (
                "webhook_info",
                wcd.encode_webhook_info,
                wcd.decode_webhook_info,
                ExternalWebhookInfo(
                    exists=True,
                    url="https://hooks.example.com/1",
                    enabled_events=["charge.succeeded"],
                    status="enabled",
                    description="PostHog",
                    created_at="2026-01-02T00:00:00Z",
                    api_version="2024-06-20",
                    error=None,
                ),
            ),
            (
                "webhook_created_with_pending_inputs",
                wcd.encode_webhook_creation,
                wcd.decode_webhook_creation,
                WebhookCreationResult(
                    success=True, extra_inputs={"signing_secret": "whsec_fake"}, pending_inputs=["api_key"]
                ),
            ),
            (
                "webhook_sync_failed",
                wcd.encode_webhook_sync,
                wcd.decode_webhook_sync,
                WebhookSyncResult(success=False, error="Missing scope"),
            ),
            (
                "webhook_deleted",
                wcd.encode_webhook_deletion,
                wcd.decode_webhook_deletion,
                WebhookDeletionResult(success=True),
            ),
            (
                "webhook_inputs_updated",
                wcd.encode_webhook_inputs_updated,
                wcd.decode_webhook_inputs_updated,
                (False, "Bad"),
            ),
            (
                "cdc_prerequisites",
                wcd.encode_cdc_prerequisites,
                wcd.decode_cdc_prerequisites,
                ["wal_level is not logical"],
            ),
            ("cdc_status", wcd.encode_cdc_fields, wcd.decode_cdc_fields, {"slot_exists": True, "lag_bytes": 12}),
            (
                "cdc_setup_failed",
                wcd.encode_cdc_setup,
                wcd.decode_cdc_setup,
                ({"cdc_slot_name": "posthog_slot"}, "Permission denied"),
            ),
            ("cdc_cleanup", wcd.encode_nothing, wcd.decode_nothing, None),
            ("destination_usable", wcd.encode_destination_check, wcd.decode_destination_check, None),
            ("destination_failed", wcd.encode_destination_check, wcd.decode_destination_check, "auth_failed"),
            (
                "destination_step_ran",
                wcd.encode_destination_test_step,
                wcd.decode_destination_test_step,
                DestinationTestStep(
                    name="Connect",
                    description="Connect to the database",
                    result=DestinationTestStepResult(status="Failed", message="Timed out"),
                ),
            ),
            (
                "destination_step_not_run",
                wcd.encode_destination_test_step,
                wcd.decode_destination_test_step,
                DestinationTestStep(name="Connect", description="Connect to the database", result=None),
            ),
        ]
    )
    def test_a_result_survives_the_wire(
        self, _name: str, encode: Callable[[Any], Any], decode: Callable[[Any], Any], value: Any
    ) -> None:
        assert decode(_through_the_wire(encode(value))) == value

    def test_a_value_that_json_cannot_hold_becomes_its_text(self) -> None:
        result = PreviewResult(rows=[{"day": date(2024, 1, 2)}], row_count=1, columns=[], error=None)

        assert decode_preview_result(_through_the_wire(encode_preview_result(result))).rows == [{"day": "2024-01-02"}]

    @parameterized.expand(_MALFORMED_RESULTS)
    def test_a_malformed_result_is_refused(self, _name: str, decode: Callable[[Any], Any], payload: Any) -> None:
        with self.assertRaises(MalformedPayload):
            decode(payload)
