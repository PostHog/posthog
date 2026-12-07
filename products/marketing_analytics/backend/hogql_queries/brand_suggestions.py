import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence

from posthog.api.team.marketing_config import MAX_BRAND_NAME_LENGTH
from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum

from products.marketing_analytics.backend.hogql_queries.brand_matcher import BrandMatcher, site_brand_names

BRAND_CAMPAIGN_NAME = re.compile(r"(^|[^a-z])(brand|branded|marca)([^a-z]|$)")
# A campaign that bids on competitors' brands, such as "Competitor brand" or "Marca competencia", buys their names.
COMPETITOR_CAMPAIGN_NAME = re.compile(r"compet|conquest")
NON_BRAND_CAMPAIGN_NAME = re.compile(r"(^|[^a-z])(non|no|sin)[^a-z]*(brand|branded|marca)")
BRAND_CAMPAIGN_TERMS_SUGGESTED = 3
MAX_SUGGESTIONS = 5


class BrandSuggestionSource(LabeledStrEnum):
    SEARCH_CONSOLE = "search_console"
    BRAND_CAMPAIGN = "brand_campaign"
    PROJECT_NAME = "project_name"


@frozen
class SearchTermSpend:
    term: str
    campaign_id: str
    cost: float


@frozen
class BrandNameSuggestion:
    name: str
    origin: BrandSuggestionSource
    # None when the account has no search term spend to measure against.
    search_spend_share: float | None


def _brand_campaign_terms(campaign_names: Mapping[str, str], terms: Sequence[SearchTermSpend]) -> list[str]:
    brand_campaigns = {
        campaign_id
        for campaign_id, name in campaign_names.items()
        if BRAND_CAMPAIGN_NAME.search(name.lower())
        and not COMPETITOR_CAMPAIGN_NAME.search(name.lower())
        and not NON_BRAND_CAMPAIGN_NAME.search(name.lower())
    }
    cost: dict[str, float] = defaultdict(float)
    for row in terms:
        if row.campaign_id in brand_campaigns:
            cost[row.term] += row.cost
    top = sorted(cost, key=lambda term: (-cost[term], term))[:BRAND_CAMPAIGN_TERMS_SUGGESTED]
    # Shorter searches first, so "acme" is kept and "acme login", which names it, is dropped.
    return sorted(top, key=lambda term: len(term.split()))


def suggest_brand_names(
    *,
    site_urls: Iterable[str],
    campaign_names: Mapping[str, str],
    terms: Sequence[SearchTermSpend],
    project_name: str,
    saved: Sequence[str],
) -> list[BrandNameSuggestion]:
    candidates = [
        *((name, BrandSuggestionSource.SEARCH_CONSOLE) for name in site_brand_names(site_urls)),
        *((term, BrandSuggestionSource.BRAND_CAMPAIGN) for term in _brand_campaign_terms(campaign_names, terms)),
        (project_name, BrandSuggestionSource.PROJECT_NAME),
    ]
    taken = list(saved)
    total = sum(row.cost for row in terms)
    suggestions: list[BrandNameSuggestion] = []
    for name, source in candidates:
        matcher = BrandMatcher.resolve([name], [])
        known = BrandMatcher.resolve(taken, [])
        # "post hog" is the brand "posthog" spaced, and "acme pricing" names "acme", so neither adds a brand.
        if not matcher.brands or matcher.compact_names & known.compact_names or known.named_in(name):
            continue
        if len(matcher.brands[0].name) > MAX_BRAND_NAME_LENGTH:
            continue
        share = sum(row.cost for row in terms if matcher.named_in(row.term)) / total if total else None
        # With spend to measure against, a name no search uses is noise, such as a project called "Default project".
        if share == 0:
            continue
        taken.append(name)
        suggestions.append(BrandNameSuggestion(name=matcher.brands[0].name, origin=source, search_spend_share=share))
    return sorted(suggestions, key=lambda suggestion: -(suggestion.search_spend_share or 0))[:MAX_SUGGESTIONS]
