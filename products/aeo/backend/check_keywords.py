"""Which keywords of the team's list each answer uses, matched when the answer is stored.

The keyword report counts, per keyword, the checks whose prompt, searches or answer text contain it.
Matching every answer at read time made the report scan the text of the whole window, so the matches
are written once per check and keyword, in `posthog_aeo_check_keyword`, and the report counts rows.

Matching runs in SQL with the expressions the report used: Postgres `lower`, `strpos`, and a count of
uses without overlaps. So a stored row says what the read-time match said for the same check.
"""

from __future__ import annotations

import uuid
import datetime as dt
from collections.abc import Iterable, Sequence

from django.db import connection, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from redis.lock import Lock

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.redis import get_client

from products.aeo.backend.models import AEOCheckKeyword, AEOCitationCheck, AEOKeyword
from products.aeo.backend.stored_results import bump_data_version_on_commit

MATCH_BATCH_SIZE = 1000

# A check's searches are joined with newlines, which a keyword can't contain, so no match spans two
# searches. A failed check has no answer to measure, so it gets no rows.
_WRITE_SQL = """
    WITH answered AS MATERIALIZED (
        SELECT check_row.id, check_row.team_id, check_row.created_at,
            lower(check_row.prompt_text) AS prompt_text,
            lower(coalesce(check_row.answer_text, '')) AS answer_text,
            lower(array_to_string(ARRAY(
                SELECT jsonb_array_elements_text(
                    CASE WHEN jsonb_typeof(check_row.search_queries) = 'array' THEN check_row.search_queries ELSE '[]'::jsonb END
                )
            ), E'\\n')) AS searches
        FROM posthog_aeo_citation_check AS check_row
        WHERE check_row.team_id = %(team_id)s AND check_row.id = ANY(%(check_ids)s::uuid[])
            AND check_row.check_failed = false
    ),
    matched AS (
        SELECT answered.id AS citation_check_id, answered.team_id, answered.created_at, keyword.id AS keyword_id,
            strpos(answered.prompt_text, keyword.keyword) > 0 AS in_prompt,
            strpos(answered.searches, keyword.keyword) > 0 AS in_searches,
            CASE WHEN strpos(answered.answer_text, keyword.keyword) > 0
                THEN (length(answered.answer_text) - length(replace(answered.answer_text, keyword.keyword, '')))
                    / length(keyword.keyword)
                ELSE 0
            END AS uses
        FROM answered
        JOIN posthog_aeo_keyword AS keyword ON keyword.team_id = %(team_id)s
        WHERE (%(keyword_ids)s::uuid[] IS NULL OR keyword.id = ANY(%(keyword_ids)s::uuid[]))
    )
    INSERT INTO posthog_aeo_check_keyword
        (id, team_id, citation_check_id, keyword_id, created_at, in_prompt, in_searches, uses)
    SELECT gen_random_uuid(), team_id, citation_check_id, keyword_id, created_at, in_prompt, in_searches, uses
    FROM matched
    WHERE in_prompt OR in_searches OR uses > 0
"""


def write_check_keywords(
    team_id: int, check_ids: Sequence[uuid.UUID], *, keyword_ids: Sequence[uuid.UUID] | None = None
) -> int:
    """Write the keyword rows of checks that are already saved, and return how many rows it wrote.

    The rows of these checks are replaced, so a repeated call writes the same rows. With `keyword_ids`,
    only those keywords' rows are replaced; without, every keyword of the team's list is matched and the
    checks are marked matched."""
    if not check_ids:
        return 0
    team_id = resolve_effective_team_id(team_id)
    with transaction.atomic():
        existing = AEOCheckKeyword.objects.for_team(team_id, canonical=True).filter(citation_check_id__in=check_ids)
        if keyword_ids is not None:
            existing = existing.filter(keyword_id__in=keyword_ids)
        existing.delete()
        with connection.cursor() as cursor:
            cursor.execute(
                _WRITE_SQL,
                {
                    "team_id": team_id,
                    "check_ids": list(check_ids),
                    "keyword_ids": list(keyword_ids) if keyword_ids is not None else None,
                },
            )
            written = cursor.rowcount
        if keyword_ids is None:
            AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(id__in=check_ids).update(
                keywords_matched_at=timezone.now()
            )
        return written


@frozen
class _ResumePoint:
    """The last check a pass matched. Pages run from the newest check down, so the pass resumes below it."""

    created_at: dt.datetime
    id: uuid.UUID


def _check_id_pages(
    checks: QuerySet[AEOCitationCheck], *, after: _ResumePoint | None = None
) -> Iterable[tuple[list[uuid.UUID], _ResumePoint]]:
    # Keyset pages from the newest check down, which the team's window index serves.
    query = checks.order_by("-created_at", "-id").values_list("created_at", "id")
    last = after
    while page := list(
        (
            query.filter(Q(created_at__lt=last.created_at) | Q(created_at=last.created_at, id__lt=last.id))
            if last
            else query
        )[:MATCH_BATCH_SIZE]
    ):
        last = _ResumePoint(created_at=page[-1][0], id=page[-1][1])
        yield [check_id for _, check_id in page], last


