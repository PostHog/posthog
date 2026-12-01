"""Facts about an answer that depend on nothing but the answer: the URLs it cites, the searches
the engine ran, and the start of its text.

They are written once, when the check is. Each URL and search gets one narrow row, so the reads that
rank cited domains, pages and searches count those rows and never unpack the JSON columns of the wide
check row. The start of the text is a column of the check, so a list of checks never reads a whole answer.
"""

from __future__ import annotations

import uuid
import datetime as dt
from collections.abc import Sequence
from urllib.parse import urlparse

from django.db.models import Q, Value
from django.db.models.functions import Coalesce, Length, Substr
from django.db.models.lookups import GreaterThan

from posthog.models.scoping.manager import resolve_effective_team_id

from products.aeo.backend.facade.contracts import ANSWER_SNIPPET_CHARS
from products.aeo.backend.models import CHECK_FACT_TEXT_MAX_LENGTH, AEOCheckCitation, AEOCheckSearch, AEOCitationCheck
from products.aeo.backend.page_urls import page_url
from products.aeo.backend.rankings import registrable_domain
from products.aeo.backend.stored_results import bump_data_version_on_commit

BACKFILL_BATCH_SIZE = 500


def normalize_search(query: str) -> str:
    """A search as the reads group it: lowercased, with whitespace collapsed."""
    return " ".join(query.split()).lower()


