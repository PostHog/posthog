from django.test import SimpleTestCase

from parameterized import parameterized

from products.warehouse_sources.backend.logic.revenue_analytics_columns import (
    RevenueAnalyticsSchemaColumnConfig,
    RevenueAnalyticsSchemaIssue,
    collect_revenue_analytics_column_issues,
    format_revenue_analytics_enable_error,
    masked_required_columns,
    missing_required_columns_for_selection,
    revenue_analytics_required_columns_for_schema,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType


class TestRevenueAnalyticsColumns(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "stripe_charge",
                ExternalDataSourceType.STRIPE,
                "Charge",
                True,
                ("id", "created", "customer", "invoice", "currency", "amount_captured", "status"),
            ),
            ("stripe_customer", ExternalDataSourceType.STRIPE, "Customer", True, ("id", "created")),
            (
                "stripe_invoice",
                ExternalDataSourceType.STRIPE,
                "Invoice",
                True,
                ("id", "created", "customer", "subscription", "parent", "lines", "paid", "status", "discount"),
            ),
            ("stripe_product", ExternalDataSourceType.STRIPE, "Product", True, ("id", "name")),
            (
                "stripe_subscription",
                ExternalDataSourceType.STRIPE,
                "Subscription",
                True,
                ("id", "created", "customer", "status", "plan", "ended_at"),
            ),
            (
                "stripe_case_insensitive",
                ExternalDataSourceType.STRIPE,
                "charge",
                True,
                ("id", "created", "customer", "invoice", "currency", "amount_captured", "status"),
            ),
            ("stripe_ra_disabled", ExternalDataSourceType.STRIPE, "Charge", False, ()),
            ("stripe_non_ra_schema", ExternalDataSourceType.STRIPE, "Payout", True, ()),
            ("paddle_not_ra", ExternalDataSourceType.PADDLE, "customers", True, ()),
            ("unknown_source", "NotARealSource", "Charge", True, ()),
        ]
    )
    def test_required_columns_lookup(
        self,
        _name: str,
        source_type: str,
        schema_name: str,
        revenue_analytics_enabled: bool,
        expected: tuple[str, ...],
    ) -> None:
        assert (
            revenue_analytics_required_columns_for_schema(
                source_type, schema_name, revenue_analytics_enabled=revenue_analytics_enabled
            )
            == expected
        )

    @parameterized.expand(
        [
            ("sync_all", ["id", "created"], None, None, []),
            ("all_present", ["id", "created"], ["id", "created"], None, []),
            ("missing_one", ["id", "created"], ["id"], None, ["created"]),
            ("case_insensitive_match", ["id", "created"], ["ID", "Created"], None, []),
            (
                "known_columns_excludes_absent_version_column",
                ["id", "created", "parent"],
                ["id", "created"],
                ["id", "created", "email"],
                [],
            ),
            (
                "known_columns_still_flags_present_required",
                ["id", "created", "parent"],
                ["id"],
                ["id", "created", "email"],
                ["created"],
            ),
        ]
    )
    def test_missing_required_columns_for_selection(
        self,
        _name: str,
        required_columns: list[str],
        enabled_columns: list[str] | None,
        known_columns: list[str] | None,
        expected: list[str],
    ) -> None:
        assert (
            missing_required_columns_for_selection(required_columns, enabled_columns, known_columns=known_columns)
            == expected
        )

    def test_masked_required_columns_normalizes_and_sorts(self) -> None:
        assert masked_required_columns(["id", "status", "amount_captured"], ["Email", "AMOUNT_CAPTURED", "status"]) == [
            "amount_captured",
            "status",
        ]

    def test_collect_and_format_enable_error(self) -> None:
        schemas = [
            RevenueAnalyticsSchemaColumnConfig(
                name="Charge",
                enabled_columns=("id", "created", "customer", "invoice", "currency", "status"),
                masked_columns=("currency",),
            ),
            RevenueAnalyticsSchemaColumnConfig(
                name="Product",
                enabled_columns=None,
                masked_columns=("name",),
            ),
            RevenueAnalyticsSchemaColumnConfig(
                name="Customer",
                enabled_columns=("id", "created"),
                masked_columns=("email", "metadata"),
            ),
        ]

        issues = collect_revenue_analytics_column_issues(ExternalDataSourceType.STRIPE, schemas)
        assert issues == [
            RevenueAnalyticsSchemaIssue(schema_name="Charge", excluded=("amount_captured",), masked=("currency",)),
            RevenueAnalyticsSchemaIssue(schema_name="Product", excluded=(), masked=("name",)),
        ]

        message = format_revenue_analytics_enable_error(issues)
        assert message is not None
        assert "Charge (excluded: amount_captured; masked: currency)" in message
        assert "Product (masked: name)" in message
        assert "Customer" not in message
        assert format_revenue_analytics_enable_error([]) is None

    def test_collect_and_format_unsynced_required_columns(self) -> None:
        schemas = [
            RevenueAnalyticsSchemaColumnConfig(
                name="Charge",
                enabled_columns=None,
                known_columns=("id", "created", "customer", "invoice", "currency", "amount_captured", "status"),
                synced_columns=("id", "created", "customer", "invoice", "currency", "status"),
            ),
            RevenueAnalyticsSchemaColumnConfig(
                name="Product",
                enabled_columns=("id",),
                known_columns=("id", "name"),
                synced_columns=("id",),
            ),
            RevenueAnalyticsSchemaColumnConfig(
                name="Customer",
                enabled_columns=None,
                synced_columns=None,
            ),
        ]

        issues = collect_revenue_analytics_column_issues(ExternalDataSourceType.STRIPE, schemas)
        assert issues == [
            RevenueAnalyticsSchemaIssue(schema_name="Charge", excluded=(), masked=(), unsynced=("amount_captured",)),
            RevenueAnalyticsSchemaIssue(schema_name="Product", excluded=("name",), masked=(), unsynced=()),
        ]

        unsynced_only = format_revenue_analytics_enable_error([issues[0]])
        assert unsynced_only is not None
        assert "Charge (not yet synced: amount_captured)" in unsynced_only
        assert "Sync each affected schema" in unsynced_only

        mixed = format_revenue_analytics_enable_error(issues)
        assert mixed is not None
        assert "Charge (not yet synced: amount_captured)" in mixed
        assert "Product (excluded: name)" in mixed
        assert "run a sync" in mixed
