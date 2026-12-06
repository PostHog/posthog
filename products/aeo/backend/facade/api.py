"""Facade for the AEO product.

The only module other products (and core) are allowed to import for data
capabilities. Celery wiring is re-exported from facade/tasks.py.
"""

from __future__ import annotations

import re
import uuid
import datetime as dt
import threading
import contextlib
import dataclasses
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import (
    Aggregate,
    Avg,
    BooleanField,
    Case,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    TextField,
    Value,
    When,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce, Collate, Length, Lower, Substr, TruncDate
from django.db.models.lookups import GreaterThan
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.team import Team
from posthog.models.user import User
from posthog.redis import get_client

from products.aeo.backend import (
    auto_setup,
    brand_details,
    catalog,
    coverage_budget,
    dashboard,
    engine_settings,
    gaps,
    head_to_head,
    jev,
    keyword_suggestions,
    keywords,
    movers,
    prompt_coverage,
    prompt_limit,
    rankings,
    run_stats,
    run_stop,
    search_details,
    shadow,
    suggestions,
    topics,
)
from products.aeo.backend.brand import (
    brand_names,
    brand_pattern,
    branded_filter,
    check_segment_filter,
    mention_filter,
    segment_filter,
)
from products.aeo.backend.check_brands import catalog_identities, identity_of, mark_brands_stale, overlapping_brands
from products.aeo.backend.credits import raise_if_out_of_ai_credits
from products.aeo.backend.engines import MAX_PROMPT_LENGTH, is_target_host, top_domains
from products.aeo.backend.facade.contracts import (
    ANSWER_SNIPPET_CHARS,
    DEFAULT_DATE_FROM,
    KEYWORD_DEFAULT_DATE_FROM,
    PROMPT_TOPIC_MAX_LENGTH,
    Brand,
    BrandCreate,
    BrandCreateError,
    BrandDetail,
    BrandedSegment,
    BrandKind,
    BrandNotFoundError,
    BrandSentimentSentence,
    BrandSource,
    BrandStatus,
    BrandSyncResult,
    BrandUpdate,
    CheckMode,
    CitationGap,
    CitationRunSummary,
    CompetitorCandidate,
    EngineSetting,
    EngineSettingUpdate,
    Keyword,
    KeywordCreateResult,
    KeywordLimitError,
    KeywordModifierReport,
    KeywordReport,
    KeywordSuggestionJob,
    KeywordSuggestionRequest,
    LastRun,
    Prompt,
    PromptAuthor,
    PromptCheck,
    PromptCheckNotFoundError,
    PromptCitation,
    PromptCoverage,
    PromptDailyEngineStats,
    PromptEngineCheck,
    PromptEngineDomainShare,
    PromptEngineSentiment,
    PromptEngineStats,
    PromptImport,
    PromptImportResult,
    PromptNotFoundError,
    PromptSearchWord,
    PromptSetCounts,
    PromptSetDomain,
    PromptSetEngineCounts,
    PromptSetEngineTopicCounts,
    PromptSetHeadToHeadPrompts,
    PromptSetMovers,
    PromptSetOverview,
    PromptSetRankings,
    PromptSetSearch,
    PromptSetSearchDetail,
    PromptSetSearchPrompt,
    PromptSetTopicBrandPrompts,
    PromptSetTopicCounts,
    PromptStats,
    PromptSuggestionJob,
    PromptSuggestionRequest,
    PromptTextConflictError,
    PromptTopic,
    PromptTopicChange,
    PromptUpdate,
    PromptUpdateError,
    PromptVersion,
    SetupContext,
    SetupJob,
    SetupRequest,
    SetupRequestError,
    VisibilityDashboard,
)
from products.aeo.backend.models import AEOBrand, AEOCitationCheck, AEOPrompt, AEOPromptVersion
from products.aeo.backend.page_urls import page_url, page_url_sql
from products.aeo.backend.runner import run_citation_checks
from products.aeo.backend.scope import (
    NAMED_SCOPE_SQL,
    SCOPE_SQL,
    CheckScope,
    named_scope_sql_params,
    scope_filter,
    scope_sql_params,
    scope_without_segment,
)
from products.aeo.backend.seeding import PromptCandidate, normalize_prompt, prompt_hash, upsert_prompts
from products.aeo.backend.stored_results import bump_data_version_on_commit, stored_result
from products.aeo.backend.tasks.tasks import (
    capture_aeo_brand_reviewed_task,
    enrich_aeo_check_brands_task,
    enrich_aeo_check_keywords_task,
    holding_run_lease,
    recompute_aeo_own_citations_task,
    set_up_aeo_task,
    suggest_aeo_keywords_task,
    suggest_aeo_prompts_task,
)
from products.aeo.backend.window import CheckWindow, resolve_window


def run_citation_checks_for_team(team_id: int) -> CitationRunSummary:
    """Run the team's active prompt set against every configured answer engine
    and record one citation check per prompt x engine."""
    team = Team.objects.get(id=team_id)
    summary, _ = run_citation_checks(team)
    return summary


@contextlib.contextmanager
def hold_run_lease(team_id: int) -> Iterator[threading.Event | None]:
    """Hold the team's run lease while a run started by hand records checks. Yields the event that ends the
    run once the lease is lost, or None when a run is already in progress."""
    with holding_run_lease(team_id) as stop:
        yield stop


def list_citation_gaps(team_id: int, *, since: dt.datetime) -> list[CitationGap]:
    return gaps.list_citation_gaps(team_id, since=since)


def list_domains_across_teams(*, cited_since: dt.datetime) -> list[str]:
    """Every catalog brand's domain plus every host answers cited since `cited_since`, across all
    teams, for jobs that prepare per-domain assets such as favicons. The most cited hosts come
    first, so that a job that works through the list serves the hosts people see most before the
    long tail."""
    citations: Counter[str] = Counter()
    cited = (
        AEOCitationCheck.objects.unscoped()
        .filter(created_at__gte=cited_since)
        .values_list("top_cited_domains", flat=True)
        .iterator(chunk_size=2000)
    )
    for hosts in cited:
        citations.update(hosts or [])
    domains = set(AEOBrand.objects.unscoped().values_list("domain", flat=True)) | set(citations)
    domains.discard("")
    return sorted(domains, key=lambda domain: (-citations[domain], domain))


def list_prompts(
    team_id: int,
    *,
    limit: int,
    offset: int,
    topic: str | None = None,
    active: bool | None = None,
    include_archived: bool = False,
    needs_improvement: bool = False,
    branded: bool | None = None,
    timezone_name: str = "UTC",
    date_from: str | None = None,
    date_to: str | None = None,
    engine: str | None = None,
    coverage: PromptCoverage | None = None,
    brand: str | None = None,
    include_brand_coverage: bool = False,
    exclude_own_brand: bool = False,
) -> tuple[list[Prompt], int]:
    """One page of the team's prompt set and the total count, paged in SQL.
    A topic matches regardless of letter case, and a topic of "" selects the prompts that have no topic.
    `needs_improvement`, `coverage`, `brand` and, with `include_brand_coverage`, each prompt's `brand_coverage`
    read the answers from `date_from` to `date_to` in the team's timezone, from one engine when `engine` is set.
    Raises InvalidDateRangeError, only when one of those reads the window."""
    reads_window = needs_improvement or coverage is not None or bool(brand) or include_brand_coverage
    window = _window(timezone_name, date_from, date_to) if reads_window else None
    # The competitors that coverage and the brands read are the ones the rankings rank for the same filters.
    scope = CheckScope(
        segment=BrandedSegment.ALL
        if branded is None
        else BrandedSegment.BRANDED
        if branded
        else BrandedSegment.NON_BRANDED,
        engine=engine,
        topic=topic,
    )
    prompts = AEOPrompt.objects.for_team(team_id)
    if branded is not None:
        names_brand = branded_filter(catalog.own_domains(team_id), field="prompt")
        prompts = prompts.filter(names_brand if branded else ~names_brand)
    if not include_archived:
        prompts = prompts.filter(archived_at__isnull=True)
    if topic is not None:
        prompts = prompts.filter(topic__iexact=topic)
    if active is not None:
        prompts = prompts.filter(active=active)
    if needs_improvement and window is not None:
        # Only the current wording counts, as in citation gaps: checks before version 2 carry no version.
        answered = AEOCitationCheck.objects.for_team(team_id).filter(
            Q(prompt_version=OuterRef("current_version")) | Q(prompt_version__isnull=True, prompt__current_version=1),
            prompt_id=OuterRef("pk"),
            mode=CheckMode.WEB_SEARCH,
            check_failed=False,
            created_at__gte=window.start,
            created_at__lt=window.until,
        )
        if engine is not None:
            answered = answered.filter(engine=engine)
        prompts = prompts.filter(Exists(answered), ~Exists(answered.filter(cited=True)))
    # Resolving the competitors aggregates the window's citations, so it runs only when a read compares them.
    filters_on_competitors = coverage is not None and coverage != PromptCoverage.OWN_NAMED
    tracked = (
        prompt_coverage.tracked_brands(team_id, window, scope)
        if window is not None and filters_on_competitors
        else None
    )
    if coverage is not None and window is not None:
        prompts = prompts.filter(
            prompt_coverage.coverage_filter(team_id, window, scope=scope, tracked=tracked, coverage=coverage)
        )
    if brand and window is not None:
        prompts = prompts.filter(prompt_coverage.brand_filter(team_id, window, scope=scope, domain=brand))
    page = list(prompts.order_by("topic", "-rank", "created_at", "id")[offset : offset + limit])
    # Showing the brands needs the competitors only for rows on the page, so an empty page skips that read.
    if include_brand_coverage and tracked is None and window is not None and page:
        tracked = prompt_coverage.tracked_brands(team_id, window, scope)
    coverages = (
        prompt_coverage.brand_coverage(
            team_id,
            [row.id for row in page],
            window,
            scope=scope,
            tracked=tracked,
            exclude_own_brand=exclude_own_brand,
        )
        if include_brand_coverage and tracked is not None and window is not None
        else {}
    )
    return [
        dataclasses.replace(prompt, brand_coverage=coverages.get(row.id))
        for row, prompt in zip(page, _to_prompts(team_id, page), strict=True)
    ], prompts.count()


def _topic_label(field: str) -> Min:
    """Topics that differ only in letter case are one topic. It shows the spelling that sorts first by code point,
    so the label does not depend on the database collation."""
    return Min(Collate(field, "C"))


def list_prompt_topics(team_id: int) -> list[PromptTopic]:
    rows = (
        AEOPrompt.objects.for_team(team_id)
        .filter(archived_at__isnull=True)
        .values(topic_key=Lower("topic"))
        .annotate(prompts=Count("id"), label=_topic_label("topic"))
        .order_by("topic_key")
    )
    return [PromptTopic(topic=row["label"], prompts=row["prompts"]) for row in rows]


def rename_prompt_topic(team_id: int, topic: str, new_topic: str) -> PromptTopicChange:
    """Rename a topic on every prompt that has it, archived ones included, and on the checks that ran with it.
    Adds no prompt version. Raises PromptTopicNotFoundError, PromptTopicError and PromptTopicConflictError."""
    return topics.rename_topic(team_id, topic, new_topic)


def merge_prompt_topics(team_id: int, topic: str, into_topic: str) -> PromptTopicChange:
    """Move every prompt of `topic`, and the checks that ran with it, to `into_topic`. Adds no prompt version.
    Raises PromptTopicNotFoundError and PromptTopicError."""
    return topics.merge_topics(team_id, topic, into_topic)


def remove_prompt_topic(team_id: int, topic: str) -> PromptTopicChange:
    """Leave every prompt of `topic`, and the checks that ran with it, with no topic. Adds no prompt version.
    Raises PromptTopicNotFoundError and PromptTopicError."""
    return topics.remove_topic(team_id, topic)


def set_prompts_topic(team_id: int, prompt_ids: list[uuid.UUID], topic: str) -> PromptTopicChange:
    """Set one topic on the chosen prompts. Their past checks keep the topic they ran with, and no prompt version
    is added. Raises PromptNotFoundError and PromptUpdateError."""
    return topics.set_topic(team_id, prompt_ids, topic)


def get_prompt(team_id: int, prompt_id: str) -> Prompt:
    return _to_prompts(team_id, [_get_prompt_row(team_id, prompt_id)])[0]


def update_prompt(team_id: int, prompt_id: str, change: PromptUpdate, *, user_id: int | None) -> Prompt:
    """Apply a partial edit and return the prompt.

    The prompt keeps its id. A text change adds the next version and makes it current;
    `current_version` points back or forward at an existing one. Archived prompts accept
    only a restore.
    """
    text = _validated_text(change.prompt) if change.prompt is not None else None
    with transaction.atomic():
        limit = prompt_limit.lock(team_id) if change.active else None
        if change.topic is not None:
            # A topic change runs one at a time with the topic edits, which read topic names under this lock.
            prompt_limit.lock_project(team_id)
        # Locks the prompt row, so two concurrent text edits cannot take the same version number.
        prompt = _get_prompt_row(team_id, prompt_id, lock=True)
        _check_update_allowed(prompt, change)
        was_on = prompt.active and prompt.archived_at is None
        if change.archived:
            _archive(prompt)
        else:
            if prompt.archived_at is not None:
                prompt.archived_at = None
                # A restore leaves the prompt off unless the request turns it on, so it does not start spending.
                prompt.active = False
            if change.active is not None:
                prompt.active = change.active
            if change.topic is not None:
                prompt.topic = normalize_prompt(change.topic)[:PROMPT_TOPIC_MAX_LENGTH]
            if text is not None and prompt_hash(text) != prompt.prompt_hash:
                _add_version(prompt, text, description=change.version_description or "", user_id=user_id)
            elif change.current_version is not None and change.current_version != prompt.current_version:
                _switch_to_version(prompt, change.current_version)
            if limit is not None and prompt.active and not was_on:
                prompt_limit.check_room(limit, 1)
            _save_edit(prompt)
    return _to_prompts(team_id, [prompt])[0]


def archive_prompt(team_id: int, prompt_id: str) -> None:
    """Archive a prompt so it never runs again. Its versions and checks are kept. Archiving twice is a no-op."""
    with transaction.atomic():
        _archive(_get_prompt_row(team_id, prompt_id, lock=True))


def list_prompt_versions(team_id: int, prompt_id: str) -> list[PromptVersion]:
    """Every version of a prompt, newest first."""
    prompt = _get_prompt_row(team_id, prompt_id)
    rows = (
        AEOPromptVersion.objects.for_team(team_id)
        .filter(prompt_id=prompt.id)
        .select_related("created_by")
        .order_by("-version")
    )
    return [
        PromptVersion(
            version=row.version,
            text=row.text,
            version_description=row.version_description,
            created_by=PromptAuthor(email=row.created_by.email, name=row.created_by.first_name)
            if row.created_by
            else None,
            created_at=row.created_at,
            is_current=row.version == prompt.current_version,
        )
        for row in rows
    ]


def list_prompt_checks(
    team_id: int,
    prompt_id: str,
    *,
    limit: int,
    offset: int,
    engine: str | None = None,
    version: int | None = None,
    since: dt.datetime | None = None,
) -> tuple[list[PromptCheck], int]:
    """One page of a prompt's check history on every engine, newest first, and the total count. Each check
    carries the start of its answer in `answer_snippet`; `answer_text` is None, and `get_prompt_check` reads it."""
    prompt = _get_prompt_row(team_id, prompt_id)
    checks = AEOCitationCheck.objects.for_team(team_id).filter(prompt_id=prompt.id)
    if engine is not None:
        checks = checks.filter(engine=engine)
    if since is not None:
        checks = checks.filter(created_at__gte=since)
    if version is not None:
        # Checks recorded before versions existed carry no version and ran version 1.
        in_version = (
            Q(prompt_version=version) | Q(prompt_version__isnull=True) if version == 1 else Q(prompt_version=version)
        )
        checks = checks.filter(in_version)
    page = _with_answer_snippet(checks).order_by("-created_at", "-id").values(*_LIST_FIELDS)[offset : offset + limit]
    return [_to_prompt_check(row) for row in page], checks.count()


def get_prompt_check(team_id: int, prompt_id: str, check_id: str) -> PromptCheck:
    """One check of a prompt with its whole answer. Raises PromptCheckNotFoundError."""
    prompt = _get_prompt_row(team_id, prompt_id)
    checks = _with_answer_snippet(AEOCitationCheck.objects.for_team(team_id).filter(prompt_id=prompt.id))
    try:
        row = checks.values(*_LIST_FIELDS, "answer_text").get(id=check_id)
    except (AEOCitationCheck.DoesNotExist, ValueError, ValidationError) as error:
        raise PromptCheckNotFoundError(check_id) from error
    return _to_prompt_check(row)


# Hosts and searches live in JSON arrays, so these match one element; a value that is not a list matches nothing.
_CITES_DOMAIN_SQL = """EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(
        CASE WHEN jsonb_typeof("posthog_aeo_citation_check"."top_cited_domains") = 'array'
            THEN "posthog_aeo_citation_check"."top_cited_domains" ELSE '[]'::jsonb END
    ) AS host
    WHERE lower(host) = %s OR right(lower(host), %s) = %s
)"""
# Compares pages without their tracking parameters, the way the page reports group them, so a page opens
# the answers that cited any of its variants.
_CITES_PAGE_SQL = f"""EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(
        CASE WHEN jsonb_typeof("posthog_aeo_citation_check"."cited_urls") = 'array'
            THEN "posthog_aeo_citation_check"."cited_urls" ELSE '[]'::jsonb END
    ) AS cited_url(url)
    WHERE {page_url_sql("cited_url.url")} = %s
)"""
# Normalizes each search the same way as `_TOP_SEARCHES_SQL`, so a search from the overview finds its checks.
_RAN_SEARCH_SQL = """EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(
        CASE WHEN jsonb_typeof("posthog_aeo_citation_check"."search_queries") = 'array'
            THEN "posthog_aeo_citation_check"."search_queries" ELSE '[]'::jsonb END
    ) AS query
    WHERE lower(btrim(regexp_replace(query, '\\s+', ' ', 'g'))) = %s
)"""


def _normalize_search(query: str) -> str:
    return " ".join(query.split()).lower()


def list_prompt_set_citations(
    team_id: int,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int,
    offset: int,
    url: str | None = None,
    domain: str | None = None,
    search: str | None = None,
    engine: str | None = None,
    topic: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    brand_id: str | None = None,
) -> tuple[list[PromptCitation], int]:
    """One page, newest first, of the answered web-search checks from `date_from` to `date_to` that cited
    `url`, cited a host on `domain` or one of its subdomains, or ran `search`, and the total count. Exactly one
    of the three must be set. `brand_id` keeps only the answers that name or cite that catalog brand, as its brand
    detail counts them. Raises InvalidDateRangeError, and BrandNotFoundError for a brand of another team."""
    if sum(value is not None for value in (url, domain, search)) != 1:
        raise ValueError("Pass exactly one of url, domain or search.")
    window = _window(timezone_name, date_from, date_to)
    checks = AEOCitationCheck.objects.for_team(team_id).filter(
        scope_filter(CheckScope(segment=branded, engine=engine, topic=topic)),
        created_at__gte=window.start,
        created_at__lt=window.until,
        check_failed=False,
        mode=CheckMode.WEB_SEARCH,
    )
    if url is not None:
        checks = checks.filter(
            # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql -- constant SQL, the URL is a bound parameter
            RawSQL(_CITES_PAGE_SQL, [page_url(url)], output_field=BooleanField())
        )
    elif domain is not None:
        domain = domain.strip().lower()
        checks = checks.filter(
            # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql -- constant SQL, the domain is a bound parameter
            RawSQL(_CITES_DOMAIN_SQL, [domain, len(domain) + 1, f".{domain}"], output_field=BooleanField())
        )
    elif search is not None:
        checks = checks.filter(
            # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql -- constant SQL, the search is a bound parameter
            RawSQL(_RAN_SEARCH_SQL, [_normalize_search(search)], output_field=BooleanField())
        )
    if brand_id is not None:
        checks = checks.filter(brand_details.visible_filter(_get_brand_row(team_id, brand_id)))
    page = (
        _with_answer_snippet(checks)
        .annotate(
            # A failed check has no `names_brand`, which makes the filter NULL, so default it to not mentioned.
            mentioned=Coalesce(ExpressionWrapper(mention_filter(), output_field=BooleanField()), Value(False))
        )
        .order_by("-created_at", "-id")
        .values(*_LIST_FIELDS, "prompt_id", "prompt_text", "prompt_topic", "mentioned")[offset : offset + limit]
    )
    citations = [
        PromptCitation(
            **_check_values(row),
            prompt_id=str(row["prompt_id"]),
            prompt_text=row["prompt_text"],
            prompt_topic=row["prompt_topic"],
            mentioned=row["mentioned"],
        )
        for row in page
    ]
    return citations, checks.count()


def _window(
    timezone_name: str, date_from: str | None, date_to: str | None, *, default_date_from: str = DEFAULT_DATE_FROM
) -> CheckWindow:
    return resolve_window(
        date_from, date_to, timezone_name=timezone_name, now=timezone.now(), default_date_from=default_date_from
    )


def admit_coverage_read(team_id: int, user_id: int) -> contextlib.AbstractContextManager[None]:
    """Holds one prompt coverage read's place in the reader's and the project's limits while the block runs.
    Raises CoverageReadRefused when the read can't start."""
    return coverage_budget.admit_coverage_read(team_id, user_id)


def validate_date_range(timezone_name: str, date_from: str | None, date_to: str | None) -> None:
    """Raises InvalidDateRangeError for a range the reads would refuse, so a caller can reject it before spending
    a request budget on it."""
    _window(timezone_name, date_from, date_to)


MAX_OVERVIEW_DOMAINS = 20
MAX_OVERVIEW_SEARCHES = 20
MAX_SEARCH_PROMPTS = 5


def _check_counts(*, prompts: bool = False) -> dict[str, Aggregate]:
    """Aggregates for a set of checks, with the distinct prompts behind them when `prompts` is set.
    `mentioned` and `prompts_cited` filter on the `cited` column, and an annotation named `cited`
    would shadow that column for every later annotation in the same call, so they must come first."""
    counts: dict[str, Aggregate] = {
        "checks": Count("id"),
        "mentioned": Count("id", filter=Q(check_failed=False) & mention_filter()),
    }
    if prompts:
        counts["prompts_cited"] = Count("prompt_id", distinct=True, filter=Q(cited=True))
    counts["cited"] = Count("id", filter=Q(cited=True))
    counts["failed"] = Count("id", filter=Q(check_failed=True))
    # The position is null unless the answer cited the brand, so the mean covers cited answers only.
    counts["avg_position"] = Avg("target_best_position")
    if prompts:
        counts["prompts"] = Count("prompt_id", distinct=True)
    return counts


def _daily_engine_counts(checks: QuerySet[AEOCitationCheck], tz: ZoneInfo) -> tuple[PromptDailyEngineStats, ...]:
    return tuple(
        PromptDailyEngineStats(
            date=row["date"],
            engine=row["engine"],
            checks=row["checks"],
            cited=row["cited"],
            mentioned=row["mentioned"],
            failed=row["failed"],
            avg_position=row["avg_position"],
        )
        for row in checks.annotate(date=TruncDate("created_at", tzinfo=tz))
        .values("date", "engine")
        # Spelled out rather than `**_check_counts(...)` so the row keys stay typed. `mentioned` filters on the
        # `cited` column, so it has to come before the annotation named `cited`.
        .annotate(
            checks=Count("id"),
            mentioned=Count("id", filter=Q(check_failed=False) & mention_filter()),
            cited=Count("id", filter=Q(cited=True)),
            failed=Count("id", filter=Q(check_failed=True)),
            avg_position=Avg("target_best_position"),
        )
        .order_by("date", "engine")
    )


def get_prompt_stats(team_id: int, prompt_id: str, *, timezone_name: str, days: int) -> PromptStats:
    """Totals per engine over the prompt's whole history, plus per-day counts, engine consensus on
    the cited domains, brand sentiment and the words of the web searches over the last `days` days
    in the team's timezone."""
    prompt = _get_prompt_row(team_id, prompt_id)
    target_domains = catalog.own_domains(team_id)
    # Every engine gets its own row, the no-search ones included. Only the parts read from citations and
    # searches below use web-search answers alone.
    checks = AEOCitationCheck.objects.for_team(team_id).filter(prompt_id=prompt.id)
    engines = tuple(
        PromptEngineStats(
            engine=row["engine"],
            checks=row["checks"],
            cited=row["cited"],
            mentioned=row["mentioned"],
            failed=row["failed"],
            avg_position=row["avg_position"],
            first_checked_at=row["first_checked_at"],
            last_checked_at=row["last_checked_at"],
        )
        for row in checks.values("engine")
        # `mentioned` filters on the `cited` column, and an annotation named `cited` would shadow that
        # column for every later annotation in the same call, so it must come first.
        .annotate(
            checks=Count("id"),
            mentioned=Count("id", filter=Q(check_failed=False) & mention_filter()),
            cited=Count("id", filter=Q(cited=True)),
            failed=Count("id", filter=Q(check_failed=True)),
            avg_position=Avg("target_best_position"),
            first_checked_at=Min("created_at"),
            last_checked_at=Max("created_at"),
        )
        .order_by("engine")
    )

    tz = ZoneInfo(timezone_name)
    daily_to = timezone.now().astimezone(tz).date()
    daily_from = daily_to - dt.timedelta(days=days - 1)
    window_start = dt.datetime.combine(daily_from, dt.time.min, tzinfo=tz)
    in_window = checks.filter(created_at__gte=window_start)
    daily = _daily_engine_counts(in_window, tz)
    answered = in_window.filter(check_failed=False)
    sentiment = tuple(
        PromptEngineSentiment(
            engine=row["engine"],
            positive=row["positive"],
            neutral=row["neutral"],
            negative=row["negative"],
            unscored=row["unscored"],
        )
        for row in answered.values("engine")
        .annotate(
            positive=Count("id", filter=Q(brand_sentiment="positive")),
            neutral=Count("id", filter=Q(brand_sentiment="neutral")),
            negative=Count("id", filter=Q(brand_sentiment="negative")),
            unscored=Count("id", filter=Q(brand_sentiment__isnull=True) & mention_filter()),
        )
        .order_by("engine")
    )
    report = _PromptWindowReport.from_checks(answered.filter(mode=CheckMode.WEB_SEARCH))

    return PromptStats(
        total_checks=sum(engine.checks for engine in engines),
        brand_names=brand_names(target_domains),
        engines=engines,
        daily_from=daily_from,
        daily_to=daily_to,
        daily=daily,
        consensus=report.consensus(),
        sentiment=sentiment,
        top_words=report.top_words(),
    )


_SET_COUNT_KEYS = ("checks", "failed", "cited", "mentioned", "prompts", "prompts_cited", "avg_position")


def _set_counts(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in _SET_COUNT_KEYS}


_TOP_DOMAINS_SQL = f"""
    SELECT citation.host, count(DISTINCT citation.citation_check_id) AS checks_citing
    FROM posthog_aeo_check_citation AS citation
    JOIN posthog_aeo_citation_check AS check_row ON check_row.id = citation.citation_check_id
    WHERE citation.team_id = %s AND citation.created_at >= %s AND citation.created_at < %s
        AND citation.host <> ''
        AND check_row.team_id = %s AND check_row.created_at >= %s AND check_row.created_at < %s
        AND check_row.check_failed = false AND check_row.mode = 'web_search' AND {SCOPE_SQL}
    GROUP BY citation.host
    ORDER BY checks_citing DESC, citation.host
    LIMIT %s
"""


def _top_domains(
    team_id: int, *, window: CheckWindow, answers: int, target_domains: list[str], scope: CheckScope
) -> tuple[PromptSetDomain, ...]:
    """Domains ranked by how many answered checks in the window cited them, counted in Postgres from
    each check's distinct hosts. `answers` is the number of answered checks the shares are over."""
    if answers == 0:
        return ()
    # The ORM reads above map a child environment to its parent; raw SQL has to do the same.
    team_id = resolve_effective_team_id(team_id)
    with connection.cursor() as cursor:
        cursor.execute(
            _TOP_DOMAINS_SQL,
            [
                team_id,
                window.start,
                window.until,
                team_id,
                window.start,
                window.until,
                *scope_sql_params(scope),
                MAX_OVERVIEW_DOMAINS,
            ],
        )
        rows = cursor.fetchall()
    return tuple(
        PromptSetDomain(
            domain=domain,
            answers=count,
            share_of_answers=count / answers,
            is_target=is_target_host(domain, target_domains),
        )
        for domain, count in rows
    )


# One statement, so the window is read once: `searches` has one row per answered check and distinct
# search it ran, lowercased with whitespace collapsed; `ranked` keeps the top searches and `top_prompts`
# the prompts that ran each of them most. Postgres materializes `searches` because both read it.
_TOP_SEARCHES_SQL = f"""
    WITH searches AS MATERIALIZED (
        SELECT check_row.id, check_row.prompt_id, check_row.engine, check_row.cited, search.query
        FROM posthog_aeo_check_search AS search
        JOIN posthog_aeo_citation_check AS check_row ON check_row.id = search.citation_check_id
        WHERE search.team_id = %s AND search.created_at >= %s AND search.created_at < %s
            AND check_row.team_id = %s AND check_row.created_at >= %s AND check_row.created_at < %s
            AND check_row.check_failed = false AND check_row.mode = 'web_search'
            AND {SCOPE_SQL}
    ),
    ranked AS (
        SELECT query, count(DISTINCT prompt_id) AS prompts, count(*) AS answers,
            count(*) FILTER (WHERE cited) AS cited, array_agg(DISTINCT engine ORDER BY engine) AS engines
        FROM searches
        GROUP BY query
        ORDER BY prompts DESC, answers DESC, query
        LIMIT %s
    ),
    top_prompts AS (
        SELECT query, prompt_id,
            row_number() OVER (PARTITION BY query ORDER BY count(*) DESC, prompt_id) AS prompt_rank
        FROM searches
        WHERE query IN (SELECT query FROM ranked)
        GROUP BY query, prompt_id
    )
    SELECT ranked.query, ranked.prompts, ranked.answers, ranked.cited, ranked.engines,
        array_remove(array_agg(top_prompts.prompt_id ORDER BY top_prompts.prompt_rank), NULL)
    FROM ranked
    LEFT JOIN top_prompts ON top_prompts.query = ranked.query AND top_prompts.prompt_rank <= %s
    GROUP BY ranked.query, ranked.prompts, ranked.answers, ranked.cited, ranked.engines
    ORDER BY ranked.prompts DESC, ranked.answers DESC, ranked.query
"""


def _top_searches(
    team_id: int, *, window: CheckWindow, target_domains: list[str], scope: CheckScope
) -> tuple[PromptSetSearch, ...]:
    """The searches the engines ran while answering, ranked by how many prompts triggered them,
    each with the prompts that ran it most."""
    team_id = resolve_effective_team_id(team_id)
    with connection.cursor() as cursor:
        cursor.execute(
            _TOP_SEARCHES_SQL,
            [
                team_id,
                window.start,
                window.until,
                team_id,
                window.start,
                window.until,
                *scope_sql_params(scope),
                MAX_OVERVIEW_SEARCHES,
                MAX_SEARCH_PROMPTS,
            ],
        )
        rows = cursor.fetchall()
    texts = {
        row["id"]: row["prompt"]
        for row in AEOPrompt.objects.for_team(team_id)
        .filter(id__in={prompt_id for *_, prompt_ids in rows for prompt_id in prompt_ids})
        .values("id", "prompt")
    }
    return tuple(
        PromptSetSearch(
            query=query,
            prompts=prompts,
            answers=answers,
            cited=cited,
            engines=tuple(engines),
            top_prompts=tuple(
                PromptSetSearchPrompt(id=str(prompt_id), text=texts[prompt_id])
                for prompt_id in prompt_ids
                if prompt_id in texts
            ),
        )
        for query, prompts, answers, cited, engines, prompt_ids in rows
    )


def get_prompt_set_overview(
    team_id: int,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
    current_prompts: bool = False,
    refresh: bool = False,
) -> PromptSetOverview:
    """Web-search checks across the whole prompt set from `date_from` to `date_to` in the team's timezone, the
    same counts for the window of the same length before, the current window split per engine and per topic, and
    how often each engine names the brand without search against with it. Raises InvalidDateRangeError.
    `branded` keeps the checks, and the active prompts, on one side of the branded split. `engine` and `topic`
    keep the checks of one engine or one topic, and `topic` also keeps the active prompts that have it now.
    `current_prompts` leaves out the checks of archived prompts."""
    window = _window(timezone_name, date_from, date_to)
    return stored_result(
        team_id,
        # The name changes with the fields of `PromptSetOverview`, because a result stored by a release with
        # other fields loads without the new ones.
        "overview_v3",
        _window_key(timezone_name, window, branded, engine, topic, current_prompts),
        lambda: _compute_prompt_set_overview(
            team_id,
            timezone_name=timezone_name,
            window=window,
            branded=branded,
            engine=engine,
            topic=topic,
            current_prompts=current_prompts,
        ),
        refresh=refresh,
    )


def _window_key(
    timezone_name: str,
    window: CheckWindow,
    branded: BrandedSegment,
    engine: str | None,
    topic: str | None,
    current_prompts: bool = False,
) -> tuple[Any, ...]:
    """The `stored_result` parameters of a read over `window`. A relative range resolves to its days
    first, so a new day is a new result, and a default request and one that spells the same days out
    share one."""
    key = (timezone_name, window.window_from, window.window_to, branded.value, engine, topic)
    # Appended only when set, so the results stored before the option existed keep their keys.
    return (*key, "current_prompts") if current_prompts else key


def _compute_prompt_set_overview(
    team_id: int,
    *,
    timezone_name: str,
    window: CheckWindow,
    branded: BrandedSegment,
    engine: str | None,
    topic: str | None,
    current_prompts: bool = False,
) -> PromptSetOverview:
    scope = CheckScope(segment=branded, engine=engine, topic=topic, current_prompts=current_prompts)
    target_domains = catalog.own_domains(team_id)
    # The run stats have no prompt, so a read of the current prompts only counts the checks.
    use_stats = not current_prompts and run_stats.ready(team_id, timezone_name=timezone_name)
    counts = (
        _overview_counts_from_run_stats(team_id, window=window, scope=scope)
        if use_stats
        else _overview_counts_from_checks(team_id, window=window, scope=scope, tz=ZoneInfo(timezone_name))
    )

    # Checks carry the topic they ran with, and prompts carry their topic now, so a topic with no
    # check in the window still gets a row, with its prompt count and no rate.
    prompts = AEOPrompt.objects.for_team(team_id).filter(
        segment_filter(branded, target_domains, field="prompt"), archived_at__isnull=True, active=True
    )
    if topic is not None:
        prompts = prompts.filter(topic__iexact=topic)
    active_prompts = {
        row["topic_key"]: row
        for row in prompts.values(topic_key=Lower("topic"))
        .annotate(prompts=Count("id"), label=_topic_label("topic"))
        .order_by("topic_key")
    }
    topic_checks = counts.topics
    no_checks: dict[str, Any] = {**dict.fromkeys(_SET_COUNT_KEYS, 0), "avg_position": None}
    topics = tuple(
        PromptSetTopicCounts(
            # The prompts carry the topic as it is spelled now, so their label wins over older checks.
            topic=(active_prompts.get(key) or topic_checks[key])["label"],
            active_prompts=active_prompts[key]["prompts"] if key in active_prompts else 0,
            **_set_counts(topic_checks.get(key, no_checks)),
        )
        for key in sorted(active_prompts.keys() | topic_checks.keys())
    )
    # Each engine row takes the label its topic shows in `topics`, so the two lists name a topic the same way.
    topic_labels = {key: (active_prompts.get(key) or topic_checks[key])["label"] for key in topic_checks}
    engine_topics = tuple(
        PromptSetEngineTopicCounts(
            engine=row["engine"],
            # The topics and these rows are separate reads, so a rename between them leaves a key only these rows have.
            topic=topic_labels.get(row["topic_key"], row["label"]),
            answers=row["answers"],
            mentioned=row["mentioned"],
        )
        for row in counts.engine_topics
    )

    current_counts = PromptSetCounts(**_set_counts(counts.current))
    return PromptSetOverview(
        daily=counts.daily,
        days=window.days,
        window_from=window.window_from,
        window_to=window.window_to,
        prompts_tracked=sum(row["prompts"] for row in active_prompts.values()),
        target_domains=tuple(target_domains),
        brand_names=brand_names(target_domains),
        branded=branded,
        engine=engine,
        topic=topic,
        current=current_counts,
        previous=PromptSetCounts(**_set_counts(counts.previous)),
        branded_answers=counts.branded_answers,
        non_branded_answers=counts.answers - counts.branded_answers,
        engines=tuple(PromptSetEngineCounts(engine=row["engine"], **_set_counts(row)) for row in counts.engines),
        topics=topics,
        engine_topics=engine_topics,
        top_domains=_top_domains(
            team_id,
            window=window,
            answers=current_counts.checks - current_counts.failed,
            target_domains=target_domains,
            scope=scope,
        ),
        top_searches=_top_searches(team_id, window=window, target_domains=target_domains, scope=scope),
        avg_mention_place=_avg_mention_place(team_id, window=window, scope=scope),
        tracked_competitors=AEOBrand.objects.for_team(team_id)
        .filter(kind=BrandKind.COMPETITOR)
        .exclude(status=BrandStatus.IGNORED)
        .count(),
    )


def _avg_mention_place(team_id: int, *, window: CheckWindow, scope: CheckScope) -> float | None:
    # The run stats hold no mention place, so both overview paths read it from the checks in the window.
    return (
        AEOCitationCheck.objects.for_team(team_id)
        .filter(
            scope_filter(scope),
            mode=CheckMode.WEB_SEARCH,
            created_at__gte=window.start,
            created_at__lt=window.until,
            check_failed=False,
        )
        .aggregate(place=Avg("mention_place"))["place"]
    )


@frozen
class _OverviewCounts:
    """The overview's counts of the checks in a window, before they are joined to the prompts. Each counts
    row holds `_SET_COUNT_KEYS`; `topics` is keyed by the lowercased topic and adds its `label`."""

    current: Mapping[str, Any]
    previous: Mapping[str, Any]
    engines: tuple[Mapping[str, Any], ...]
    topics: dict[str, Mapping[str, Any]]
    # The engine and topic pairs with an answer, as engine, topic_key, answers and mentioned.
    engine_topics: tuple[Mapping[str, Any], ...]
    daily: tuple[PromptDailyEngineStats, ...]
    # Answered checks on both sides of the branded split, and on the branded side.
    answers: int
    branded_answers: int


def _overview_counts_from_checks(
    team_id: int, *, window: CheckWindow, scope: CheckScope, tz: ZoneInfo
) -> _OverviewCounts:
    counts = _check_counts(prompts=True)
    # The branded split counts both sides, so it narrows by engine and topic only.
    all_checks = AEOCitationCheck.objects.for_team(team_id).filter(
        scope_filter(scope_without_segment(scope)), mode=CheckMode.WEB_SEARCH
    )
    split = all_checks.filter(created_at__gte=window.start, created_at__lt=window.until, check_failed=False).aggregate(
        branded=Count("id", filter=check_segment_filter(BrandedSegment.BRANDED)),
        answers=Count("id"),
    )
    checks = all_checks.filter(check_segment_filter(scope.segment))
    current = checks.filter(created_at__gte=window.start, created_at__lt=window.until)
    previous = checks.filter(created_at__gte=window.previous_start, created_at__lt=window.start)
    return _OverviewCounts(
        current=current.aggregate(**counts),
        previous=previous.aggregate(**counts),
        engines=tuple(current.values("engine").annotate(**counts).order_by("engine")),
        topics={
            row["topic_key"]: row
            for row in current.values(topic_key=Lower("prompt_topic"))
            .annotate(**counts, label=_topic_label("prompt_topic"))
            .order_by("topic_key")
        },
        engine_topics=tuple(
            current.filter(check_failed=False)
            .values("engine", topic_key=Lower("prompt_topic"))
            .annotate(
                answers=Count("id"), mentioned=Count("id", filter=mention_filter()), label=_topic_label("prompt_topic")
            )
            .order_by("engine", "topic_key")
        ),
        daily=_daily_engine_counts(current, tz),
        answers=split["answers"],
        branded_answers=split["branded"],
    )


# Distinct prompts do not add up across runs, so they are counted from the checks, in one read of the
# window index: per window, and per engine and per topic in the current window.
_DISTINCT_PROMPTS_SQL = f"""
    SELECT check_row.created_at >= %(window_start)s, check_row.engine, lower(check_row.prompt_topic),
        grouping(check_row.engine), grouping(lower(check_row.prompt_topic)),
        count(DISTINCT check_row.prompt_id), count(DISTINCT check_row.prompt_id) FILTER (WHERE check_row.cited)
    FROM posthog_aeo_citation_check AS check_row
    WHERE check_row.team_id = %(team_id)s AND check_row.created_at >= %(previous_start)s
        AND check_row.created_at < %(until)s AND check_row.mode = 'web_search' AND {NAMED_SCOPE_SQL}
    GROUP BY GROUPING SETS ((1), (1, check_row.engine), (1, lower(check_row.prompt_topic)))
"""


def _overview_counts_from_run_stats(team_id: int, *, window: CheckWindow, scope: CheckScope) -> _OverviewCounts:
    previous_from = window.window_from - dt.timedelta(days=window.days)
    slices = run_stats.check_slices(
        team_id, scope=scope_without_segment(scope), since=previous_from, until=window.window_to
    )
    current, previous = _Tally(), _Tally()
    engines: defaultdict[str, _Tally] = defaultdict(_Tally)
    topics: defaultdict[str, _Tally] = defaultdict(_Tally)
    labels: dict[str, str] = {}
    engine_topics: defaultdict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    daily: defaultdict[tuple[dt.date, str], _Tally] = defaultdict(_Tally)
    answers = branded_answers = 0
    for row in slices:
        in_window = row["day"] >= window.window_from
        answered = row["checks"] - row["failed"]
        if in_window:
            answers += answered
            branded_answers += answered if row["branded"] is True else 0
        if scope.segment != BrandedSegment.ALL and row["branded"] is not (scope.segment == BrandedSegment.BRANDED):
            continue
        if not in_window:
            previous.add(row)
            continue
        topic_key = row["topic_key"]
        # The spelling that sorts first by code point, as `_topic_label` picks it from the checks.
        labels[topic_key] = min(labels.get(topic_key, row["topic"]), row["topic"])
        for tally in (current, engines[row["engine"]], topics[topic_key], daily[(row["day"], row["engine"])]):
            tally.add(row)
        engine_topics[(row["engine"], topic_key)][0] += answered
        engine_topics[(row["engine"], topic_key)][1] += row["mentioned"]
    prompts = _distinct_prompts(team_id, window=window, scope=scope)
    return _OverviewCounts(
        current=current.counts(prompts.get(_PromptGroup(current=True))),
        previous=previous.counts(prompts.get(_PromptGroup(current=False))),
        engines=tuple(
            {"engine": engine, **tally.counts(prompts.get(_PromptGroup(current=True, engine=engine)))}
            for engine, tally in sorted(engines.items())
        ),
        topics={
            key: {**tally.counts(prompts.get(_PromptGroup(current=True, topic_key=key))), "label": labels[key]}
            for key, tally in sorted(topics.items())
        },
        engine_topics=tuple(
            {"engine": engine, "topic_key": key, "label": labels[key], "answers": answered, "mentioned": mentioned}
            for (engine, key), (answered, mentioned) in sorted(engine_topics.items())
            if answered
        ),
        daily=tuple(
            PromptDailyEngineStats(date=day, engine=engine, **tally.daily_counts())
            for (day, engine), tally in sorted(daily.items())
        ),
        answers=answers,
        branded_answers=branded_answers,
    )


@frozen
class _PromptGroup:
    """The checks of one window, of one engine in it or of one topic in it."""

    current: bool
    engine: str | None = None
    topic_key: str | None = None


@frozen
class _DistinctPrompts:
    prompts: int
    cited: int


def _distinct_prompts(team_id: int, *, window: CheckWindow, scope: CheckScope) -> dict[_PromptGroup, _DistinctPrompts]:
    with connection.cursor() as cursor:
        cursor.execute(
            _DISTINCT_PROMPTS_SQL,
            {
                # The ORM reads map a child environment to its parent; raw SQL has to do the same.
                "team_id": resolve_effective_team_id(team_id),
                "window_start": window.start,
                "previous_start": window.previous_start,
                "until": window.until,
                **named_scope_sql_params(scope),
            },
        )
        rows = cursor.fetchall()
    return {
        _PromptGroup(
            current=current, engine=None if no_engine else engine, topic_key=None if no_topic else topic_key
        ): _DistinctPrompts(prompts=prompts, cited=prompts_cited)
        for current, engine, topic_key, no_engine, no_topic, prompts, prompts_cited in rows
    }


class _Tally:
    """Sums of run stat rows, and the averages the overview shows from them."""

    def __init__(self) -> None:
        self.checks = self.failed = self.cited = self.mentioned = self.position_sum = self.position_count = 0

    def add(self, row: Mapping[str, Any]) -> None:
        self.checks += row["checks"]
        self.failed += row["failed"]
        self.cited += row["cited"]
        self.mentioned += row["mentioned"]
        self.position_sum += row["position_sum"]
        self.position_count += row["position_count"]

    def daily_counts(self) -> dict[str, Any]:
        avg = self.position_sum / self.position_count if self.position_count else None
        return {
            "checks": self.checks,
            "failed": self.failed,
            "cited": self.cited,
            "mentioned": self.mentioned,
            "avg_position": avg,
        }

    def counts(self, prompts: _DistinctPrompts | None) -> dict[str, Any]:
        prompts = prompts or _DistinctPrompts(prompts=0, cited=0)
        return {**self.daily_counts(), "prompts": prompts.prompts, "prompts_cited": prompts.cited}


def get_prompt_set_rankings(
    team_id: int,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
    current_prompts: bool = False,
    refresh: bool = False,
) -> PromptSetRankings:
    """How often answers named the project against the brands behind the domains the engines cite
    most, from `date_from` to `date_to` in the team's timezone, with the domains and pages cited most.
    `branded`, `engine` and `topic` keep the checks on one side of the branded split, of one engine, or of
    one topic, and `current_prompts` leaves out the checks of archived prompts. Raises InvalidDateRangeError."""
    window = _window(timezone_name, date_from, date_to)
    return stored_result(
        team_id,
        # The name changes with the fields of `PromptSetRankings`, because its rows load their fields by position, so a
        # result stored by a release with other fields would load shifted ones.
        "rankings_v5",
        _window_key(timezone_name, window, branded, engine, topic, current_prompts),
        lambda: rankings.get_rankings(
            team_id,
            target_domains=catalog.own_domains(team_id),
            timezone_name=timezone_name,
            window=window,
            scope=CheckScope(segment=branded, engine=engine, topic=topic, current_prompts=current_prompts),
        ),
        refresh=refresh,
    )


def get_prompt_set_topic_brand_prompts(
    team_id: int,
    *,
    topic: str,
    domain: str,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    rankings_topic: str | None = None,
    current_prompts: bool = False,
    refresh: bool = False,
) -> PromptSetTopicBrandPrompts:
    """The prompts behind one cell of the rankings' topic matrix: `topic`'s prompts with the project's visibility
    and mention order next to the ranked brand on `domain`. `rankings_topic` and `current_prompts` are the filters of
    the rankings the matrix came from, so the same checks count and the same brands count ahead. Raises
    InvalidDateRangeError, and BrandNotFoundError when `domain` is not ranked."""
    window = _window(timezone_name, date_from, date_to)

    def compute() -> PromptSetTopicBrandPrompts:
        # Read inside the compute, so a brand edit that bumps the version mid-read leaves this result under the
        # old version instead of storing the old brands under the new one.
        ranked = get_prompt_set_rankings(
            team_id,
            timezone_name=timezone_name,
            date_from=date_from,
            date_to=date_to,
            branded=branded,
            engine=engine,
            topic=rankings_topic,
            current_prompts=current_prompts,
        )
        return rankings.get_topic_brand_prompts(
            team_id,
            rankings=ranked,
            target_domains=catalog.own_domains(team_id),
            domain=domain,
            window=window,
            scope=CheckScope(segment=branded, engine=engine, topic=topic, current_prompts=current_prompts),
        )

    return stored_result(
        team_id,
        "topic_brand_prompts",
        (*_window_key(timezone_name, window, branded, engine, rankings_topic, current_prompts), topic, domain),
        compute,
        refresh=refresh,
    )


def get_prompt_set_head_to_head_prompts(
    team_id: int,
    *,
    domain: str,
    topic: str,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    current_prompts: bool = False,
    refresh: bool = False,
) -> PromptSetHeadToHeadPrompts:
    """The prompts behind one topic of a competitor's head-to-head in the rankings: per prompt, the answers
    whose text names both the project and the brand on `domain`, and how many name the project first.
    `current_prompts` is the filter of the rankings the head-to-head came from, so the same checks count.
    Raises InvalidDateRangeError, and BrandNotFoundError when `domain` is not a competitor in the catalog."""
    window = _window(timezone_name, date_from, date_to)
    return stored_result(
        team_id,
        "head_to_head_prompts",
        (*_window_key(timezone_name, window, branded, engine, topic, current_prompts), domain.lower()),
        lambda: head_to_head.get_head_to_head_prompts(
            team_id,
            domain=domain,
            window=window,
            scope=CheckScope(segment=branded, engine=engine, topic=topic, current_prompts=current_prompts),
        ),
        refresh=refresh,
    )


def get_prompt_set_search_detail(
    team_id: int,
    query: str,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
    refresh: bool = False,
) -> PromptSetSearchDetail:
    """The sites cited by the answers that ran one web search from `date_from` to `date_to` in the team's
    timezone, the searches they ran next to it, the tracked keywords it contains and its prompts. `query` is
    normalized the way the overview's searches are. Raises InvalidDateRangeError."""
    window = _window(timezone_name, date_from, date_to)
    query = _normalize_search(query)
    detail = stored_result(
        team_id,
        "search_detail",
        (*_window_key(timezone_name, window, branded, engine, topic), query),
        lambda: search_details.get_search_detail(
            team_id, query, window=window, scope=CheckScope(segment=branded, engine=engine, topic=topic)
        ),
        refresh=refresh,
    )
    return dataclasses.replace(detail, keywords=search_details.matching_keywords(team_id, query))


def get_brand_detail(
    team_id: int,
    brand_id: str,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
    refresh: bool = False,
) -> BrandDetail:
    """What the answers from `date_from` to `date_to` in the team's timezone say about one brand of the team's
    catalog, against the window of the same length before. An own brand counts with every own brand, as on the
    rankings. Raises BrandNotFoundError for a brand of another team, and InvalidDateRangeError."""
    window = _window(timezone_name, date_from, date_to)
    row = _get_brand_row(team_id, brand_id)
    brand = _to_brand(row)
    return stored_result(
        team_id,
        "brand_detail",
        (*_window_key(timezone_name, window, branded, engine, topic), brand.id),
        lambda: brand_details.get_brand_detail(
            team_id,
            row,
            brand=brand,
            timezone_name=timezone_name,
            window=window,
            scope=CheckScope(segment=branded, engine=engine, topic=topic),
        ),
        refresh=refresh,
    )


def get_prompt_set_movers(
    team_id: int,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
    refresh: bool = False,
) -> PromptSetMovers:
    """The prompts whose mention rate, and the own pages whose citation rate, gained and lost the most
    between `date_from` to `date_to` in the team's timezone and the range of the same length before it.
    `branded`, `engine` and `topic` keep the checks on one side of the branded split, of one engine, or of
    one topic. Raises InvalidDateRangeError."""
    window = _window(timezone_name, date_from, date_to)
    return stored_result(
        team_id,
        "movers",
        _window_key(timezone_name, window, branded, engine, topic),
        lambda: movers.get_movers(
            team_id,
            target_domains=catalog.own_domains(team_id),
            timezone_name=timezone_name,
            window=window,
            scope=CheckScope(segment=branded, engine=engine, topic=topic),
        ),
        refresh=refresh,
    )


def refresh_stored_results(team_id: int, *, timezone_name: str) -> None:
    """Compute the views the page opens on and store them, so a person who opens it soon after a change
    does not wait for the queries. Run it after every write that changes them."""
    # No date range: a request without one resolves to the same default window, so it reads these results.
    get_prompt_set_overview(team_id, timezone_name=timezone_name, refresh=True)
    get_prompt_set_rankings(team_id, timezone_name=timezone_name, refresh=True)
    get_prompt_set_movers(team_id, timezone_name=timezone_name, refresh=True)


def create_visibility_dashboard(team: Team, user: User) -> VisibilityDashboard:
    """Create the "AI visibility weekly" dashboard. Each call creates a new one, so a person who deleted or
    edited theirs can start over."""
    created = dashboard.create_visibility_dashboard(team, user)
    return VisibilityDashboard(id=created.id, name=created.name or dashboard.DASHBOARD_NAME)


MAX_CONSENSUS_DOMAINS = 10
MAX_STATS_WORDS = 20
MIN_SEARCH_WORD_LENGTH = 3
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
SEARCH_STOP_WORDS = frozenset(
    """a an and are as at be best by can do does for from how i in is it its my of on or that the this to top vs
    what which who with without your you""".split()
)


class _PromptWindowReport:
    """Cited domains and web searches across one prompt's answered checks in the window.

    Counts are per check: a domain cited twice in one answer counts once, so every number reads as
    "how many answers", the same unit as the citation rate."""

    def __init__(self) -> None:
        self._domain_checks: Counter[str] = Counter()
        self._engine_checks: Counter[str] = Counter()
        self._engine_domain_checks: Counter[tuple[str, str]] = Counter()
        self._queries: Counter[str] = Counter()

    @classmethod
    def from_checks(cls, answered: QuerySet[AEOCitationCheck]) -> _PromptWindowReport:
        report = cls()
        for row in answered.values("engine", "cited_urls", "search_queries"):
            report.add(row["engine"], _strings(row["cited_urls"]), _strings(row["search_queries"]))
        return report

    def add(self, engine: str, cited_urls: tuple[str, ...], search_queries: tuple[str, ...]) -> None:
        self._engine_checks[engine] += 1
        domains = top_domains(list(cited_urls))
        self._domain_checks.update(domains)
        self._engine_domain_checks.update((engine, domain) for domain in domains)
        self._queries.update(key for key in (" ".join(query.casefold().split()) for query in search_queries) if key)

    def consensus(self) -> tuple[PromptEngineDomainShare, ...]:
        domains = [domain for domain, _ in self._ranked(self._domain_checks, MAX_CONSENSUS_DOMAINS)]
        return tuple(
            PromptEngineDomainShare(
                engine=engine,
                domain=domain,
                checks_citing=self._engine_domain_checks[(engine, domain)],
                checks=checks,
            )
            for engine, checks in sorted(self._engine_checks.items())
            for domain in domains
        )

    def top_words(self) -> tuple[PromptSearchWord, ...]:
        words: Counter[str] = Counter()
        for key, count in self._queries.items():
            for word in set(_WORD.findall(key)):
                if len(word) >= MIN_SEARCH_WORD_LENGTH and word not in SEARCH_STOP_WORDS:
                    words[word] += count
        return tuple(PromptSearchWord(word=word, count=count) for word, count in self._ranked(words, MAX_STATS_WORDS))

    @staticmethod
    def _ranked(counter: Counter[str], limit: int) -> list[tuple[str, int]]:
        # Ties break on the value, so the order is stable between two requests.
        return sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:limit]


