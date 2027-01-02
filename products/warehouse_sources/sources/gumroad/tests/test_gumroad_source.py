import pytest
from unittest import mock

from products.warehouse_sources.sources.gumroad._config import GumroadSourceConfig
from products.warehouse_sources.sources.gumroad.settings import GUMROAD_ENDPOINTS
from products.warehouse_sources.sources.gumroad.source import GumroadSource


class TestGumroadSource:
    def setup_method(self) -> None:
        self.source = GumroadSource()
        self.team_id = 123
        self.config = GumroadSourceConfig(access_token="gumroad-token")

    def test_pinned_version_matches_the_paths_the_code_calls(self) -> None:
        assert self.source.default_version == "v2"
        assert self.source.supported_versions == ("v2",)
        assert all(config.path.startswith("/v2/") for config in GUMROAD_ENDPOINTS.values())

    @pytest.mark.parametrize(
        "name,expected_keys",
        [
            ("sales", ["id"]),
            ("products", ["id"]),
            ("payouts", ["id"]),
            ("subscribers", ["id"]),
            # Universal offer codes and global custom fields are listed under every product they
            # apply to, so the parent id has to be in the key or the rows collide.
            ("offer_codes", ["product_id", "id"]),
            ("custom_fields", ["product_id", "id"]),
            ("variant_categories", ["product_id", "id"]),
            ("product_reviews", ["product_id", "id"]),
        ],
    )
    def test_primary_keys(self, name: str, expected_keys: list[str]) -> None:
        assert GUMROAD_ENDPOINTS[name].primary_key == expected_keys

    @mock.patch("products.warehouse_sources.sources.gumroad.source.check_endpoint_permission")
    def test_get_endpoint_permissions_reports_missing_scope_per_table(self, mock_probe: mock.MagicMock) -> None:
        # A token can hold view_public without view_payouts, and the user needs to see which
        # table that costs them rather than having source creation fail.
        mock_probe.side_effect = lambda _token, path: (
            path
            not in (
                "/v2/payouts",
                "/v2/earnings",
                "/v2/offer_codes",
                "/v2/tax_forms",
            )
        )

        results = self.source.get_endpoint_permissions(
            self.config,
            self.team_id,
            ["sales", "payouts", "products", "offer_codes", "store_offer_codes", "categories", "earnings", "tax_forms"],
        )

        assert results["sales"] is None
        assert results["products"] is None
        assert results["categories"] is None
        # Per-product offer codes only need view_public; the store-wide list needs view_sales.
        assert results["offer_codes"] is None
        assert results["store_offer_codes"] is not None and "view_sales" in results["store_offer_codes"]
        assert results["payouts"] is not None and "view_payouts" in results["payouts"]
        # A US-only Tax Center also denies earnings and tax forms, so the message can't blame the scope alone.
        assert results["earnings"] is not None and "Tax Center" in results["earnings"]
        assert results["tax_forms"] is not None and "Tax Center" in results["tax_forms"]
