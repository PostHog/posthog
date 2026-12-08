"""Brand visibility against competitors, and the domains and pages the engines cite.

Competitors are not configured anywhere: they are the brands behind the domains the engines cite
most, minus the review sites, forums and social networks that answers cite for every brand.
"""

from __future__ import annotations

import uuid
import datetime as dt
from collections import defaultdict
from collections.abc import Mapping
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from django.db import connection
from django.db.models import Count, Q, QuerySet

import tldextract

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id

from products.aeo.backend import run_stats
from products.aeo.backend.brand import brand_names
from products.aeo.backend.facade.contracts import (
    MAX_RANKED_COMPETITORS,
    MAX_RANKED_DOMAINS,
    MAX_RANKED_PAGES,
    BrandKind,
    BrandStatus,
    CheckMode,
    PromptSetRankings,
    RankedBrand,
    RankedBrandDay,
    RankedDomain,
    RankedPage,
)
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck
from products.aeo.backend.page_urls import page_url_sql
from products.aeo.backend.scope import (
    NAMED_SCOPE_SQL,
    SCOPE_SQL,
    CheckScope,
    named_scope_sql_params,
    scope_filter,
    scope_sql_params,
)
from products.aeo.backend.sentiment import SENTIMENT_LABELS
from products.aeo.backend.window import CheckWindow

# Registrable names of sites answers cite whatever the brand, so they are never a competitor.
NON_BRAND_NAMES = frozenset(
    """capterra dev facebook g2 gartner github instagram linkedin medium producthunt quora reddit
    stackexchange stackoverflow substack trustradius twitter wikipedia x ycombinator youtube""".split()
)

_DOMAIN_PARTS = tldextract.TLDExtract(suffix_list_urls=())

# One row per ranked brand and day: answered checks that day, and how many of them named or cited the brand,
# from the stored brand rows. A ranked brand stands for one or more catalog brands: the project's own brands
# rank together as the target. Both tables are narrowed by team and time, so the answer text and the wide
# check rows are never loaded.
_BRAND_DAYS_SQL = f"""
    WITH answered AS MATERIALIZED (
        SELECT check_row.id, check_row.cited, (check_row.created_at AT TIME ZONE %(timezone)s)::date AS day
        FROM posthog_aeo_citation_check AS check_row
        WHERE check_row.team_id = %(team_id)s AND check_row.created_at >= %(since)s
            AND check_row.created_at < %(until)s AND check_row.check_failed = false
            AND check_row.mode = 'web_search'
            AND {NAMED_SCOPE_SQL}
    ),
    days AS (
        SELECT day, count(*) AS answers FROM answered GROUP BY day
    ),
    mentioning AS (
        SELECT mention.domain, answered.day, count(DISTINCT answered.id) AS answers
        FROM (
            SELECT ranked.domain, check_brand.citation_check_id AS id
            FROM posthog_aeo_check_brand AS check_brand
            JOIN unnest(%(brand_ids)s::uuid[], %(brand_domains)s::text[]) AS ranked(brand_id, domain)
                ON ranked.brand_id = check_brand.brand_id
            WHERE check_brand.team_id = %(team_id)s AND check_brand.created_at >= %(since)s
                AND check_brand.created_at < %(until)s AND (check_brand.mentioned OR check_brand.cited)
            UNION ALL
            -- The check keeps only its first cited hosts, but its cited flag saw them all, so it also
            -- counts the target for a citation past the stored hosts.
            SELECT %(target_domain)s::text, answered.id FROM answered
            WHERE answered.cited AND %(target_domain)s::text IS NOT NULL
        ) AS mention
        JOIN answered ON answered.id = mention.id
        GROUP BY mention.domain, answered.day
    )
    SELECT ranked.domain, days.day, days.answers, coalesce(mentioning.answers, 0)
    FROM days
    CROSS JOIN unnest(%(domains)s::text[]) AS ranked(domain)
    LEFT JOIN mentioning ON mentioning.domain = ranked.domain AND mentioning.day = days.day
"""

