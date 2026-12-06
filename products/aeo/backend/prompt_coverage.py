"""Which tracked brands each prompt's answers name over a window: the own brand, the tracked competitors, or both.

The prompt list filters on it (such as the prompts whose answers name a competitor and never the own brand)
and shows it per row. Every read stays inside the window indexes of the checks and the brand rows, so the answer
text and the wide check rows are never loaded. The own brand is read from the check's own columns, as the
mention rate is, and a competitor from its stored brand rows, as the rankings count it.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from typing import Any

from django.db.models import Q

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.utils import execute_with_timeout

from products.aeo.backend import catalog
from products.aeo.backend.brand import brand_names
from products.aeo.backend.facade.contracts import PromptBrandCoverage, PromptBrandMention, PromptCoverage
from products.aeo.backend.models import AEOBrand
from products.aeo.backend.rankings import ranked_competitors, registrable_domain
from products.aeo.backend.scope import CheckScope
from products.aeo.backend.window import CheckWindow

# The answered checks of the team's prompts in a window, and whether each one named the own brand.
# Answers to an older wording of the prompt count too: reading the version would load the wide rows.
_ANSWERED_SQL = """
    answered AS MATERIALIZED (
        SELECT check_row.id, check_row.prompt_id,
            check_row.cited OR coalesce(check_row.names_brand, false) AS own_named
        FROM posthog_aeo_citation_check AS check_row
        WHERE check_row.team_id = %(team_id)s AND check_row.created_at >= %(since)s
            AND check_row.created_at < %(until)s AND check_row.check_failed = false
            AND (%(engine)s::text IS NULL OR check_row.engine = %(engine)s)
            AND (%(prompt_ids)s::uuid[] IS NULL OR check_row.prompt_id = ANY(%(prompt_ids)s::uuid[]))
    )
"""

# The brand rows of an answered check that name one of the brands. A plain join, not a correlated subquery or a
# CTE: the planner then sees both row counts, and picks a hash join over the window for many checks and the
# per-check unique index for one page, instead of rescanning every brand row once per check.
_NAMED_JOIN_SQL = """
    posthog_aeo_check_brand AS check_brand ON check_brand.citation_check_id = answered.id
        AND check_brand.team_id = %(team_id)s AND check_brand.created_at >= %(since)s
        AND check_brand.created_at < %(until)s AND (check_brand.mentioned OR check_brand.cited)
        AND check_brand.brand_id = ANY(%(brand_ids)s::uuid[])
"""

# Fixed predicates, chosen by the enum, so no request text reaches the SQL.
_COVERAGE_HAVING = {
    PromptCoverage.COMPETITORS_ONLY: "NOT bool_or(own_named) AND bool_or(competitor_named)",
    PromptCoverage.SHARED: "bool_or(own_named) AND bool_or(competitor_named)",
    PromptCoverage.OWN_ONLY: "bool_or(own_named) AND NOT bool_or(competitor_named)",
    PromptCoverage.NEITHER: "NOT bool_or(own_named) AND NOT bool_or(competitor_named)",
}

_PER_CHECK_SQL = f"""
    per_check AS (
        SELECT answered.id, answered.prompt_id, answered.own_named,
            count(check_brand.brand_id) > 0 AS competitor_named
        FROM answered
        LEFT JOIN {_NAMED_JOIN_SQL}
        GROUP BY answered.id, answered.prompt_id, answered.own_named
    )
"""

_MATCHING_PROMPTS_SQL = f"""
    WITH {_ANSWERED_SQL}, {_PER_CHECK_SQL}
    SELECT prompt_id FROM per_check GROUP BY prompt_id HAVING {{having}}
"""

# The own brand is a column of the check, so a filter on it alone reads no brand rows.
_OWN_NAMED_PROMPTS_SQL = f"""
    WITH {_ANSWERED_SQL}
    SELECT prompt_id FROM answered GROUP BY prompt_id HAVING bool_or(own_named)
