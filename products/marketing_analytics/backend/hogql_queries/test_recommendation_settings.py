from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import MarketingAnalyticsTargetCpa

from products.marketing_analytics.backend.hogql_queries.recommendation_settings import (
    conversion_unit,
    resolve_target_cpa,
)


class TestTargetCpaUnit(SimpleTestCase):
    @parameterized.expand(
        [
            ("posthog_goals_sorted", ["signups", "demos"], None, "posthog:demos,signups"),
            ("posthog_without_goals", [], None, "posthog:"),
            ("selected_actions_sorted", None, ["b", "a"], "google:actions:a,b"),
            ("primary_conversions", None, None, "google:primary"),
        ]
    )
    def test_conversion_unit(
        self, _name: str, goals: list[str] | None, actions: list[str] | None, expected: str
    ) -> None:
        assert conversion_unit(goals, actions) == expected

    @parameterized.expand(
        [
            ("same_unit_and_currency", "google:primary", "usd", 50.0, False),
            ("other_conversions", "google:actions:a", "USD", None, True),
            ("other_currency", "google:primary", "EUR", None, True),
        ]
    )
    def test_target_applies_only_to_the_units_it_was_saved_for(
        self, _name: str, unit: str, currency: str, value: float | None, mismatched: bool
    ) -> None:
        target = MarketingAnalyticsTargetCpa(value=50.0, currency="USD", conversionUnit="google:primary")

        resolved = resolve_target_cpa(target, unit, currency)

        assert (resolved.value, resolved.mismatched) == (value, mismatched)
