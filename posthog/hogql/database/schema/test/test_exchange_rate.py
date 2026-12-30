from django.test import SimpleTestCase

from posthog.schema import RevenueAnalyticsEventItem, RevenueCurrencyPropertyConfig

from posthog.hogql.database.schema.exchange_rate import currency_expression_for_events


class TestCurrencyExpressionForEvents(SimpleTestCase):
    def test_dynamic_currency_property_coerces_to_string_before_upper(self) -> None:
        # A numeric property resolves to a non-String HogQL column; upper() must receive a
        # string or ClickHouse raises "Illegal type Float64 of argument of function upper".
        event_config = RevenueAnalyticsEventItem(
            eventName="order completed",
            revenueProperty="revenue",
            revenueCurrencyProperty=RevenueCurrencyPropertyConfig(property="currency"),
        )

        expr = currency_expression_for_events(team=None, event_config=event_config)  # type: ignore[arg-type]

        self.assertEqual(expr.to_hogql(), "upper(toString(events.properties.currency))")

    def test_static_currency_property_returns_constant(self) -> None:
        event_config = RevenueAnalyticsEventItem(
            eventName="order completed",
            revenueProperty="revenue",
            revenueCurrencyProperty=RevenueCurrencyPropertyConfig(static="USD"),
        )

        expr = currency_expression_for_events(team=None, event_config=event_config)  # type: ignore[arg-type]

        self.assertEqual(expr.to_hogql(), "'USD'")

    def test_missing_currency_property_falls_back_to_team_base_currency(self) -> None:
        from types import SimpleNamespace

        event_config = RevenueAnalyticsEventItem(
            eventName="order completed", revenueProperty="revenue", revenueCurrencyProperty=None
        )

        expr = currency_expression_for_events(
            team=SimpleNamespace(base_currency="EUR"),  # type: ignore[arg-type]
            event_config=event_config,
        )

        self.assertEqual(expr.to_hogql(), "'EUR'")