"""

_PROMPT_TOTALS_SQL = f"""
    WITH {_ANSWERED_SQL}, {_PER_CHECK_SQL}
    SELECT prompt_id, count(*), count(*) FILTER (WHERE own_named), count(*) FILTER (WHERE competitor_named),
        count(*) FILTER (WHERE own_named OR competitor_named)
    FROM per_check
    GROUP BY prompt_id
"""

# A check has at most one row per brand, so each row is one answer naming that brand.
_PROMPT_BRANDS_SQL = f"""
    WITH {_ANSWERED_SQL}
    SELECT answered.prompt_id, check_brand.brand_id, count(*)
    FROM answered
    JOIN {_NAMED_JOIN_SQL}
    GROUP BY answered.prompt_id, check_brand.brand_id
"""


# Caps each coverage statement, so a project with a long citation history can't hold a worker and a connection
# for a whole request timeout. The reads use the window indexes and finish far below it.
COVERAGE_STATEMENT_TIMEOUT_MS = 10_000


@frozen
class TrackedBrands:
    own_domain: str | None
    own_name: str
    # Catalog id to (domain, name) of each tracked competitor.
    competitors: dict[uuid.UUID, tuple[str, str]]


def tracked_brands(team_id: int, window: CheckWindow, scope: CheckScope) -> TrackedBrands:
    """The own brand and the competitors that coverage reads. Without catalog competitors this aggregates the
    window's citations, so a request resolves it once and passes it to each read."""
    own_domains = catalog.own_domains(team_id)
    # The competitors the rankings and the brand menu show for the same window and scope, so a prompt that
    # names only competitors names the brands the person sees ranked.
    # Without catalog competitors this aggregates the window's citations, so it gets the coverage statements' cap.
    with execute_with_timeout(COVERAGE_STATEMENT_TIMEOUT_MS):
        named = ranked_competitors(team_id, own_domains, window=window, scope=scope)
    ids = dict(AEOBrand.objects.for_team(team_id).filter(domain__in=named).values_list("domain", "id"))
    return TrackedBrands(
        own_domain=registrable_domain(own_domains[0].lower()) if own_domains else None,
        # The name of the domain the mention shows, so the label stays one name however many own domains there are.
        own_name=brand_names(own_domains[:1])[0] if own_domains else "",
        competitors={ids[domain]: (domain, name) for domain, name in named.items() if domain in ids},
    )


def _params(
    team_id: int,
    window: CheckWindow,
    *,
    engine: str | None,
    brand_ids: list[uuid.UUID],
    prompt_ids: list[uuid.UUID] | None = None,
) -> dict[str, Any]:
    return {
        # Raw SQL has to map a child environment to its parent, as the ORM reads do.
        "team_id": resolve_effective_team_id(team_id),
        "since": window.start,
        "until": window.until,
        "engine": engine,
        "brand_ids": brand_ids,
        "prompt_ids": prompt_ids,
    }


def coverage_filter(
    team_id: int, window: CheckWindow, *, scope: CheckScope, tracked: TrackedBrands | None, coverage: PromptCoverage
) -> Q:
    """`AEOPrompt` rows whose answers in the window fall in `coverage`. A prompt with no answer there is left out.
    `tracked` comes from `tracked_brands` for the same window and scope; only the scope's engine narrows the answers.
    `OWN_NAMED` reads the own brand only, so it takes no `tracked`; every other coverage needs it."""
    if coverage == PromptCoverage.OWN_NAMED:
        return _matching(_OWN_NAMED_PROMPTS_SQL, _params(team_id, window, engine=scope.engine, brand_ids=[]))
    if tracked is None:
        raise ValueError(f"coverage {coverage} compares the tracked competitors, so it needs tracked")
    return _matching(
        _MATCHING_PROMPTS_SQL.format(having=_COVERAGE_HAVING[coverage]),
        _params(team_id, window, engine=scope.engine, brand_ids=list(tracked.competitors)),
    )


