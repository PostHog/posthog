from posthog.dataclasses import frozen


@frozen
class RecommendationSettings:
    # A cost per conversion from fewer conversions swings too much with each new one to act on.
    min_campaign_conversions: int = 30
    # Two ads split the impressions, so a test needs volume before either ad learns anything.
    min_ad_test_monthly_impressions: int = 1000
    # None reads the brand from the Search Console site. Saved names replace it, and an empty tuple leaves only searches that behave like brand searches.
    brand_names: tuple[str, ...] | None = None


DEFAULT_RECOMMENDATION_SETTINGS = RecommendationSettings()