def import_prompts(team_id: int, prompts: list[PromptImport]) -> PromptImportResult:
    """Add prompts to the team's set, or update the topic and evidence of
    prompts that already exist. Existing prompts keep their active state."""
    team = Team.objects.get(id=team_id)
    candidates = [
        PromptCandidate(
            text=item.prompt,
            source=AEOPrompt.Source.IMPORTED,
            topic=item.topic,
            evidence={"via": item.origin.value}
            | ({"external_visibility": item.external_visibility} if item.external_visibility is not None else {}),
        )
        for item in prompts
    ]
    result = upsert_prompts(team, candidates)
    return PromptImportResult(created=result["created"], updated=result["updated"], skipped=result["skipped"])


def sync_brands_from_run(team_id: int, run_id: str) -> BrandSyncResult:
    return catalog.sync_brands_from_run(team_id, run_id)


def list_engine_settings(team_id: int) -> list[EngineSetting]:
    """Every engine the product knows, in display order, with whether and how often the project runs it."""
    return engine_settings.list_engine_settings(team_id)


def get_last_run(team_id: int) -> LastRun:
    """When the project's latest finished run ended, so a page can say how fresh its data is."""
    return LastRun(ended_at=run_stats.latest_run_ended_at(team_id))


def update_engine_setting(team_id: int, engine: str, change: EngineSettingUpdate) -> EngineSetting:
    """Raises EngineNotFoundError for an unknown engine id."""
    return engine_settings.update_engine_setting(team_id, engine, change)