# The cited URL rows of the answered checks in a window and scope. Both tables are narrowed by team and
# time, so each side is read from its own window index and the wide check rows are never loaded.
_CITED_FROM_SQL = f"""
    FROM posthog_aeo_check_citation AS citation
    JOIN posthog_aeo_citation_check AS check_row ON check_row.id = citation.citation_check_id
    WHERE citation.team_id = %s AND citation.created_at >= %s AND citation.created_at < %s
        AND check_row.team_id = %s AND check_row.created_at >= %s AND check_row.created_at < %s
        AND check_row.check_failed = false AND check_row.mode = 'web_search'
        AND {SCOPE_SQL}
"""
# Each answer has one row flagged as its first citation of a domain or a URL, so counting flagged rows
# counts answers without sorting the rows. A row written before the flags existed has none until the
# facts backfill sets them, so those rows are counted by distinct check in a second branch, which is
# empty once the backfill ran.
_DOMAIN_ANSWERS_SQL = f"""
    SELECT domain, sum(answers)::bigint FROM (
        SELECT citation.domain, count(*) AS answers
        {_CITED_FROM_SQL}
            AND citation.first_of_domain
        GROUP BY citation.domain
        UNION ALL
        SELECT citation.domain, count(DISTINCT citation.citation_check_id)
        {_CITED_FROM_SQL}
            AND citation.first_of_domain IS NULL AND citation.domain <> ''
        GROUP BY citation.domain
    ) AS cited
    GROUP BY domain
"""
_DOMAIN_URLS_SQL = f"""
    SELECT citation.domain, count(DISTINCT {page_url_sql("citation.url")})
    {_CITED_FROM_SQL}
        AND citation.domain = ANY(%s) AND citation.url <> ''
    GROUP BY citation.domain
"""
# A URL without a host has no domain to rank under, and a host cited after the stored URLs has no URL.
_PAGES_SQL = f"""
    SELECT page, domain, sum(answers)::bigint AS answers FROM (
        SELECT {page_url_sql("citation.url")} AS page, citation.domain, count(*) AS answers
        {_CITED_FROM_SQL}
            AND citation.first_of_url AND citation.domain <> ''
        GROUP BY 1, citation.domain
        UNION ALL
        SELECT {page_url_sql("citation.url")} AS page, citation.domain, count(DISTINCT citation.citation_check_id)
        {_CITED_FROM_SQL}
            AND citation.first_of_url IS NULL AND citation.domain <> '' AND citation.url <> ''
        GROUP BY 1, citation.domain
    ) AS cited
    GROUP BY page, domain
    ORDER BY answers DESC, page
    LIMIT %s
"""


@lru_cache(maxsize=4096)
def registrable_domain(host: str) -> str:
    parts = _DOMAIN_PARTS(host)
    return parts.top_domain_under_public_suffix or host


