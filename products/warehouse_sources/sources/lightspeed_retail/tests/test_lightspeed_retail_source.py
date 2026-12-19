import datetime

import pytest
from unittest import mock

from products.warehouse_sources.sources.lightspeed_retail._config import LightspeedRetailSourceConfig
from products.warehouse_sources.sources.lightspeed_retail.constants import (
    LIGHTSPEED_RETAIL_API_VERSION_2_0,
    LIGHTSPEED_RETAIL_API_VERSION_2026_01,
    LIGHTSPEED_RETAIL_API_VERSION_2026_07,
)
from products.warehouse_sources.sources.lightspeed_retail.source import LightspeedRetailSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network


class TestLightspeedRetailSource:
    def setup_method(self):
        self.source = LightspeedRetailSource()
        self.team_id = 123
        self.config = LightspeedRetailSourceConfig(domain_prefix="mystore", api_token="api-token")

    def test_domain_prefix_is_a_connection_host_field(self):
        # The stored token is sent to the host derived from domain_prefix, so
        # retargeting it must force re-entry of the secret.
        assert self.source.connection_host_fields == ["domain_prefix"]

    @pytest.mark.parametrize(
        "version, expected_sunset",
        [
            (LIGHTSPEED_RETAIL_API_VERSION_2_0, None),
            (LIGHTSPEED_RETAIL_API_VERSION_2026_01, datetime.date(2027, 1, 1)),
        ],
    )
    def test_deprecated_api_version_metadata(self, version, expected_sunset):
        # Drives the in-product warning and the source-level repin migration.
        deprecation = self.source.get_version_deprecation(version)
        assert deprecation is not None
        assert deprecation.sunset_at == expected_sunset
        assert self.source.get_version_deprecation(LIGHTSPEED_RETAIL_API_VERSION_2026_07) is None

    @pytest.mark.parametrize(
        "api_version, lists_purchase_orders",
        [
            (None, True),
            (LIGHTSPEED_RETAIL_API_VERSION_2026_07, True),
            (LIGHTSPEED_RETAIL_API_VERSION_2026_01, False),
            (LIGHTSPEED_RETAIL_API_VERSION_2_0, False),
        ],
    )
    def test_get_schemas_hides_endpoints_the_pinned_version_does_not_serve(
        self, api_version: str | None, lists_purchase_orders: bool
    ) -> None:
        names = {schema.name for schema in self.source.get_schemas(self.config, self.team_id, api_version=api_version)}

        purchase_order_tables = {"purchase_orders", "purchase_order_line_items", "purchase_order_deliveries"}
        assert purchase_order_tables <= names if lists_purchase_orders else not purchase_order_tables & names
        assert {"sales", "tags", "price_book_products"} <= names

    @pytest.mark.parametrize(
        "mock_return, expected_valid, expected_message",
        [
            (True, True, None),
            (False, False, "Invalid Lightspeed Retail credentials"),
        ],
    )
    def test_validate_credentials(self, mock_return: bool, expected_valid: bool, expected_message: str | None) -> None:
        status = 200 if mock_return else 401
        with scripted_network([ScriptedResponse(status=status)]) as network:
            is_valid, error_message = self.source.validate_credentials(self.config, self.team_id)

        assert is_valid is expected_valid
        assert error_message == expected_message
        # An unpinned source probes the default version.
        assert len(network.requests_log) == 1
        assert network.requests_log[0].path == f"/api/{LIGHTSPEED_RETAIL_API_VERSION_2026_07}/outlets"
        assert network.requests_log[0].headers["authorization"] == "Bearer api-token"

    @mock.patch("products.warehouse_sources.sources.lightspeed_retail.source.lightspeed_retail_source")
    def test_source_for_pipeline_plumbs_arguments(self, mock_lightspeed_source):
        inputs = mock.MagicMock()
        inputs.schema_name = "sales"
        inputs.should_use_incremental_field = True
        inputs.db_incremental_field_last_value = 999
        inputs.api_version = LIGHTSPEED_RETAIL_API_VERSION_2026_01
        manager = mock.MagicMock()

        self.source.source_for_pipeline(self.config, manager, inputs)

        mock_lightspeed_source.assert_called_once()
        kwargs = mock_lightspeed_source.call_args.kwargs
        assert kwargs["domain_prefix"] == "mystore"
        assert kwargs["api_token"] == "api-token"
        assert kwargs["endpoint"] == "sales"
        assert kwargs["team_id"] is inputs.team_id
        assert kwargs["job_id"] is inputs.job_id
        assert kwargs["resumable_source_manager"] is manager
        assert kwargs["should_use_incremental_field"] is True
        assert kwargs["db_incremental_field_last_value"] == 999
        assert kwargs["api_version"] == LIGHTSPEED_RETAIL_API_VERSION_2026_01

    def test_source_for_pipeline_omits_last_value_on_full_refresh(self) -> None:
        result = SourceDriver(self.source, self.config).run(
            "outlets",
            [ScriptedResponse(json={"data": []})],
            should_use_incremental_field=False,
            db_incremental_field_last_value=999,
        )

        assert result.raised is None
        assert result.params("after") == [None]