def _host(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return host if len(host) <= 255 else ""


# Each update sets its rows by id in one CASE per field, which grows with every row it holds.
FLAG_UPDATE_BATCH_SIZE = 1000


def citation_rows(check: AEOCitationCheck) -> list[AEOCheckCitation]:
    urls = [url for url in check.cited_urls or [] if isinstance(url, str) and url]
    cited = [(url, _host(url)) for url in urls]
    # The check keeps the hosts of every citation but only its first URLs. A host cited further down
    # gets a row without a URL, so the count of answers that cite a domain stays whole.
    with_url = {host for _, host in cited}
    beyond = [host.lower() for host in check.top_cited_domains or [] if isinstance(host, str) and host]
    cited += [("", host) for host in dict.fromkeys(beyond) if host not in with_url and len(host) <= 255]
    rows = [
        AEOCheckCitation(
            team_id=check.team_id,
            citation_check_id=check.id,
            created_at=check.created_at,
            position=position,
            url=url[:CHECK_FACT_TEXT_MAX_LENGTH],
            host=host,
            domain=registrable_domain(host) if host else "",
        )
        for position, (url, host) in enumerate(cited, start=1)
    ]
    mark_first_citations(rows)
    return rows


def mark_first_citations(rows: Sequence[AEOCheckCitation]) -> None:
    """Set which rows are their answer's first citation of a domain and of a page. Two URLs that differ only
    in tracking parameters are one page, as the page counts group them. The rows of each check must all be
    here, in position order."""
    domains: set[tuple[uuid.UUID, str]] = set()
    urls: set[tuple[uuid.UUID, str]] = set()
    for row in rows:
        domain, url = (row.citation_check_id, row.domain), (row.citation_check_id, page_url(row.url))
        row.first_of_domain = bool(row.domain) and domain not in domains
        row.first_of_url = bool(row.url) and url not in urls
        domains.add(domain)
        urls.add(url)


def search_rows(check: AEOCitationCheck) -> list[AEOCheckSearch]:
    queries = (
        normalize_search(query)[:CHECK_FACT_TEXT_MAX_LENGTH]
        for query in check.search_queries or []
        if isinstance(query, str)
    )
    return [
        AEOCheckSearch(team_id=check.team_id, citation_check_id=check.id, created_at=check.created_at, query=query)
        # dict.fromkeys drops the repeats and keeps the order the engine searched in.
        for query in dict.fromkeys(queries)
        if query
    ]


def write_facts(checks: list[AEOCitationCheck]) -> None:
    """Write the fact rows of checks that are already saved. A row that exists is left alone, so a
    repeated call, from a retried run or from the backfill, adds nothing."""
    if not checks:
        return
    # Every check of one call belongs to one team: a run and a backfill page are both per team.
    team_id = checks[0].team_id
    citations = AEOCheckCitation.objects.for_team(team_id, canonical=True)
    citations.bulk_create([row for check in checks for row in citation_rows(check)], ignore_conflicts=True)
    # Rows written before the first-citation flags existed are kept by the insert above, so they get the
    # flags here. A check's rows are always written together, so all of them lack the flags or none do.
    unmarked = citations.filter(citation_check_id__in=[check.id for check in checks], first_of_domain__isnull=True)
    if unmarked.exists():
        rows = list(
            unmarked.only("id", "citation_check_id", "position", "url", "domain").order_by(
                "citation_check_id", "position"
            )
        )
        mark_first_citations(rows)
        citations.bulk_update(rows, ["first_of_domain", "first_of_url"], batch_size=FLAG_UPDATE_BATCH_SIZE)
    AEOCheckSearch.objects.for_team(team_id, canonical=True).bulk_create(
        [row for check in checks for row in search_rows(check)], ignore_conflicts=True
    )


def has_checks_without_facts(team_id: int) -> bool:
    """Whether the team has a check from before the fact rows, or their first-citation flags, existed. The
    backfill writes the newest check first and the oldest last, so the oldest check that cites anything has
    flagged rows only once the backfill reached the end."""
    team_id = resolve_effective_team_id(team_id)
    oldest = (
        AEOCitationCheck.objects.for_team(team_id, canonical=True)
        .exclude(cited_urls=[])
        .order_by("created_at", "id")
        .values_list("id", flat=True)
        .first()
    )
    if oldest is None:
        return False
    oldest_rows = AEOCheckCitation.objects.for_team(team_id, canonical=True).filter(citation_check_id=oldest)
    return list(oldest_rows.values_list("first_of_domain", flat=True)[:1]) in ([], [None])


def backfill_facts(team_id: int) -> int:
    """Write the fact rows of every check of the team. Returns how many checks it read."""
    # A child environment keeps its checks under its parent, as the runner writes them.
    team_id = resolve_effective_team_id(team_id)
    checks = (
        AEOCitationCheck.objects.for_team(team_id, canonical=True)
        .only("id", "team_id", "created_at", "cited_urls", "top_cited_domains", "search_queries")
        .order_by("-created_at", "-id")
    )
    read = 0
    last: AEOCitationCheck | None = None
    # Keyset pages with a database limit: behind PgBouncer, iterator() would buffer the whole result.
    # They follow (created_at, id) from the newest check down, which the team's window index serves. The
    # oldest check comes last, so `has_checks_without_facts` stays true after a pass that stopped early.
    while page := list(
        (
            checks.filter(Q(created_at__lt=last.created_at) | Q(created_at=last.created_at, id__lt=last.id))
            if last
            else checks
        )[:BACKFILL_BATCH_SIZE]
    ):
        last = page[-1]
        write_facts(page)
        read += len(page)
    bump_data_version_on_commit(team_id)
    return read


def has_checks_without_answer_snippet(team_id: int) -> bool:
    """Whether the team has a check from before the answer snippet existed. The backfill fills the newest
    check first and the oldest last, so the oldest check has a snippet only once the backfill reached the end."""
    team_id = resolve_effective_team_id(team_id)
    oldest = (
        AEOCitationCheck.objects.for_team(team_id, canonical=True)
        .order_by("created_at", "id")
        .values_list("answer_truncated", flat=True)[:1]
    )
    return list(oldest) == [None]


def backfill_answer_snippets(team_id: int) -> int:
    """Store the answer snippet of every check of the team that has none. Returns how many it filled."""
    team_id = resolve_effective_team_id(team_id)
    checks = AEOCitationCheck.objects.for_team(team_id, canonical=True)
    pending = checks.filter(answer_truncated__isnull=True).order_by("-created_at", "-id")
    filled = 0
    last: tuple[dt.datetime, uuid.UUID] | None = None
    # Keyset pages from the newest check down, as in `backfill_facts`, so a page never rereads the checks
    # the pages before it filled. A pass that stopped early leaves the oldest checks pending, and the next
    # one starts from the newest check without a snippet.
    while page := list(
        (
            pending.filter(Q(created_at__lt=last[0]) | Q(created_at=last[0], id__lt=last[1])) if last else pending
        ).values_list("created_at", "id")[:BACKFILL_BATCH_SIZE]
    ):
        last = page[-1]
        filled += checks.filter(id__in=[check_id for _, check_id in page], answer_truncated__isnull=True).update(
            answer_snippet=Substr("answer_text", 1, ANSWER_SNIPPET_CHARS),
            # Reads one character past the snippet rather than the whole answer. A failed check has no
            # answer, and its NULL length would leave it pending forever.
            answer_truncated=Coalesce(
                GreaterThan(Length(Substr("answer_text", 1, ANSWER_SNIPPET_CHARS + 1)), ANSWER_SNIPPET_CHARS),
                Value(False),
            ),
        )
    return filled