@frozen
class KeywordMatchResult:
    checks: int
    keywords: int
    rows: int


def match_new_keywords(team_id: int) -> KeywordMatchResult:
    """Write the rows of the keywords that were never matched against the stored answers. Checks that were
    never matched get every keyword from `match_unmatched_checks`, and the runner matches each new check
    against the whole list, so once a keyword's history is matched it stays complete.

    The pass saves each keyword's place after every page, so one that its task's time limit stops
    resumes there."""
    team_id = resolve_effective_team_id(team_id)
    keywords = AEOKeyword.objects.for_team(team_id, canonical=True)
    pending = list(
        keywords.filter(history_matched_at__isnull=True).only(
            "id", "history_matched_before", "history_matched_before_id"
        )
    )
    if not pending:
        return KeywordMatchResult(checks=0, keywords=0, rows=0)
    groups: dict[_ResumePoint | None, list[uuid.UUID]] = {}
    for keyword in pending:
        resume = None
        if keyword.history_matched_before and keyword.history_matched_before_id:
            resume = _ResumePoint(created_at=keyword.history_matched_before, id=keyword.history_matched_before_id)
        groups.setdefault(resume, []).append(keyword.id)
    matched = AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(keywords_matched_at__isnull=False)
    read = 0
    written = 0
    for resume, keyword_ids in groups.items():
        for page, last in _check_id_pages(matched, after=resume):
            with transaction.atomic():
                written += write_check_keywords(team_id, page, keyword_ids=keyword_ids)
                keywords.filter(id__in=keyword_ids).update(
                    history_matched_before=last.created_at, history_matched_before_id=last.id
                )
            read += len(page)
        keywords.filter(id__in=keyword_ids).update(
            history_matched_at=timezone.now(), history_matched_before=None, history_matched_before_id=None
        )
    bump_data_version_on_commit(team_id)
    return KeywordMatchResult(checks=read, keywords=len(pending), rows=written)


def match_unmatched_checks(team_id: int) -> KeywordMatchResult:
    """Write the keyword rows of the checks that have none yet: checks recorded before the rows existed,
    and any whose write failed after its check. A matched check leaves the set, so a pass that its task's
    time limit stops resumes with the checks it did not reach."""
    team_id = resolve_effective_team_id(team_id)
    unmatched = AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(keywords_matched_at__isnull=True)
    return _match_every_keyword(team_id, unmatched)


def match_run_keywords(team_id: int, run_id: str) -> KeywordMatchResult:
    """Write the keyword rows of one run's checks again, against the list of now. The runner matched them
    against the list of the moment, which a keyword added during the run changed since."""
    team_id = resolve_effective_team_id(team_id)
    return _match_every_keyword(
        team_id, AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(run_id=run_id)
    )


def _match_every_keyword(team_id: int, checks: QuerySet[AEOCitationCheck]) -> KeywordMatchResult:
    read = 0
    written = 0
    for page, _ in _check_id_pages(checks):
        written += write_check_keywords(team_id, page)
        read += len(page)
    if read:
        bump_data_version_on_commit(team_id)
    return KeywordMatchResult(checks=read, keywords=0, rows=written)


def has_unmatched_checks(team_id: int) -> bool:
    """Whether any check waits for its keyword rows. `aeo_check_kw_unmatched_idx` holds only those checks."""
    return (
        AEOCitationCheck.objects.for_team(resolve_effective_team_id(team_id), canonical=True)
        .filter(keywords_matched_at__isnull=True)
        .exists()
    )


def has_new_keywords(team_id: int) -> bool:
    team_id = resolve_effective_team_id(team_id)
    return AEOKeyword.objects.for_team(team_id, canonical=True).filter(history_matched_at__isnull=True).exists()


def has_pending_keyword_rows(team_id: int) -> bool:
    """Whether a keyword waits for the pass over its history, or a check for its rows."""
    return has_new_keywords(team_id) or has_unmatched_checks(team_id)


def keyword_enrich_lock(team_id: int, *, timeout: int) -> Lock:
    """The team's lock for matching keywords. The task and the backfill command both take it, so two passes
    never delete and insert the same rows at once."""
    return get_client().lock(f"aeo_check_keywords_enrich:{team_id}", timeout=timeout)


@frozen
class KeywordEnrichResult:
    new: KeywordMatchResult
    unmatched: KeywordMatchResult
    run: KeywordMatchResult | None


def enrich_check_keywords(team_id: int, *, run_id: str | None = None) -> KeywordEnrichResult:
    """Bring the team's keyword rows up to date: match the history of new keywords, then the checks that
    have no rows, then the run's checks."""
    new = match_new_keywords(team_id)
    unmatched = match_unmatched_checks(team_id)
    run = match_run_keywords(team_id, run_id) if run_id else None
    return KeywordEnrichResult(new=new, unmatched=unmatched, run=run)
