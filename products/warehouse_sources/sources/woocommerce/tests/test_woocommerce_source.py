import pytest
from unittest import mock

from products.warehouse_sources.sources.sdk import ResumableSourceManager, WebhookSourceManager
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver
from products.warehouse_sources.sources.woocommerce._config import WooCommerceSourceConfig
from products.warehouse_sources.sources.woocommerce.settings import (
    INCREMENTAL_FIELDS,
    SCHEMA_TO_WEBHOOK_RESOURCE,
    WEBHOOK_SCHEMA_NAMES,
    WEBHOOK_TOPICS,
)
from products.warehouse_sources.sources.woocommerce.source import WooCommerceSource

INCREMENTAL_ENDPOINTS = set(INCREMENTAL_FIELDS.keys())


def _make_inputs(schema_name: str, should_use_incremental_field: bool = False, last_value: object = None):
    return mock.MagicMock(
        schema_name=schema_name,
        team_id=123,
        job_id="job-1",
        should_use_incremental_field=should_use_incremental_field,
        db_incremental_field_last_value=last_value,
    )


class TestWooCommerceSource:
    def setup_method(self):
        self.source = WooCommerceSource()
        self.team_id = 123
        self.config = WooCommerceSourceConfig(
            store_url="https://example.com",
            consumer_key="ck_test",
            consumer_secret="cs_test",
        )

    @pytest.mark.parametrize(
        "status, schema_name, expected_valid, expected_message_fragment",
        [
            (200, None, True, None),
            (200, "orders", True, None),
            (401, None, False, "consumer key and secret"),
            (403, None, True, None),  # valid key without scope for the probe endpoint -> allowed at create
            (403, "orders", False, "blocked before it reached WooCommerce"),  # but rejected for a specific schema
            (404, None, False, "permalinks"),
            (500, None, False, "returned an error"),
            (None, None, False, "Couldn't reach your WooCommerce store"),  # connection error
        ],
    )
    @mock.patch("products.warehouse_sources.sources.woocommerce.source.validate_woocommerce_credentials")
    def test_validate_credentials(self, mock_validate, status, schema_name, expected_valid, expected_message_fragment):
        mock_validate.return_value = status

        is_valid, message = self.source.validate_credentials(self.config, self.team_id, schema_name=schema_name)

        assert is_valid is expected_valid
        if expected_message_fragment is None:
            assert message is None
        else:
            assert message is not None and expected_message_fragment in message
        mock_validate.assert_called_once_with("https://example.com", "ck_test", "cs_test", self.team_id)

    def test_validate_credentials_missing_fields(self):
        config = WooCommerceSourceConfig(store_url="", consumer_key="", consumer_secret="")
        is_valid, message = self.source.validate_credentials(config, self.team_id)

        assert is_valid is False
        assert message == "Missing WooCommerce credentials"

    def test_webhook_resource_map_covers_every_webhook_capable_schema(self):
        # The map is what routes an incoming delivery to a table; a schema missing from it is a
        # table that silently receives nothing.
        assert set(self.source.webhook_resource_map) == set(WEBHOOK_SCHEMA_NAMES)
        assert {f"{resource}.created" for resource in self.source.webhook_resource_map.values()} <= set(WEBHOOK_TOPICS)

    def test_webhook_template_verifies_the_woocommerce_signature_header(self):
        template = self.source.webhook_template

        assert template is not None
        assert template.type == "warehouse_source_webhook"
        assert "x-wc-webhook-signature" in template.code
        assert {field["key"] for field in template.inputs_schema} >= {"signing_secret", "schema_mapping", "source_id"}

    @pytest.mark.parametrize(
        "method_name, transport_name",
        [
            ("create_webhook", "create_woocommerce_webhook"),
            ("delete_webhook", "delete_woocommerce_webhook"),
            ("get_external_webhook_info", "get_woocommerce_webhook_info"),
        ],
    )
    def test_webhook_management_passes_the_store_credentials_through(self, method_name, transport_name):
        # The store URL and the key/secret pair are positional; swapping two of them would send
        # the consumer key as the secret and 401 on every store.
        with mock.patch(f"products.warehouse_sources.sources.woocommerce.source.{transport_name}") as mock_transport:
            getattr(self.source, method_name)(self.config, "https://ph.test/hook", self.team_id)

        mock_transport.assert_called_once_with(
            "https://example.com", "ck_test", "cs_test", self.team_id, "https://ph.test/hook"
        )

    def test_source_for_pipeline_keeps_polling_while_webhooks_are_not_active(self):
        result = SourceDriver(self.source, self.config).run("orders", [ScriptedResponse(json=[{"id": 1}])])

        assert result.raised is None
        assert result.rows == [{"id": 1}]
        assert result.paths == ["/wp-json/wc/v3/orders"]

    def test_source_for_pipeline_reads_pushed_rows_once_webhooks_are_active(self):
        # Once the schema is on webhook sync and its backfill has completed, the sync has to drain
        # the buffered deliveries instead of re-walking the REST API.
        manager = mock.MagicMock(spec=ResumableSourceManager)

        with (
            mock.patch("products.warehouse_sources.sources.woocommerce.source.woocommerce_source") as mock_source,
            mock.patch.object(WebhookSourceManager, "webhook_enabled", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(WebhookSourceManager, "get_items") as mock_get_items,
        ):
            mock_source.return_value = mock.MagicMock(name="orders", column_hints=None)
            response = self.source.source_for_pipeline(self.config, manager, _make_inputs("orders"))
            items = response.items()

        assert items is mock_get_items.return_value
        # Delta merge only dedupes across syncs, so the within-batch transformer must be wired up.
        assert mock_get_items.call_args.kwargs["table_transformer"] is not None

    def test_source_for_pipeline_never_consults_webhooks_for_a_polling_only_table(self):
        webhook_manager = mock.MagicMock(spec=WebhookSourceManager)
        webhook_manager.webhook_enabled = mock.AsyncMock(return_value=True)

        with mock.patch.object(WooCommerceSource, "get_webhook_source_manager", return_value=webhook_manager):
            result = SourceDriver(self.source, self.config).run("tax_rates", [ScriptedResponse(json=[{"id": 1}])])

        webhook_manager.webhook_enabled.assert_not_awaited()
        assert result.rows == [{"id": 1}]

    @pytest.mark.parametrize(
        "schema_name, status",
        [
            ("shipping_zones", 400),
            ("orders", 418),
        ],
    )
    def test_store_side_rejections_are_not_retried(self, schema_name, status):
        # A firewall or security plugin in front of the store answers with an HTML page, not a
        # WooCommerce JSON error, and answers the same way on every retry.
        result = SourceDriver(self.source, self.config).run(
            schema_name, [ScriptedResponse(status=status, body=b"<html><body>Request blocked</body></html>")]
        )

        assert result.raised is not None
        matches = [
            message
            for pattern, message in self.source.get_non_retryable_errors().items()
            if pattern in str(result.raised)
        ]
        assert len(matches) == 1
        assert "cs_test" not in str(result.raised)

    def test_webhook_resources_are_distinct(self):
        # Two schemas sharing a resource key would collide in `schema_mapping` and one table
        # would stop receiving deliveries entirely.
        assert len(set(SCHEMA_TO_WEBHOOK_RESOURCE.values())) == len(SCHEMA_TO_WEBHOOK_RESOURCE)
