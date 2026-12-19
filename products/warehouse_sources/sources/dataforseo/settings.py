import dataclasses
from typing import Any, Literal

from products.warehouse_sources.sources.sdk import frozen

# DataForSEO serves every dataset as a POST "live" endpoint under https://api.dataforseo.com/v3.
# The request body is an array with one task object ({"target": ..., "location_name": ...}) and
# the response nests data as tasks[].result[] (with result[].items[] for most Labs endpoints).
# Every request is billed by DataForSEO, so the transport caps targets and pages per target.
#
# No endpoint exposes a server-side updated-since filter, so every table is full refresh only.
# The `kind` tells the transport how to turn tasks[].result[] into flat rows.
ParseKind = Literal[
    "items",
    "ranked_keywords",
    "monthly_items",
    "result_rows",
    "lookup_rows",
    "keyword_monthly_searches",
    "serp_items",
    "keyword_rows",
    "keyword_items",
    "related_keywords",
]

# What an endpoint is scoped to, which decides what the transport fans out over and which field
# carries that value in the request payload:
#   target        — one request per configured target domain ("target")
#   keyword       — one request per configured keyword ("keyword"); the SERP endpoints take one
#   keyword_batch — one request series carrying every configured keyword ("keywords")
#   global        — a single untargeted request; the free Labs reference lookups
EndpointScope = Literal["target", "keyword", "keyword_batch", "global"]


@frozen
class DataForSEOEndpointConfig:
    name: str
    # Path under the API base (https://api.dataforseo.com/v3).
    path: str
    kind: ParseKind
    # Unique across the whole table. A target-scoped endpoint fans out over the user's configured
    # targets, so the injected `target` is always part of its key; a keyword-scoped one keys on
    # the keyword instead.
    primary_keys: list[str]
    # The Labs reference tables are free GET lookups; every other endpoint is a billed POST task.
    method: Literal["GET", "POST"] = "POST"
    scope: EndpointScope = "target"
    # Whether the endpoint accepts `limit`/`offset` pagination (Labs list endpoints).
    paginated: bool = False
    # Page cap per fan-out value when it must be lower than the transport default.
    max_pages: int | None = None
    # Per-keyword limits the endpoint enforces; keywords over them are left out of its requests,
    # because one rejected keyword fails a whole batched task.
    max_keyword_length: int | None = None
    max_keyword_words: int | None = None
    forbidden_keyword_chars: frozenset[str] = frozenset()
    # Whether keywords can hold characters outside the Basic Multilingual Plane (4-byte UTF-8).
    allows_supplementary_chars: bool = True
    # Whether the request payload carries location_name/language_name (Labs endpoints do; the
    # Backlinks API has no location concept).
    localized: bool = True
    # Static extra payload fields sent on every request for this endpoint.
    extra_payload: dict[str, Any] = dataclasses.field(default_factory=dict)
    # A stable date column used for datetime partitioning. Only set where rows carry a
    # never-changing date (historical months); snapshot tables hold few rows per target.
    partition_key: str | None = None
    description: str | None = None
    should_sync_default: bool = True