def get_rankings(
    team_id: int, *, target_domains: list[str], timezone_name: str, window: CheckWindow, scope: CheckScope
) -> PromptSetRankings:
    window_from, window_to = window.window_from, window.window_to
    window_start, previous_start, until = window.start, window.previous_start, window.until
    answered = AEOCitationCheck.objects.for_team(team_id).filter(
        scope_filter(scope),
        created_at__gte=window_start,
        created_at__lt=until,
        check_failed=False,
        mode=CheckMode.WEB_SEARCH,
    )
    # The run stats have no prompt, so a read of the current prompts only counts the checks.
    use_stats = not scope.current_prompts and run_stats.ready(team_id, timezone_name=timezone_name)
    answers = (
        sum(
            row["checks"] - row["failed"]
            for row in run_stats.check_slices(team_id, scope=scope, since=window_from, until=window_to)
        )
        if use_stats
        else answered.count()
    )

    # A target like docs.example.com stands for the whole example.com brand.
    targets = {registrable_domain(domain.lower()) for domain in target_domains}
    scope_params = scope_sql_params(scope)
    citations = _Citations(
        resolve_effective_team_id(team_id), since=window_start, until=until, scope_params=scope_params
    )
    ranked_domains = citations.ranked_domains()
    # Competitors a person confirmed in the brand catalog win, then the ones setup suggested; until there are any,
    # derive them from citations. Our own domains always rank as the target, even when someone labeled one a competitor.
    confirmed = {
        domain: name
        for domain, name in _catalog_competitors(team_id, BrandStatus.CONFIRMED).items()
        if domain not in targets
    }
    named = confirmed or {
        domain: name
        for domain, name in _catalog_competitors(team_id, BrandStatus.SUGGESTED).items()
        if domain not in targets
    }
    catalog_ids = _catalog_brand_ids(team_id)
    # Each competitor ranks by its catalog brand, so a domain the catalog does not have yet waits for the sync.
    competitors = list(named) or _competitors(
        [(domain, count) for domain, count in ranked_domains if domain in catalog_ids],
        targets,
        brand_names(target_domains),
        catalog_excluded=_catalog_exclusions(team_id),
    )
    names = {domain: named[domain] if domain in named else _brand_name(domain) for domain in competitors}
    top_domains = ranked_domains[:MAX_RANKED_DOMAINS]
    domain_urls = citations.urls_per_domain([domain for domain, _ in top_domains])
    target_domain = registrable_domain(target_domains[0].lower()) if target_domains else None
    # Every own brand ranks as the one target, whatever domain it is on.
    own_ids = tuple(catalog_ids[domain] for domain in target_domains if domain in catalog_ids)
    brands = ([(target_domain, own_ids, True)] if target_domain else []) + [
        (domain, (catalog_ids[domain],), False) for domain in competitors if domain in catalog_ids
    ]
    brand_days = (_brand_days_from_run_stats if use_stats else _brand_days)(
        team_id,
        brands=brands,
        timezone_name=timezone_name,
        since=previous_start,
        until=until,
        window_from=window_from,
        scope=scope,
    )
    positive_share = _positive_share(answered) if target_domain else None
    brand_positive_shares = _brand_positive_shares(
        team_id, answered, [ids[0] for _, ids, is_target in brands if not is_target]
    )

    ranked_brands = sorted(
        (
            RankedBrand(
                domain=domain,
                name=", ".join(brand_names(target_domains)) if is_target else names[domain],
                is_target=is_target,
                brand_id=str(ids[0]) if ids else None,
                answers_mentioning=brand_days.current[domain][1],
                visibility=_share(*brand_days.current[domain]),
                previous_visibility=comparable_previous_share(brand_days.current[domain], brand_days.previous[domain]),
                positive_share=positive_share if is_target else brand_positive_shares.get(ids[0]),
            )
            for domain, ids, is_target in brands
        ),
        key=lambda brand: (-(brand.visibility or 0), brand.domain),
    )
    return PromptSetRankings(
        competitors_confirmed=bool(confirmed),
        days=window.days,
        window_from=window_from,
        window_to=window_to,
        branded=scope.segment,
        engine=scope.engine,
        topic=scope.topic,
        answers=answers,
        brands=tuple(ranked_brands),
        daily=brand_days.daily,
        top_domains=tuple(
            RankedDomain(
                domain=domain,
                answers=count,
                share_of_answers=count / answers if answers else 0.0,
                urls=domain_urls.get(domain, 0),
                is_target=domain in targets,
                # Only a competitor in the catalog is labeled one. Brands the fallback ranks are only mentioned.
                is_competitor=domain in named,
            )
            for domain, count in top_domains
        ),
        top_pages=tuple(
            RankedPage(
                url=page.url,
                answers=page.answers,
                share_of_answers=page.answers / answers if answers else 0.0,
                is_target=page.domain in targets,
            )
            for page in citations.top_pages()
        ),
    )


@frozen
class _CitedPage:
    url: str
    domain: str
    answers: int


@frozen
class _BrandDays:
    """Answers and mentions per brand, as [answers, mentioning], in each window, and the current window per day."""

    current: defaultdict[str, list[int]]
    previous: defaultdict[str, list[int]]
    daily: tuple[RankedBrandDay, ...]