def list_own_domains(team_id: int) -> list[str]:
    """The registrable domains that count as the team itself in citations, from its own brands."""
    return catalog.own_domains(team_id)


def list_brands(
    team_id: int,
    *,
    limit: int,
    offset: int,
    kind: BrandKind | None = None,
    status: BrandStatus | None = None,
    search: str | None = None,
) -> tuple[list[Brand], int]:
    """One page of the team's brand catalog, by domain, and the total count."""
    rows = AEOBrand.objects.for_team(team_id)
    if search:
        rows = rows.filter(Q(domain__icontains=search) | Q(name__icontains=search))
    if kind is not None:
        rows = rows.filter(kind=kind)
    if status is not None:
        rows = rows.filter(status=status)
    page = rows.order_by("domain")[offset : offset + limit]
    return [_to_brand(brand) for brand in page], rows.count()


def list_competitor_candidates(team_id: int, *, limit: int) -> list[CompetitorCandidate]:
    """Suggested brands that recent answers to non-branded prompts both name and cite, most likely competitor first."""
    return catalog.competitor_candidates(team_id, limit=limit)


def get_brand(team_id: int, brand_id: str) -> Brand:
    return _to_brand(_get_brand_row(team_id, brand_id))


# A burst of catalog edits shares one recompute, and each edit waits at most this long for it.
RECOMPUTE_DEBOUNCE_SECONDS = 60
# One DNS label: letters, digits and inner hyphens, at most 63 characters.
_DNS_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def create_brand(team_id: int, new: BrandCreate) -> Brand:
    raw = new.domain.strip()
    domain = catalog.registrable_domain(raw if "//" in raw else f"//{raw}")
    if domain is None or not _is_dns_name(domain):
        raise BrandCreateError(f"'{new.domain}' is not a valid domain. Use a domain such as example.com.")
    duplicate = BrandCreateError(
        f"The catalog already has {domain}. Update the existing brand instead of adding it again."
    )
    if AEOBrand.objects.for_team(team_id).filter(domain=domain).exists():
        raise duplicate
    try:
        # A savepoint, so a concurrent add of the same domain surfaces as a duplicate, not a broken transaction.
        with transaction.atomic():
            brand = AEOBrand.objects.for_team(team_id).create(
                team_id=resolve_effective_team_id(team_id),
                name=new.name or catalog.placeholder_name(domain),
                domain=domain,
                kind=new.kind,
                status=BrandStatus.CONFIRMED,
                source=BrandSource.MANUAL,
                aliases=_clean_aliases(new.aliases),
            )
    except IntegrityError as error:
        raise duplicate from error
    if catalog.counts_as_own(brand.kind, brand.status):
        _recompute_own_citations_on_commit(brand.team_id)
    _enrich_check_brands_on_commit(brand.team_id)
    # Rankings read the catalog's competitors, so a stored ranking from before the new brand is stale.
    bump_data_version_on_commit(brand.team_id)
    return _to_brand(brand)


