from posthog.test.base import BaseTest

from django.core.exceptions import ValidationError

from posthog.schema import AttributionMode

from products.marketing_analytics.backend.hogql_queries.marketing_analytics_config import (
    MULTI_TOUCH_MODES,
    MarketingAnalyticsConfig,
)


class TestMarketingAnalyticsConfig(BaseTest):
    def _set_attribution_mode(self, mode: AttributionMode) -> None:
        ma_config = self.team.marketing_analytics_config
        ma_config.attribution_mode = mode.value
        ma_config.save()

    def test_from_team_defaults_to_last_touch(self):
        config = MarketingAnalyticsConfig.from_team(self.team)
        assert config.attribution_mode == AttributionMode.LAST_TOUCH
        assert config.attribution_window_days == 90
        assert not config.is_multi_touch

    def test_from_team_keeps_multi_touch_mode(self):
        self._set_attribution_mode(AttributionMode.LINEAR)
        config = MarketingAnalyticsConfig.from_team(self.team)

        assert config.attribution_mode == AttributionMode.LINEAR
        assert config.is_multi_touch

    def test_is_multi_touch_property(self):
        config = MarketingAnalyticsConfig()

        config.attribution_mode = AttributionMode.LAST_TOUCH
        assert not config.is_multi_touch

        config.attribution_mode = AttributionMode.FIRST_TOUCH
        assert not config.is_multi_touch

        for mode in MULTI_TOUCH_MODES:
            config.attribution_mode = mode
            assert config.is_multi_touch, f"{mode} should be multi-touch"

    def test_attribution_mode_operator(self):
        config = MarketingAnalyticsConfig()

        config.attribution_mode = AttributionMode.LAST_TOUCH
        assert config.attribution_mode_operator == "arrayMax"

        config.attribution_mode = AttributionMode.FIRST_TOUCH
        assert config.attribution_mode_operator == "arrayMin"

        # Multi-touch modes fall back to arrayMax (used in fallback paths)
        config.attribution_mode = AttributionMode.LINEAR
        assert config.attribution_mode_operator == "arrayMax"

    def test_save_with_invalid_attribution_mode_raises_validation_error(self):
        ma_config = self.team.marketing_analytics_config
        ma_config.attribution_mode = "bogus"
        with self.assertRaises(ValidationError):
            ma_config.full_clean()