class _Citations:
    """Cited registrable domains and pages across the answered checks in a window, counted in Postgres
    once per answer from the stored cited URL rows and their first-citation flags."""

    def __init__(
        self, team_id: int, *, since: dt.datetime, until: dt.datetime, scope_params: list[str | bool | None]
    ) -> None:
        self._params: list[Any] = [team_id, since, until, team_id, since, until, *scope_params]

    def ranked_domains(self) -> list[tuple[str, int]]:
        """Every cited registrable domain with the answers that cited it, most cited first."""
        with connection.cursor() as cursor:
            cursor.execute(_DOMAIN_ANSWERS_SQL, [*self._params, *self._params])
            counts = dict(cursor.fetchall())
        return _ranked(counts, len(counts))

    def urls_per_domain(self, domains: list[str]) -> dict[str, int]:
        if not domains:
            return {}
        with connection.cursor() as cursor:
            cursor.execute(_DOMAIN_URLS_SQL, [*self._params, domains])
            return dict(cursor.fetchall())

    def top_pages(self) -> list[_CitedPage]:
        with connection.cursor() as cursor:
            cursor.execute(_PAGES_SQL, [*self._params, *self._params, MAX_RANKED_PAGES])
            return [_CitedPage(url=url, domain=domain, answers=count) for url, domain, count in cursor.fetchall()]


def _catalog_competitors(team_id: int, status: BrandStatus) -> dict[str, str]:
    rows = (
        AEOBrand.objects.for_team(team_id)
        .filter(kind=BrandKind.COMPETITOR.value, status=status.value)
        .order_by("domain")
        .values_list("domain", "name")[:MAX_RANKED_COMPETITORS]
    )
    return dict(rows)


def _catalog_brand_ids(team_id: int) -> dict[str, uuid.UUID]:
    return dict(AEOBrand.objects.for_team(team_id).values_list("domain", "id"))


def _catalog_exclusions(team_id: int) -> set[str]:
    """Domains a person ignored or confirmed as something other than a competitor, so the fallback skips them."""
    rows = AEOBrand.objects.for_team(team_id).filter(
        Q(status=BrandStatus.IGNORED.value)
        | (Q(status=BrandStatus.CONFIRMED.value) & ~Q(kind=BrandKind.COMPETITOR.value))
    )
    return set(rows.values_list("domain", flat=True))


def _competitors(
    ranked_domains: list[tuple[str, int]],
    targets: set[str],
    target_names: tuple[str, ...],
    *,
    catalog_excluded: set[str],
) -> list[str]:
    # The project's own brand on another domain (example.de for example.com) is not a competitor.
    excluded = NON_BRAND_NAMES | set(target_names)
    competitors: list[str] = []
    for domain, _ in ranked_domains:
        if len(competitors) == MAX_RANKED_COMPETITORS:
            break
        if domain not in targets and domain not in catalog_excluded and _brand_name(domain) not in excluded:
            competitors.append(domain)
    return competitors


def _brand_days(
    team_id: int,
    *,
    brands: list[tuple[str, tuple[uuid.UUID, ...], bool]],
    timezone_name: str,
    since: dt.datetime,
    until: dt.datetime,
    window_from: dt.date,
    scope: CheckScope,
) -> _BrandDays:
    current: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    previous: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    if not brands:
        return _BrandDays(current=current, previous=previous, daily=())
    pairs = [(brand_id, domain) for domain, brand_ids, _ in brands for brand_id in brand_ids]
    with connection.cursor() as cursor:
        cursor.execute(
            _BRAND_DAYS_SQL,
            {
                "timezone": timezone_name,
                # The ORM reads above map a child environment to its parent; raw SQL has to do the same.
                "team_id": resolve_effective_team_id(team_id),
                "since": since,
                "until": until,
                "brand_ids": [brand_id for brand_id, _ in pairs],
                "brand_domains": [domain for _, domain in pairs],
                "domains": [domain for domain, _, _ in brands],
                "target_domain": next((domain for domain, _, is_target in brands if is_target), None),
                **named_scope_sql_params(scope),
            },
        )
        rows = cursor.fetchall()
    return _tally_brand_days(rows, window_from)


