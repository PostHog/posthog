from collections.abc import Sequence

from posthog.schema import MarketingAnalyticsTargetCpa

from posthog.dataclasses import frozen


@frozen
class RecommendationSettings:
    # A cost per conversion from fewer conversions swings too much with each new one to act on.
    min_campaign_conversions: int = 30
    # Two ads split the impressions, so a test needs volume before either ad learns anything.
    min_ad_test_monthly_impressions: int = 1000
    # None reads the brand from the Search Console site. Saved names replace it, and an empty tuple leaves only searches that behave like brand searches.
    brand_names: tuple[str, ...] | None = None
    # The project's target CPA for this ad account, set only when it counts the conversions and currency in use.
    target_cpa: float | None = None


DEFAULT_RECOMMENDATION_SETTINGS = RecommendationSettings()


def conversion_unit(posthog_goal_ids: Sequence[str] | None, actions: Sequence[str] | None) -> str:
    if posthog_goal_ids is not None:
        return f"posthog:{','.join(sorted(posthog_goal_ids))}"
    if actions:
        return f"google:actions:{','.join(sorted(actions))}"
    return "google:primary"


@frozen
class ResolvedTargetCpa:
    value: float | None
    # Saved for other conversions or another currency, so a CPA in today's units would be judged against it.
    mismatched: bool


def resolve_target_cpa(target: MarketingAnalyticsTargetCpa | None, unit: str, currency: str) -> ResolvedTargetCpa:
    if target is None:
        return ResolvedTargetCpa(value=None, mismatched=False)
    if target.conversionUnit != unit or target.currency.upper() != currency.upper():
        return ResolvedTargetCpa(value=None, mismatched=True)
    return ResolvedTargetCpa(value=target.value, mismatched=False)