def update_brand(team_id: int, brand_id: str, change: BrandUpdate, *, by_person: bool = True) -> Brand:
    brand = _get_brand_row(team_id, brand_id)
    previous_kind, previous_status = brand.kind, brand.status
    before = identity_of(brand)
    # Only the fields sent are written, so two people editing different fields do not undo each other.
    changed: list[str] = []
    if change.name is not None:
        brand.name = change.name
        changed.append("name")
    if change.kind is not None:
        brand.kind = change.kind
        changed.append("kind")
    if change.status is not None:
        brand.status = change.status
        changed.append("status")
    if change.aliases is not None:
        brand.aliases = _clean_aliases(change.aliases)
        changed.append("aliases")
    if changed:
        brand.save(update_fields=[*changed, "updated_at"])
    # Any kind or status edit, not only one that flips this row: two concurrent edits can each look
    # like no change and still make the brand own together. A recompute with nothing stale writes nothing.
    if "kind" in changed or "status" in changed:
        _recompute_own_citations_on_commit(brand.team_id)
        # The stats count own mentions from the own brands when they were written, so they wait for a
        # rewrite from here. The pass starts once the debounced recompute above finishes.
        if _counts_as_own(previous_kind, previous_status) != _counts_as_own(brand.kind, brand.status):
            run_stats.mark_all_run_stats_pending(brand.team_id)
        # Rankings read the catalog's competitors, so a stored ranking from before the edit is stale.
        bump_data_version_on_commit(brand.team_id)
        # A person's verdict on a brand is the ground truth the shadow comparison scores models against.
        if by_person and jev.mode(brand.team_id) is not None:
            _capture_brand_reviewed_on_commit(brand, previous_kind=previous_kind, previous_status=previous_status)
    if "name" in changed or "aliases" in changed:
        # The pass sees only the new names, so the brands that the old names took mentions from are
        # marked here: renaming "Google Analytics 4" gives Google those mentions back.
        if neighbours := overlapping_brands([before], catalog_identities(brand.team_id)):
            mark_brands_stale(brand.team_id, neighbours)
    if changed:
        _enrich_check_brands_on_commit(brand.team_id)
    return _to_brand(brand)


