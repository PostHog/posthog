from __future__ import annotations

import datetime as dt
import dataclasses
from collections import Counter, defaultdict
from typing import Any

from django.db.models import BooleanField, Case, F, Q, QuerySet, Value, When

from products.aeo.backend.brand import mention_filter
from products.aeo.backend.catalog import own_domains
from products.aeo.backend.engines import is_target_url, top_domains
from products.aeo.backend.facade.contracts import CheckMode, CitationGap, EngineAnswer
from products.aeo.backend.models import AEOCitationCheck, AEOPromptVersion
from products.aeo.backend.seeding import prompt_hash

MAX_GAP_URLS = 10
MAX_GAP_QUERIES = 10
# Answers run to tens of thousands of characters, so only the worst-cited gaps carry them.
MAX_GAPS_WITH_ANSWERS = 200


def _ranked(counter: Counter[str], limit: int) -> tuple[str, ...]:
    return tuple(value for value, _ in counter.most_common(limit))


def _gap_keys(first_hashes: dict[str, str], current_hashes: dict[str, str]) -> dict[str, str]:
    """Key each prompt's gap by its first version's hash, so a text edit keeps the key.

    A prompt reworded away from text X and a later prompt imported as X share X's first-version hash.
    Current hashes are unique per team, so a prompt whose first-version key is not unique falls back to
    its current hash."""
    candidates = {prompt_id: first_hashes.get(prompt_id, current) for prompt_id, current in current_hashes.items()}
    claimed = Counter(candidates.values())
    taken_by_current = set(current_hashes.values())
    return {
        prompt_id: key
        if key == current_hashes[prompt_id] or (claimed[key] == 1 and key not in taken_by_current)
        else current_hashes[prompt_id]
        for prompt_id, key in candidates.items()
    }


def list_citation_gaps(team_id: int, *, since: dt.datetime) -> list[CitationGap]:
    target_domains = own_domains(team_id)
    # Only the wording in use counts: checks of an older version describe a question nobody asks any more.
    # Checks recorded before versions existed carry no version and ran version 1.
    current_version = Q(prompt_version=F("prompt__current_version")) | Q(
        prompt_version__isnull=True, prompt__current_version=1
    )
    checks_in_window = (
        AEOCitationCheck.objects.for_team(team_id)
        .filter(created_at__gte=since, check_failed=False, prompt__active=True, mode=CheckMode.WEB_SEARCH)
        .filter(current_version)
    )
    rows = (
        checks_in_window.annotate(
            mentioned=Case(
                When(mention_filter(), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .order_by("-created_at")
        .values(
            "prompt_id",
            "prompt_hash",
            "prompt_text",
            "engine",
            "cited",
            "mentioned",
            "cited_urls",
            "target_urls",
            "search_queries",
            "created_at",
        )
    )

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row["prompt_id"])].append(dict(row))

    # A text edit changes `prompt_hash`, so the gap key comes from version 1, which never changes.
    first_versions = AEOPromptVersion.objects.for_team(team_id).filter(prompt_id__in=grouped.keys(), version=1)
    first_hashes = {
        str(prompt_id): prompt_hash(text) for prompt_id, text in first_versions.values_list("prompt_id", "text")
    }
    current_hashes = {prompt_id: checks[0]["prompt_hash"] for prompt_id, checks in grouped.items()}
    gap_keys = _gap_keys(first_hashes, current_hashes)

    gaps: list[CitationGap] = []
    for prompt_id, checks in grouped.items():
        cited_checks = sum(1 for check in checks if check["cited"])
        if cited_checks == len(checks):
            continue
        mentioned_checks = sum(1 for check in checks if check["mentioned"])

        engines = sorted({check["engine"] for check in checks})
        engines_citing = {check["engine"] for check in checks if check["cited"]}
        competitor_urls: Counter[str] = Counter()
        queries: Counter[str] = Counter()
        our_urls: Counter[str] = Counter()
        for check in checks:
            competitor_urls.update(url for url in check["cited_urls"] or [] if not is_target_url(url, target_domains))
            queries.update(check["search_queries"] or [])
            our_urls.update(check["target_urls"] or [])

        ranked_competitor_urls = _ranked(competitor_urls, MAX_GAP_URLS)
        domain_counts: Counter[str] = Counter()
        for url, count in competitor_urls.items():
            for domain in top_domains([url]):
                domain_counts[domain] += count

        latest = checks[0]
        gaps.append(
            CitationGap(
                prompt_id=prompt_id,
                prompt_hash=gap_keys[prompt_id],
                prompt_text=latest["prompt_text"],
                checks=len(checks),
                cited_checks=cited_checks,
                mentioned_checks=mentioned_checks,
                engines=tuple(engines),
                engines_not_citing=tuple(engine for engine in engines if engine not in engines_citing),
                competitor_urls=ranked_competitor_urls,
                competitor_domains=_ranked(domain_counts, MAX_GAP_URLS),
                engine_search_queries=_ranked(queries, MAX_GAP_QUERIES),
                our_cited_urls=_ranked(our_urls, MAX_GAP_URLS),
                latest_answers=(),
                last_checked_at=latest["created_at"],
            )
        )

    gaps.sort(key=lambda gap: (gap.cited_checks / gap.checks, -gap.checks))
    answers = _latest_answers(team_id, checks_in_window, [gap.prompt_id for gap in gaps[:MAX_GAPS_WITH_ANSWERS]])
    return [dataclasses.replace(gap, latest_answers=answers.get(gap.prompt_id, ())) for gap in gaps]


def _latest_answers(
    team_id: int, checks: QuerySet[AEOCitationCheck], prompt_ids: list[str]
) -> dict[str, tuple[EngineAnswer, ...]]:
    """Each prompt's latest answer on each engine, newest first."""
    if not prompt_ids:
        return {}
    # Pick the latest checks by id first, so the sort never carries answer text.
    latest_ids = (
        checks.filter(prompt_id__in=prompt_ids)
        .exclude(answer_text__isnull=True)
        .exclude(answer_text="")
        .order_by("prompt_id", "engine", "-created_at")
        .distinct("prompt_id", "engine")
        .values("id")
    )
    answers: dict[str, list[EngineAnswer]] = defaultdict(list)
    for prompt_id, engine, answer_text, created_at in (
        AEOCitationCheck.objects.for_team(team_id)
        .filter(id__in=latest_ids)
        .order_by("-created_at")
        .values_list("prompt_id", "engine", "answer_text", "created_at")
    ):
        answers[str(prompt_id)].append(
            EngineAnswer(engine=engine, answer_text=answer_text or "", checked_at=created_at)
        )
    return {prompt_id: tuple(prompt_answers) for prompt_id, prompt_answers in answers.items()}