def _tally_brand_days(rows: list[tuple[str, dt.date, int, int]], window_from: dt.date) -> _BrandDays:
    current: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    previous: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    daily: list[RankedBrandDay] = []
    for domain, day, answers, mentioning in rows:
        totals = current if day >= window_from else previous
        totals[domain][0] += answers
        totals[domain][1] += mentioning
        if day >= window_from:
            daily.append(
                RankedBrandDay(date=day, domain=domain, answers=answers, visibility=_share(answers, mentioning))
            )
    return _BrandDays(
        current=current, previous=previous, daily=tuple(sorted(daily, key=lambda row: (row.date, row.domain)))
    )


def _brand_days_from_run_stats(
    team_id: int,
    *,
    brands: list[tuple[str, tuple[uuid.UUID, ...], bool]],
    timezone_name: str,
    since: dt.datetime,
    until: dt.datetime,
    window_from: dt.date,
    scope: CheckScope,
) -> _BrandDays:
    """`_brand_days` summed from the run stats. Only a competitor's own rows count for it, and the target
    counts the stats' `own_mentioned`, which holds every own brand and the citations of the own domains."""
    if not brands:
        return _BrandDays(current=defaultdict(lambda: [0, 0]), previous=defaultdict(lambda: [0, 0]), daily=())
    tz = ZoneInfo(timezone_name)
    since_day = since.astimezone(tz).date()
    until_day = (until - dt.timedelta(microseconds=1)).astimezone(tz).date()
    answers: defaultdict[dt.date, int] = defaultdict(int)
    target: defaultdict[dt.date, int] = defaultdict(int)
    for row in run_stats.check_slices(team_id, scope=scope, since=since_day, until=until_day):
        answers[row["day"]] += row["checks"] - row["failed"]
        target[row["day"]] += row["own_mentioned"]
    competitors = {brand_ids[0]: domain for domain, brand_ids, is_target in brands if not is_target}
    mentioning = run_stats.brand_days(
        team_id, brand_ids=list(competitors), scope=scope, since=since_day, until=until_day
    )
    rows = [
        (domain, day, day_answers, target[day] if is_target else mentioning.get((brand_ids[0], day), 0))
        for day, day_answers in answers.items()
        if day_answers
        for domain, brand_ids, is_target in brands
    ]
    return _tally_brand_days(rows, window_from)


def _positive_share(answered: QuerySet[AEOCitationCheck]) -> float | None:
    counts = answered.aggregate(
        scored=Count("id", filter=Q(brand_sentiment__isnull=False)),
        positive=Count("id", filter=Q(brand_sentiment="positive")),
    )
    return counts["positive"] / counts["scored"] if counts["scored"] else None


def _brand_positive_shares(
    team_id: int, answered: QuerySet[AEOCitationCheck], brand_ids: list[uuid.UUID]
) -> dict[uuid.UUID, float]:
    """Per competitor, the share of the answers naming it whose sentences about it were scored positive.
    A brand with no scored answer is left out, so it reads as not scored rather than as 0%."""
    if not brand_ids:
        return {}
    rows = (
        AEOCheckBrand.objects.for_team(team_id)
        .filter(brand_id__in=brand_ids, citation_check_id__in=answered.values("id"), sentiment__in=SENTIMENT_LABELS)
        .values("brand_id")
        .annotate(scored=Count("id"), positive=Count("id", filter=Q(sentiment="positive")))
    )
    return {row["brand_id"]: row["positive"] / row["scored"] for row in rows}


def _brand_name(domain: str) -> str:
    return (_DOMAIN_PARTS(domain).domain or domain).lower()


def _share(answers: int, mentioning: int) -> float | None:
    return mentioning / answers if answers else None


# Tracking that started inside the window before leaves that window with a handful of answers, and a share of a
# handful swings far enough to show a large change that is not real.
MIN_PREVIOUS_ANSWERS_RATIO = 0.25


def comparable_previous_share(current: list[int], previous: list[int]) -> float | None:
    """The share in the window before, or None when that window has too few answers to compare with this one."""
    current_answers, previous_answers = current[0], previous[0]
    if previous_answers < current_answers * MIN_PREVIOUS_ANSWERS_RATIO:
        return None
    return _share(*previous)


def _ranked(counter: Mapping[str, int], limit: int) -> list[tuple[str, int]]:
    # Ties break on the value, so the order is stable between two requests.
    return sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:limit]