def _counts_as_own(kind: str, status: str) -> bool:
    return kind == BrandKind.OWN and status != BrandStatus.IGNORED


def _recompute_own_citations_on_commit(team_id: int) -> None:
    """Past checks were scored against the own domains of their run day, so a change to the own
    domains recomputes them in the background, once the brand change is visible to the task.

    Edits within the debounce window share one task, which reads the domains when it starts. When the
    enqueue fails, the brand change stands and the reconcile after the next citation run catches up."""

    def enqueue() -> None:
        try:
            if get_client().set(
                f"aeo_own_citations_recompute_queued:{team_id}", 1, nx=True, ex=RECOMPUTE_DEBOUNCE_SECONDS
            ):
                recompute_aeo_own_citations_task.apply_async((team_id,), countdown=RECOMPUTE_DEBOUNCE_SECONDS)
        except Exception as error:
            capture_exception(error, {"team_id": team_id})

    transaction.on_commit(enqueue)


def _capture_brand_reviewed_on_commit(brand: AEOBrand, *, previous_kind: str, previous_status: str) -> None:
    """The review travels in the task, read from the row as this edit saved it, so a later edit cannot relabel it.
    When the enqueue fails, the brand change stands and only this review goes unscored."""

    def enqueue() -> None:
        try:
            review = shadow.brand_review(
                brand.team_id, brand, previous_kind=previous_kind, previous_status=previous_status
            )
            capture_aeo_brand_reviewed_task.delay(brand.team_id, review)
        except Exception as error:
            capture_exception(error, {"team_id": brand.team_id})

    transaction.on_commit(enqueue)