DATAFORSEO_ENDPOINTS: dict[str, DataForSEOEndpointConfig] = {
    "domain_rank_overview": DataForSEOEndpointConfig(
        name="domain_rank_overview",
        path="/dataforseo_labs/google/domain_rank_overview/live",
        kind="items",
        primary_keys=["target"],
        description="Current organic and paid ranking distribution, estimated traffic value, and keyword counts per target domain (one row per target). Full refresh.",
    ),
    "historical_rank_overview": DataForSEOEndpointConfig(
        name="historical_rank_overview",
        path="/dataforseo_labs/google/historical_rank_overview/live",
        kind="monthly_items",
        primary_keys=["target", "year", "month"],
        # DataForSEO's documented minimum for date_from; without it the API returns only the
        # trailing 6 months, which is too little history for a warehouse.
        extra_payload={"date_from": "2020-10-01"},
        partition_key="date",
        description="Monthly history of organic and paid ranking metrics per target domain since October 2020 (one row per target per month). Full refresh.",
    ),
    "ranked_keywords": DataForSEOEndpointConfig(
        name="ranked_keywords",
        path="/dataforseo_labs/google/ranked_keywords/live",
        kind="ranked_keywords",
        primary_keys=["target", "keyword", "item_type", "rank_absolute"],
        paginated=True,
        description="Keywords each target domain ranks for in Google, with the ranked SERP element and keyword metrics like search volume and CPC. Full refresh.",
    ),
    "competitors_domain": DataForSEOEndpointConfig(
        name="competitors_domain",
        path="/dataforseo_labs/google/competitors_domain/live",
        kind="items",
        primary_keys=["target", "domain"],
        paginated=True,
        description="Competitor domains ranking for the same keywords as each target domain, with intersection counts and ranking metrics. Full refresh.",
    ),
    "backlinks_summary": DataForSEOEndpointConfig(
        name="backlinks_summary",
        path="/backlinks/summary/live",
        kind="result_rows",
        primary_keys=["target"],
        localized=False,
        extra_payload={"include_subdomains": True},
        description="Backlink profile summary per target domain: rank, total backlinks, referring domains, IPs, and link attributes (one row per target). Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "relevant_pages": DataForSEOEndpointConfig(
        name="relevant_pages",
        path="/dataforseo_labs/google/relevant_pages/live",
        kind="items",
        primary_keys=["target", "page_address"],
        paginated=True,
        description="Landing pages of each target domain that rank in Google, with per-page estimated traffic, keyword counts, and position distribution. Full refresh.",
    ),
    "backlinks_referring_domains": DataForSEOEndpointConfig(
        name="backlinks_referring_domains",
        path="/backlinks/referring_domains/live",
        kind="items",
        primary_keys=["target", "domain"],
        paginated=True,
        localized=False,
        extra_payload={"include_subdomains": True},
        description="Domains linking to each target domain, with domain rank, backlink and referring counts, spam score, and first-seen and lost dates (one row per referring domain). Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "backlinks_history": DataForSEOEndpointConfig(
        name="backlinks_history",
        path="/backlinks/history/live",
        kind="items",
        primary_keys=["target", "date"],
        localized=False,
        partition_key="date",
        description="Month-by-month history of each target domain's backlink profile since January 2019: rank, backlinks, referring domains, and crawl statistics. Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "backlinks_timeseries_summary": DataForSEOEndpointConfig(
        name="backlinks_timeseries_summary",
        path="/backlinks/timeseries_summary/live",
        kind="items",
        primary_keys=["target", "date"],
        localized=False,
        # Unlike /backlinks/history/live, this endpoint does not default date_from to its documented
        # minimum, so ask for the full range explicitly.
        extra_payload={"date_from": "2019-01-30", "group_range": "month", "include_subdomains": True},
        partition_key="date",
        description="Monthly trend of each target domain's link profile since January 2019: backlinks, referring domains, pages, IPs, and subnets, with nofollow splits. Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "backlinks": DataForSEOEndpointConfig(
        name="backlinks",
        path="/backlinks/backlinks/live",
        kind="items",
        # A page can link to the same URL more than once, with a different anchor or as an image,
        # so the link endpoints are what identify a row rather than the page pair alone.
        primary_keys=["target", "url_from", "url_to", "item_type", "anchor"],
        paginated=True,
        localized=False,
        # A large domain has millions of backlinks and the transport keeps only the first few
        # pages, so sort by rank to make that slice the highest-value links rather than an
        # arbitrary window that shifts between syncs.
        extra_payload={"include_subdomains": True, "order_by": ["rank,desc"]},
        description="Individual backlinks pointing at each target domain, with the linking page, anchor, rank, spam score, and first- and last-seen dates (one row per backlink). Only the highest-ranking backlinks are synced. Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "backlinks_anchors": DataForSEOEndpointConfig(
        name="backlinks_anchors",
        path="/backlinks/anchors/live",
        kind="items",
        primary_keys=["target", "anchor"],
        paginated=True,
        localized=False,
        extra_payload={"include_subdomains": True, "order_by": ["backlinks,desc"]},
        description="Anchor text used to link to each target domain, with per-anchor backlink, referring domain, and spam score metrics (one row per anchor). Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "historical_search_volume": DataForSEOEndpointConfig(
        name="historical_search_volume",
        path="/dataforseo_labs/google/historical_search_volume/live",
        kind="keyword_monthly_searches",
        primary_keys=["keyword", "year", "month"],
        # The endpoint takes up to 700 keywords per request, so every configured keyword fits in
        # one billed request.
        scope="keyword_batch",
        partition_key="date",
        description="Monthly Google search volume history for each configured keyword (one row per keyword per month). Needs keywords configured on the source. Full refresh.",
        should_sync_default=False,
    ),
    "serp_organic": DataForSEOEndpointConfig(
        name="serp_organic",
        path="/serp/google/organic/live/advanced",
        kind="serp_items",
        # rank_absolute is the element's position among every element in the keyword's SERP.
        primary_keys=["keyword", "type", "rank_absolute"],
        scope="keyword",
        description="A snapshot of the Google results page for each configured keyword, one row per SERP element with its type, rank, and URL. Covers the first page of results. Needs keywords configured on the source. Full refresh.",
        should_sync_default=False,
    ),
    "backlinks_domain_pages": DataForSEOEndpointConfig(
        name="backlinks_domain_pages",
        path="/backlinks/domain_pages/live",
        kind="items",
        primary_keys=["target", "page"],
        paginated=True,
        localized=False,
        # The backlinks sort values are the vendor docs' own examples; they were not checked against
        # the live API.
        extra_payload={"include_subdomains": True, "order_by": ["page_summary.backlinks,desc"]},
        description="Pages of each target domain with their crawl metadata and a summary of the backlinks pointing at each page (one row per page). Only the pages with the most backlinks are synced. Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "backlinks_domain_pages_summary": DataForSEOEndpointConfig(
        name="backlinks_domain_pages_summary",
        path="/backlinks/domain_pages_summary/live",
        kind="items",
        primary_keys=["target", "url"],
        paginated=True,
        localized=False,
        extra_payload={"include_subdomains": True, "order_by": ["backlinks,desc"]},
        description="Backlink metrics per page of each target domain: rank, backlinks, referring domains, broken links, and spam score (one row per page). Only the pages with the most backlinks are synced. Requires an active DataForSEO Backlinks API subscription. Full refresh.",
        should_sync_default=False,
    ),
    "search_volume": DataForSEOEndpointConfig(
        name="search_volume",
        path="/keywords_data/google_ads/search_volume/live",
        kind="keyword_rows",
        primary_keys=["keyword"],
        # The endpoint takes up to 1,000 keywords per request, so every configured keyword fits in
        # one billed request.
        scope="keyword_batch",
        # Google Ads limits each keyword to 80 characters and 10 words, and rejects these symbols
        # and every 4-byte Unicode character (DataForSEO help center: "Using symbols in keywords
        # when setting a Google Ads API task"). Commas never reach here: they split the field.
        max_keyword_length=80,
        max_keyword_words=10,
        forbidden_keyword_chars=frozenset("!@%^()={};~`<>?\\|\u2015"),
        allows_supplementary_chars=False,
        description="Google Ads search volume, CPC, competition, and top-of-page bid ranges for each configured keyword, with the last 12 months of search volume (one row per keyword). Needs keywords configured on the source. Full refresh.",
        should_sync_default=False,
    ),
    "keyword_ideas": DataForSEOEndpointConfig(
        name="keyword_ideas",
        path="/dataforseo_labs/google/keyword_ideas/live",
        kind="keyword_items",
        # One request series covers every configured keyword as a single seed set, so an idea
        # appears once for the whole set rather than once per seed.
        primary_keys=["keyword"],
        scope="keyword_batch",
        paginated=True,
        description="Keyword ideas in the same product and service categories as the configured keywords, with search volume, CPC, competition, and keyword difficulty (one row per keyword idea). Needs keywords configured on the source. Full refresh.",
        should_sync_default=False,
    ),
    "keyword_suggestions": DataForSEOEndpointConfig(
        name="keyword_suggestions",
        path="/dataforseo_labs/google/keyword_suggestions/live",
        kind="keyword_items",
        primary_keys=["seed_keyword", "keyword"],
        scope="keyword",
        paginated=True,
        # Every keyword is a billed request series, so keep each one to a single page.
        max_pages=1,
        description="Long-tail search queries that contain each configured keyword, with search volume, CPC, competition, and keyword difficulty (one row per seed keyword and suggestion, up to 1,000 per keyword). Needs keywords configured on the source. Full refresh.",
        should_sync_default=False,
    ),
    "related_keywords": DataForSEOEndpointConfig(
        name="related_keywords",
        path="/dataforseo_labs/google/related_keywords/live",
        kind="related_keywords",
        primary_keys=["seed_keyword", "keyword"],
        scope="keyword",
        paginated=True,
        # The documented counts are cumulative: depth 2 returns at most 72 related keywords plus
        # the seed itself (depth 0), so every seed fits in one page, and depths 3 and 4 (up to 584
        # and 4,680 billed keywords) are not fetched.
        extra_payload={"depth": 2},
        max_pages=1,
        description='Keywords from Google\'s "searches related to" results for each configured keyword, two levels deep, with search volume, CPC, competition, and keyword difficulty (one row per seed keyword and related keyword, plus one depth-0 row for the seed itself). Needs keywords configured on the source. Full refresh.',
        should_sync_default=False,
    ),
    "locations_and_languages": DataForSEOEndpointConfig(
        name="locations_and_languages",
        path="/dataforseo_labs/locations_and_languages",
        kind="lookup_rows",
        primary_keys=["location_code"],
        method="GET",
        scope="global",
        localized=False,
        description="Reference table of every location DataForSEO Labs supports, with the languages available for each. Resolves the location_code and language_code carried on the other Labs tables. Full refresh.",
    ),
    "categories": DataForSEOEndpointConfig(
        name="categories",
        path="/dataforseo_labs/categories",
        kind="lookup_rows",
        primary_keys=["category_code"],
        method="GET",
        scope="global",
        localized=False,
        description="Reference table of the DataForSEO Labs category taxonomy, with each category's parent code. Resolves the category codes carried on the other Labs tables. Full refresh.",
    ),
}

# The endpoint scopes that sync nothing until keywords are configured on the source.
KEYWORD_SCOPES: tuple[EndpointScope, ...] = ("keyword", "keyword_batch")

ENDPOINTS = tuple(DATAFORSEO_ENDPOINTS.keys())
