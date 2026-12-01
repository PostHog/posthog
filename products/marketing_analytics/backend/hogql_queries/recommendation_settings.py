from posthog.dataclasses import frozen


@frozen
class RecommendationSettings:
    # A cost per conversion from fewer conversions swings too much with each new one to act on.
    min_campaign_conversions: int = 30
    # Two ads split the impressions, so a test needs volume before either ad learns anything.
    min_ad_test_monthly_impressions: int = 1000


DEFAULT_RECOMMENDATION_SETTINGS = RecommendationSettings()