def _enrich_check_brands_on_commit(team_id: int) -> None:
    """A brand that is new or now goes by other names has its matches resolved again across the stored
    answers, in the background, once the change is visible to the task. Edits within the debounce window
    share one task. When the enqueue fails, the pending-pass sweep finds the stale brand and starts the pass."""

    def enqueue() -> None:
        try:
            if get_client().set(f"aeo_check_brands_enrich_queued:{team_id}", 1, nx=True, ex=RECOMPUTE_DEBOUNCE_SECONDS):
                enrich_aeo_check_brands_task.apply_async((team_id,), countdown=RECOMPUTE_DEBOUNCE_SECONDS)
        except Exception as error:
            capture_exception(error, {"team_id": team_id})

    transaction.on_commit(enqueue)


def _is_dns_name(domain: str) -> bool:
    labels = domain.split(".")
    return len(domain) <= 253 and len(labels) >= 2 and all(_DNS_LABEL.match(label) for label in labels)


def _clean_aliases(aliases: tuple[str, ...]) -> list[str]:
    # Order kept and duplicates dropped, so the mention regex gets each name once.
    return list(dict.fromkeys(alias.strip() for alias in aliases if alias.strip()))


def _get_brand_row(team_id: int, brand_id: str) -> AEOBrand:
    try:
        return AEOBrand.objects.for_team(team_id).get(id=brand_id)
    except (AEOBrand.DoesNotExist, ValueError, ValidationError) as error:
        raise BrandNotFoundError(brand_id) from error


