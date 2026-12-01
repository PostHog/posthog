from posthog.dataclasses import frozen


@frozen
class RecommendationSettings:
    # A cost per conversion from fewer conversions swings too much with each new one to act on.
    min_campaign_conversions: int = 30
    min_clicks: int = 100


DEFAULT_RECOMMENDATION_SETTINGS = RecommendationSettings()