def brand_filter(team_id: int, window: CheckWindow, *, scope: CheckScope, domain: str) -> Q:
    """`AEOPrompt` rows whose answers in the window named the catalog brand on `domain`. Any of the own domains
    stands for the own brand, as does the registrable domain the rankings show for it. A domain outside the
    catalog matches nothing."""
    raw = domain.strip().lower()
    # The catalog keeps some publisher subdomains, such as news.ycombinator.com, as brands of their own.
    catalog_domain = catalog.registrable_domain(raw if "//" in raw else f"//{raw}")
    if catalog_domain is None:
        return Q(pk__in=[])
    own_domains = catalog.own_domains(team_id)
    brand_id = (
        None
        if catalog_domain in own_domains
        else AEOBrand.objects.for_team(team_id).filter(domain=catalog_domain).values_list("id", flat=True).first()
    )
    brand_ids: list[uuid.UUID] = []
    if brand_id is not None:
        having = "bool_or(competitor_named)"
        brand_ids = [brand_id]
    elif catalog_domain in own_domains or registrable_domain(raw) in {registrable_domain(own) for own in own_domains}:
        having = "bool_or(own_named)"
    else:
        return Q(pk__in=[])
    return _matching(
        _MATCHING_PROMPTS_SQL.format(having=having), _params(team_id, window, engine=scope.engine, brand_ids=brand_ids)
    )


def _matching(sql: str, params: dict[str, Any]) -> Q:
    # Run once here, so the page and the count do not each run it again.
    with execute_with_timeout(COVERAGE_STATEMENT_TIMEOUT_MS) as cursor:
        cursor.execute(sql, params)
        return Q(pk__in=[row[0] for row in cursor.fetchall()])


def brand_coverage(
    team_id: int,
    prompt_ids: list[uuid.UUID],
    window: CheckWindow,
    *,
    scope: CheckScope,
    tracked: TrackedBrands,
    exclude_own_brand: bool = False,
) -> dict[uuid.UUID, PromptBrandCoverage]:
    """Per prompt, who its answers in the window named. With `exclude_own_brand`, the own brand is left out of
    the brands and of the relevancy, which then reads as the share of answers naming a competitor. A prompt with
    no answer in the window is left out."""
    if not prompt_ids:
        return {}
    params = _params(team_id, window, engine=scope.engine, brand_ids=list(tracked.competitors), prompt_ids=prompt_ids)
    with execute_with_timeout(COVERAGE_STATEMENT_TIMEOUT_MS) as cursor:
        cursor.execute(_PROMPT_TOTALS_SQL, params)
        totals = cursor.fetchall()
        cursor.execute(_PROMPT_BRANDS_SQL, params)
        brand_rows = cursor.fetchall()

    named: defaultdict[uuid.UUID, list[tuple[uuid.UUID, int]]] = defaultdict(list)
    for prompt_id, brand_id, answers in brand_rows:
        named[prompt_id].append((brand_id, answers))

    result: dict[uuid.UUID, PromptBrandCoverage] = {}
    for prompt_id, answers, own, competitor, relevant in totals:
        mentions = [
            PromptBrandMention(
                domain=tracked.competitors[brand_id][0],
                name=tracked.competitors[brand_id][1],
                is_own=False,
                share=count / answers,
            )
            for brand_id, count in named[prompt_id]
        ]
        if own and tracked.own_domain and not exclude_own_brand:
            mentions.append(
                PromptBrandMention(domain=tracked.own_domain, name=tracked.own_name, is_own=True, share=own / answers)
            )
        result[prompt_id] = PromptBrandCoverage(
            answers=answers,
            own_mentioned=own > 0,
            competitor_mentioned=competitor > 0,
            relevancy=(competitor if exclude_own_brand else relevant) / answers,
            brands=tuple(sorted(mentions, key=lambda mention: (-mention.share, not mention.is_own, mention.domain))),
        )
    return result