def _to_brand(brand: AEOBrand) -> Brand:
    return Brand(
        id=str(brand.id),
        name=brand.name,
        domain=brand.domain,
        kind=BrandKind(brand.kind),
        status=BrandStatus(brand.status),
        source=BrandSource(brand.source),
        aliases=_strings(brand.aliases),
        created_at=brand.created_at,
        updated_at=brand.updated_at,
    )


def list_keywords(team_id: int) -> list[Keyword]:
    """The project's whole keyword list, by keyword. It is capped, so it is never paged."""
    return keywords.list_keywords(team_id)


def get_keyword(team_id: int, keyword_id: str) -> Keyword:
    """Raises KeywordNotFoundError when the project has no such keyword."""
    return keywords.get_keyword(team_id, keyword_id)


def create_keywords(team_id: int, texts: list[str]) -> KeywordCreateResult:
    """Raises KeywordLimitError when the new keywords would take the project past its cap."""
    result = keywords.create_keywords(team_id, texts)
    if result.created:
        _match_new_keywords_on_commit(team_id)
    return result


def _match_new_keywords_on_commit(team_id: int) -> None:
    """New keywords are matched against the stored answers in the background, once they are visible to
    the task. When the enqueue fails, the pending-pass sweep finds the unmatched keywords and starts the pass."""

    def enqueue() -> None:
        try:
            enrich_aeo_check_keywords_task.delay(team_id)
        except Exception as error:
            capture_exception(error, {"team_id": team_id})

    transaction.on_commit(enqueue)


def delete_keyword(team_id: int, keyword_id: str) -> None:
    """Raises KeywordNotFoundError when the project has no such keyword."""
    keywords.delete_keyword(team_id, keyword_id)


def get_keyword_report(
    team_id: int,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
) -> KeywordReport:
    """How each keyword shows up in the prompts, the engines' searches and the answers from `date_from` to
    `date_to` in the team's timezone, counting only the checks on one side of the branded split, of one
    engine, or of one topic when those are set. Raises InvalidDateRangeError."""
    return keywords.get_keyword_report(
        team_id,
        target_domains=catalog.own_domains(team_id),
        timezone_name=timezone_name,
        window=_window(timezone_name, date_from, date_to, default_date_from=KEYWORD_DEFAULT_DATE_FROM),
        scope=CheckScope(segment=branded, engine=engine, topic=topic),
    )


def get_keyword_modifiers(
    team_id: int,
    *,
    timezone_name: str,
    date_from: str | None = None,
    date_to: str | None = None,
    keyword: str | None = None,
    branded: BrandedSegment = BrandedSegment.ALL,
    engine: str | None = None,
    topic: str | None = None,
) -> KeywordModifierReport:
    """The words the engines added to their searches beyond the prompt from `date_from` to `date_to`,
    optionally only in answers whose searches contain `keyword`, and only in the checks on one side of the
    branded split, of one engine, or of one topic when those are set."""
    return keywords.get_keyword_modifiers(
        team_id,
        target_domains=catalog.own_domains(team_id),
        window=_window(timezone_name, date_from, date_to, default_date_from=KEYWORD_DEFAULT_DATE_FROM),
        keyword=keyword,
        scope=CheckScope(segment=branded, engine=engine, topic=topic),
    )


def start_keyword_suggestions(team_id: int, request: KeywordSuggestionRequest) -> KeywordSuggestionJob:
    """Queue keyword suggestions and return the pending job. Poll get_keyword_suggestions for the result.
    Raises KeywordLimitError when the keyword list is already full, and OutOfAICreditsError when the organization
    has no AI credits left."""
    raise_if_out_of_ai_credits(team_id)
    if keyword_suggestions.suggestion_count(request.count, len(keyword_suggestions.existing_keywords(team_id))) == 0:
        raise KeywordLimitError(keyword_suggestions.NO_ROOM_ERROR)
    job = keyword_suggestions.create_job(team_id)
    try:
        # A task still queued when readers would see the job as failed is dropped by the broker instead of run.
        suggest_aeo_keywords_task.apply_async(
            args=(
                team_id,
                job.id,
                {
                    "domain": request.domain,
                    "brand": request.brand,
                    "description": request.description,
                    "count": request.count,
                },
            ),
            expires=keyword_suggestions.SUGGESTION_JOB_STALE_SECONDS,
        )
    except Exception:
        # Without a queued task nothing would ever finish the pending job.
        keyword_suggestions.fail_job(team_id, job.id, "Keyword suggestions could not start. Try again in a minute.")
        raise
    return job


def get_keyword_suggestions(team_id: int, job_id: str) -> KeywordSuggestionJob:
    """Raises KeywordSuggestionJobNotFoundError when the job is unknown or expired."""
    return keyword_suggestions.load_job(team_id, job_id)


def start_prompt_suggestions(team_id: int, request: PromptSuggestionRequest) -> PromptSuggestionJob:
    """Queue prompt suggestions and return the pending job. Poll get_prompt_suggestions for the result.
    Raises OutOfAICreditsError when the organization has no AI credits left."""
    raise_if_out_of_ai_credits(team_id)
    job = suggestions.create_job(team_id)
    try:
        suggest_aeo_prompts_task.delay(
            team_id,
            job.id,
            {
                "domain": request.domain,
                "brand": request.brand,
                "description": request.description,
                "competitors": list(request.competitors),
                "topics": list(request.topics),
                "count": request.count,
            },
        )
    except Exception:
        # Without a queued task nothing would ever finish the pending job.
        suggestions.fail_job(team_id, job.id, "Prompt suggestions could not start. Try again in a minute.")
        raise
    return job


def get_prompt_suggestions(team_id: int, job_id: str) -> PromptSuggestionJob:
    """Raises PromptSuggestionJobNotFoundError when the job is unknown or expired."""
    return suggestions.load_job(team_id, job_id)


def _get_prompt_row(team_id: int, prompt_id: str, *, lock: bool = False) -> AEOPrompt:
    prompts = AEOPrompt.objects.for_team(team_id)
    try:
        return (prompts.select_for_update() if lock else prompts).get(id=prompt_id)
    except (AEOPrompt.DoesNotExist, ValueError, ValidationError) as error:
        raise PromptNotFoundError(prompt_id) from error


def _validated_text(text: str) -> str:
    normalized = normalize_prompt(text)
    if not normalized:
        raise PromptUpdateError("The prompt text can't be empty.")
    if len(normalized) > MAX_PROMPT_LENGTH:
        raise PromptUpdateError(f"The prompt text can be at most {MAX_PROMPT_LENGTH} characters.")
    return normalized


def _check_update_allowed(prompt: AEOPrompt, change: PromptUpdate) -> None:
    if change.prompt is not None and change.current_version is not None:
        raise PromptUpdateError("Send either 'prompt' or 'current_version', not both.")
    if change.version_description is not None and change.prompt is None:
        raise PromptUpdateError("'version_description' describes a text change. Send it with 'prompt'.")
    changes_text = change.prompt is not None or change.current_version is not None
    if change.archived:
        if changes_text or change.topic is not None or change.active:
            raise PromptUpdateError("Archive a prompt on its own, without other changes.")
    elif prompt.archived_at is None:
        return
    elif change.archived is None:
        raise PromptUpdateError("This prompt is archived. Restore it first.")
    elif changes_text:
        raise PromptUpdateError("Restore the prompt before you change its text.")


def _archive(prompt: AEOPrompt) -> None:
    if prompt.archived_at is None:
        prompt.archived_at = timezone.now()
    prompt.active = False
    prompt.save(update_fields=["archived_at", "active", "updated_at"])


def _add_version(prompt: AEOPrompt, text: str, *, description: str, user_id: int | None) -> None:
    _check_text_is_free(prompt, text)
    versions = AEOPromptVersion.objects.for_team(prompt.team_id).filter(prompt_id=prompt.id)
    latest = versions.aggregate(latest=Max("version"))["latest"]
    if latest is None:
        # A prompt imported by a release without versions has none yet, so record its text as version 1 first.
        AEOPromptVersion.objects.for_team(prompt.team_id).create(
            team_id=prompt.team_id, prompt=prompt, version=1, text=prompt.prompt, created_by_id=prompt.created_by_id
        )
        latest = 1
    version = AEOPromptVersion.objects.for_team(prompt.team_id).create(
        team_id=prompt.team_id,
        prompt=prompt,
        version=latest + 1,
        text=text,
        version_description=description,
        created_by_id=user_id,
    )
    _use_text(prompt, text, version.version)


def _switch_to_version(prompt: AEOPrompt, number: int) -> None:
    version = (
        AEOPromptVersion.objects.for_team(prompt.team_id)
        .filter(prompt_id=prompt.id, version=number)
        .only("text", "version")
        .first()
    )
    if version is None:
        raise PromptUpdateError(f"This prompt has no version {number}.")
    _check_text_is_free(prompt, version.text)
    _use_text(prompt, version.text, version.version)


def _use_text(prompt: AEOPrompt, text: str, version: int) -> None:
    prompt.prompt = text
    prompt.prompt_hash = prompt_hash(text)
    prompt.current_version = version


def _check_text_is_free(prompt: AEOPrompt, text: str) -> None:
    clash = (
        AEOPrompt.objects.for_team(prompt.team_id)
        .filter(prompt_hash=prompt_hash(text))
        .exclude(id=prompt.id)
        .only("archived_at")
        .first()
    )
    if clash is not None:
        raise _text_conflict(archived=clash.archived_at is not None)


def _save_edit(prompt: AEOPrompt) -> None:
    fields = ["active", "topic", "archived_at", "prompt", "prompt_hash", "current_version", "updated_at"]
    try:
        # A savepoint, so a concurrent write of the same text surfaces as a conflict, not a broken transaction.
        with transaction.atomic():
            prompt.save(update_fields=fields)
    except IntegrityError as error:
        raise _text_conflict(archived=False) from error


def _text_conflict(*, archived: bool) -> PromptTextConflictError:
    if archived:
        return PromptTextConflictError("An archived prompt already has this text. Restore that prompt instead.")
    return PromptTextConflictError("Another prompt in the set already has this text.")


_LIST_FIELDS = (
    "id",
    "run_id",
    "engine",
    "mode",
    "model",
    "created_at",
    "cited",
    "check_failed",
    "error",
    "cited_urls",
    "target_urls",
    "target_best_position",
    "top_cited_domains",
    "search_queries",
    "snippet",
    "truncated",
    "prompt_version",
    "brand_sentiment",
    "brand_sentiment_score",
    "brand_sentiment_sentences",
)


def _with_answer_snippet(checks: QuerySet[AEOCitationCheck]) -> QuerySet[AEOCitationCheck]:
    # Only a check the snippet backfill has not reached reads a slice of its answer: CASE never
    # evaluates the slice for the others.
    not_backfilled = Q(answer_truncated__isnull=True)
    return checks.annotate(
        snippet=Case(
            When(not_backfilled, then=Substr("answer_text", 1, ANSWER_SNIPPET_CHARS)),
            default=F("answer_snippet"),
            output_field=TextField(),
        ),
        truncated=Case(
            When(
                not_backfilled,
                then=GreaterThan(Length(Substr("answer_text", 1, ANSWER_SNIPPET_CHARS + 1)), ANSWER_SNIPPET_CHARS),
            ),
            default=F("answer_truncated"),
            output_field=BooleanField(),
        ),
    )


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(str(item) for item in value) if isinstance(value, list) else ()


def _sentiment_sentences(value: Any) -> tuple[BrandSentimentSentence, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        BrandSentimentSentence(start=item["start"], end=item["end"], label=item["label"], score=item["score"])
        for item in value
    )


def _to_prompt_check(row: dict[str, Any]) -> PromptCheck:
    return PromptCheck(**_check_values(row))


def _check_values(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "run_id": str(row["run_id"]),
        "engine": row["engine"],
        "mode": CheckMode(row["mode"]),
        "model": row["model"],
        "created_at": row["created_at"],
        "cited": row["cited"],
        "check_failed": row["check_failed"],
        "error": row["error"],
        "cited_urls": _strings(row["cited_urls"]),
        "target_urls": _strings(row["target_urls"]),
        "target_best_position": row["target_best_position"],
        "top_cited_domains": _strings(row["top_cited_domains"]),
        "search_queries": _strings(row["search_queries"]),
        "answer_text": row.get("answer_text"),
        "answer_snippet": row["snippet"],
        "answer_truncated": bool(row["truncated"]),
        "prompt_version": row["prompt_version"],
        "brand_sentiment": row["brand_sentiment"],
        "brand_sentiment_score": row["brand_sentiment_score"],
        "brand_sentiment_sentences": _sentiment_sentences(row["brand_sentiment_sentences"]),
    }


def _latest_checks(team_id: int, prompt_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[PromptEngineCheck, ...]]:
    if not prompt_ids:
        return {}
    # Pick each prompt and engine's latest check first, so only those wide rows are read.
    latest_ids = (
        AEOCitationCheck.objects.for_team(team_id)
        .filter(prompt_id__in=prompt_ids)
        .order_by("prompt_id", "engine", "-created_at")
        .distinct("prompt_id", "engine")
        .values("id")
    )
    rows = (
        AEOCitationCheck.objects.for_team(team_id)
        .filter(id__in=latest_ids)
        .annotate(
            # A failed check has no `names_brand`, which makes the filter NULL, so default it to not mentioned.
            mentioned=Coalesce(
                ExpressionWrapper(Q(check_failed=False) & mention_filter(), output_field=BooleanField()),
                Value(False),
            )
        )
        .order_by("prompt_id", "engine")
        .values(
            "prompt_id",
            "engine",
            "mode",
            "cited",
            "mentioned",
            "check_failed",
            "target_best_position",
            "search_queries",
            "created_at",
        )
    )
    checks: dict[uuid.UUID, list[PromptEngineCheck]] = defaultdict(list)
    for row in rows:
        checks[row["prompt_id"]].append(
            PromptEngineCheck(
                engine=row["engine"],
                mode=CheckMode(row["mode"]),
                cited=row["cited"],
                mentioned=row["mentioned"],
                check_failed=row["check_failed"],
                target_best_position=row["target_best_position"],
                search_queries=_strings(row["search_queries"]),
                checked_at=row["created_at"],
            )
        )
    return {prompt_id: tuple(engine_checks) for prompt_id, engine_checks in checks.items()}


def _version_counts(team_id: int, prompt_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not prompt_ids:
        return {}
    rows = (
        AEOPromptVersion.objects.for_team(team_id)
        .filter(prompt_id__in=prompt_ids)
        .values("prompt_id")
        .annotate(versions=Count("id"))
    )
    return {row["prompt_id"]: row["versions"] for row in rows}


def _to_prompts(team_id: int, rows: list[AEOPrompt]) -> list[Prompt]:
    prompt_ids = [row.id for row in rows]
    target_domains = catalog.own_domains(team_id)
    latest_checks = _latest_checks(team_id, prompt_ids)
    version_counts = _version_counts(team_id, prompt_ids)
    pattern = brand_pattern(target_domains)
    return [
        _to_prompt(
            row,
            latest_checks.get(row.id, ()),
            version_count=version_counts.get(row.id, 0),
            branded=bool(pattern and pattern.search(row.prompt)),
        )
        for row in rows
    ]


def _to_prompt(
    prompt: AEOPrompt, latest_checks: tuple[PromptEngineCheck, ...], *, version_count: int, branded: bool
) -> Prompt:
    visibility = (prompt.evidence or {}).get("external_visibility")
    return Prompt(
        id=str(prompt.id),
        prompt=prompt.prompt,
        topic=prompt.topic,
        prompt_source=prompt.prompt_source,
        rank=prompt.rank,
        active=prompt.active,
        last_checked_at=prompt.last_checked_at,
        external_visibility=float(visibility) if isinstance(visibility, int | float) else None,
        created_at=prompt.created_at,
        updated_at=prompt.updated_at,
        archived_at=prompt.archived_at,
        current_version=prompt.current_version,
        version_count=version_count,
        latest_checks=latest_checks,
        branded=branded,
    )


def get_setup_context(team_id: int) -> SetupContext:
    """The websites the project may be about and what it already has, for the setup screen."""
    return auto_setup.read_context(Team.objects.select_related("organization").get(id=team_id))


def start_setup(team_id: int, request: SetupRequest) -> SetupJob:
    """Queue setup and return the pending job. Poll get_setup for the steps. Raises SetupRequestError when the
    domain or the engines cannot be used, SetupAlreadyRunningError while another setup job is pending, and
    OutOfAICreditsError when the organization has no AI credits left."""
    raise_if_out_of_ai_credits(team_id)
    domain = ""
    engine_changes: dict[str, bool] = {}
    if not request.only_first_run:
        raw = request.domain.strip()
        domain = catalog.registrable_domain(raw if "//" in raw else f"//{raw}") or ""
        if not domain or not _is_dns_name(domain):
            raise SetupRequestError(f"'{request.domain}' is not a valid domain. Use a domain such as example.com.")
        if request.engines is not None:
            engine_changes = _setup_engine_changes(team_id, set(request.engines))
    # The lock comes first, so a request that loses it to a 409 leaves the running job's engines alone.
    job = auto_setup.create_job(team_id)
    try:
        _apply_setup_engines(team_id, engine_changes)
        # A task still queued when it could no longer finish in time is dropped by the broker instead of run.
        set_up_aeo_task.apply_async(
            args=(
                team_id,
                job.id,
                {
                    "domain": domain,
                    "brand": request.brand,
                    "description": request.description,
                    "run_first_check": request.run_first_check,
                    "only_first_run": request.only_first_run,
                    "activate_paused_prompts": request.activate_paused_prompts,
                    "prompt_count": request.prompt_count,
                },
            ),
            expires=auto_setup.SETUP_START_WINDOW_SECONDS,
        )
    except Exception:
        # Without a queued task nothing would ever finish the pending job.
        auto_setup.fail_job(team_id, job.id, "Setup could not start. Try again in a minute.")
        raise
    return job


def reset_setup(team_id: int) -> None:
    auto_setup.reset(team_id)


def cancel_setup(team_id: int, job_id: str) -> SetupJob:
    return auto_setup.cancel_job(team_id, job_id)


def stop_checks(team_id: int) -> None:
    """Stop the project's check run. Checks already in flight finish and are kept; the rest are dropped. A run that a
    setup job has yet to queue is skipped when it starts."""
    run_stop.request_stop(team_id)


def get_setup(team_id: int, job_id: str) -> SetupJob:
    """Raises SetupJobNotFoundError when the job is unknown or expired."""
    return auto_setup.load_job(team_id, job_id)


def _setup_engine_changes(team_id: int, chosen: set[str]) -> dict[str, bool]:
    """The engine settings the choice would change, read before the job is created so an unusable choice is a 400."""
    current = engine_settings.list_engine_settings(team_id)
    unknown = chosen - {setting.engine for setting in current}
    if unknown:
        raise SetupRequestError(f"Unknown engines: {', '.join(sorted(unknown))}.")
    if not chosen:
        raise SetupRequestError("Choose at least one engine.")
    # An engine this deployment cannot run yet may still be chosen. It stays on, and the runner skips it until it
    # becomes available.
    return {
        setting.engine: setting.engine in chosen for setting in current if setting.enabled != (setting.engine in chosen)
    }


def _apply_setup_engines(team_id: int, changes: dict[str, bool]) -> None:
    # Written before the job is queued, so the first run, and every daily run after it, uses only these engines.
    for engine, enabled in changes.items():
        engine_settings.update_engine_setting(team_id, engine, EngineSettingUpdate(enabled=enabled))
