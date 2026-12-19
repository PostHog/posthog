"""Suggest keywords for a project's keyword list with Claude, through the AI gateway.

Claude ranks the keywords from the site, the tracked prompts and topics, and the web searches the engines ran
while answering those prompts. PostHog has no search-volume data, so the only number on a suggestion is how many
answers searched for it, which PostHog counts itself the way the keyword report does.

Generation runs in a Celery task, and the result waits in the cache for the client to poll. Suggestions are never
saved as keywords. A person reviews them and adds the ones they keep.
"""

from __future__ import annotations

import re
import time
import uuid
import datetime as dt
from collections import Counter
from collections.abc import Mapping, Sequence

from django.core.cache import caches
from django.utils import timezone

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.llm.gateway_client import resolve_ai_gateway_config
from posthog.security.llm_prompt_sanitization import sanitize_user_text

from products.aeo.backend import catalog, jev
from products.aeo.backend.brand import brand_names
from products.aeo.backend.cache_aliases import SUGGESTION_CACHE_ALIAS
from products.aeo.backend.engines import AICreditsExhausted
from products.aeo.backend.facade.contracts import (
    KEYWORD_MAX_LENGTH,
    KEYWORD_SUGGESTION_SEARCH_CHECKS,
    KEYWORD_SUGGESTION_SEARCH_DAYS,
    MAX_KEYWORDS_PER_TEAM,
    MAX_SUGGESTED_KEYWORDS,
    OUT_OF_AI_CREDITS_MESSAGE,
    BrandKind,
    BrandStatus,
    KeywordSuggestion,
    KeywordSuggestionError,
    KeywordSuggestionJob,
    KeywordSuggestionJobNotFoundError,
    KeywordSuggestionRequest,
    SuggestionJobStatus,
)
from products.aeo.backend.keywords import normalize_keyword
from products.aeo.backend.llm import DEADLINE_SECONDS, UnreadableAnswerError, answer_items, ask_with_web_search, visible
from products.aeo.backend.models import AEOBrand, AEOCitationCheck, AEOKeyword, AEOPrompt
from products.aeo.backend.suggestions import REASON_MAX_LENGTH, SUGGESTION_JOB_STALE_SECONDS, SUGGESTION_JOB_TTL_SECONDS
from products.ml_inference.backend.facade.contracts import DecisionQuestion
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)

MAX_KEYWORD_WORDS = 4
MAX_KEYWORD_SEARCHES = 2
# Each keyword takes roughly 40 tokens of JSON; the rest leaves room for research notes.
BASE_KEYWORD_TOKENS = 2000
TOKENS_PER_KEYWORD = 80
MAX_SEARCHES_IN_INSTRUCTIONS = 80
MAX_PROMPTS_IN_INSTRUCTIONS = 60
MAX_TOPICS_IN_INSTRUCTIONS = 30
MAX_COMPETITORS_IN_INSTRUCTIONS = 20
NO_ROOM_ERROR = (
    f"The keyword list is full. A project tracks up to {MAX_KEYWORDS_PER_TEAM} keywords. Remove some keywords first."
)
FAILED_ERROR = "Keyword suggestions failed. Try again in a minute."
STALE_JOB_ERROR = "Keyword suggestions stopped before they finished. Try again."
UNREADABLE_ANSWER_ERROR = "The suggestions couldn't be read. Try again."


@frozen
class SearchCount:
    search: str
    checks: int


@frozen
class KeywordContext:
    """What the project already has, read once per job and given to Claude and to the parser."""

    brand_names: tuple[str, ...]
    competitors: tuple[str, ...]
    prompts: tuple[str, ...]
    topics: tuple[str, ...]
    # One tuple per answered check, most recent first, with that check's distinct searches lowercased.
    searches: tuple[tuple[str, ...], ...]
    existing_keywords: frozenset[str]

    @property
    def top_searches(self) -> list[SearchCount]:
        counts = Counter(search for check in self.searches for search in check)
        return [
            SearchCount(search=search, checks=checks)
            for search, checks in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[
                :MAX_SEARCHES_IN_INSTRUCTIONS
            ]
        ]


_INSTRUCTIONS = """You help a team choose the keywords to track for AI visibility. A keyword is a word or short phrase, \
such as a product category, a feature or a problem, that the team wants AI assistants like ChatGPT and Claude to \
connect with its brand. For each keyword, the team sees how often it appears in the questions it tracks, in the web \
searches the assistants run while answering, and in their answers.

If the information below is not enough to understand the product, use web search to read {domain}.

Then choose the {count} keywords most worth tracking, the most important first. Follow these rules:
- Prefer keywords the assistants already search for. The searches below come from the team's tracked questions, \
and a keyword that many of them contain is a strong choice.
- Write each keyword in lowercase, in one to {max_words} words, the way a person types it. Use no quotes and no \
punctuation other than hyphens.
- Keep keywords about the category, the problems and the features. Do not name {brand_name} or a competitor, and do \
not add a year.
- Write each keyword so it can appear word for word inside a question or an answer, because it matches as a phrase.
- Do not repeat or reword a keyword the team already tracks.

Brand: {brand}
Site: {domain}
What it does and who it is for: {description}
Competitors: {competitors}
Topics of the tracked questions: {topics}
Questions the team tracks:
{prompts}
Web searches the assistants ran while answering, with the number of answers that ran each:
{searches}
Keywords the team already tracks, which you must not repeat:
{existing}

Answer with only a JSON array, no other text. Each item has these keys:
"keyword" (string), "reason" (one short sentence on why the team should track it)."""


def _plain(value: str, max_len: int) -> str:
    return sanitize_user_text(value, max_len)


def _bullets(values: Sequence[str]) -> str:
    return "\n".join(f"- {value}" for value in values) or "- none"


def build_keyword_instructions(request: KeywordSuggestionRequest, context: KeywordContext, *, count: int) -> str:
    brand = _plain(request.brand, 200)
    return _INSTRUCTIONS.format(
        domain=_plain(request.domain, 200),
        count=count,
        max_words=MAX_KEYWORD_WORDS,
        brand=brand or "infer it from the site",
        brand_name=brand or "the brand",
        description=_plain(request.description, 1000) or "infer it from the site",
        competitors=", ".join(_plain(c, 200) for c in context.competitors[:MAX_COMPETITORS_IN_INSTRUCTIONS])
        or "unknown",
        topics=", ".join(_plain(t, 100) for t in context.topics[:MAX_TOPICS_IN_INSTRUCTIONS]) or "none yet",
        prompts=_bullets([_plain(p, 300) for p in context.prompts[:MAX_PROMPTS_IN_INSTRUCTIONS]]),
        searches=_bullets([f"{_plain(s.search, 200)} ({s.checks})" for s in context.top_searches]),
        existing=_bullets([_plain(k, KEYWORD_MAX_LENGTH) for k in sorted(context.existing_keywords)]),
    )


def _names_a_term(keyword: str, terms: frozenset[str]) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", keyword) for term in terms)


def parse_keyword_suggestions(
    text: str,
    *,
    count: int,
    existing_keywords: frozenset[str],
    excluded_terms: frozenset[str],
    searches: Sequence[Sequence[str]],
) -> list[KeywordSuggestion]:
    """Turn the model's answer into suggestions in the model's order, dropping malformed items, duplicates,
    keywords the list has, and keywords that name the brand. The model read third-party pages,
    so every string is sanitized."""
    try:
        items = answer_items(text)
    except UnreadableAnswerError as error:
        raise KeywordSuggestionError(UNREADABLE_ANSWER_ERROR) from error
    seen = set(existing_keywords)
    suggestions: list[KeywordSuggestion] = []
    for item in items:
        if len(suggestions) >= count:
            break
        if not isinstance(item, dict):
            continue
        raw = normalize_keyword(visible(str(item.get("keyword") or "")))
        keyword = normalize_keyword(_plain(raw, KEYWORD_MAX_LENGTH))
        # Sanitizing that changes visible text (a stripped tag, a cut) would track wording nobody chose, so the item goes.
        if not keyword or keyword != raw or keyword in seen:
            continue
        if len(keyword.split()) > MAX_KEYWORD_WORDS or _names_a_term(keyword, excluded_terms):
            continue
        seen.add(keyword)
        suggestions.append(
            KeywordSuggestion(
                keyword=keyword,
                reason=_plain(str(item.get("reason") or ""), REASON_MAX_LENGTH),
                # Counted per answer, as the keyword report counts `searched_checks`.
                searched_checks=sum(1 for check in searches if any(keyword in search for search in check)),
            )
        )
    return suggestions


def suggestion_count(requested: int, existing: int) -> int:
    """How many keywords to ask for: the request, capped by the suggestion limit and the room left in the list."""
    return max(0, min(requested, MAX_SUGGESTED_KEYWORDS, MAX_KEYWORDS_PER_TEAM - existing))


def existing_keywords(team_id: int) -> frozenset[str]:
    return frozenset(AEOKeyword.objects.for_team(team_id).values_list("keyword", flat=True))


def read_context(team_id: int) -> KeywordContext:
    live_prompts = AEOPrompt.objects.for_team(team_id).filter(archived_at__isnull=True)
    prompts = live_prompts.order_by("-active", "-rank", "-created_at").values_list("prompt", flat=True)
    topics = live_prompts.exclude(topic="").order_by("topic").values_list("topic", flat=True).distinct()
    competitors = (
        AEOBrand.objects.for_team(team_id)
        .filter(kind=BrandKind.COMPETITOR)
        .exclude(status=BrandStatus.IGNORED)
        .order_by("name")
        .values_list("name", flat=True)[:MAX_COMPETITORS_IN_INSTRUCTIONS]
    )
    checks = (
        AEOCitationCheck.objects.for_team(team_id)
        .filter(created_at__gte=timezone.now() - dt.timedelta(days=KEYWORD_SUGGESTION_SEARCH_DAYS), check_failed=False)
        .order_by("-created_at")
        .values_list("search_queries", flat=True)[:KEYWORD_SUGGESTION_SEARCH_CHECKS]
    )
    searches = [
        tuple(dict.fromkeys(" ".join(str(query).split()).lower() for query in queries if query))
        for queries in checks
        if isinstance(queries, list)
    ]
    return KeywordContext(
        brand_names=brand_names(catalog.own_domains(team_id)),
        competitors=tuple(competitors),
        prompts=tuple(prompts[:MAX_PROMPTS_IN_INSTRUCTIONS]),
        topics=tuple(topics[:MAX_TOPICS_IN_INSTRUCTIONS]),
        searches=tuple(searches),
        existing_keywords=existing_keywords(team_id),
    )


def _excluded_terms(request: KeywordSuggestionRequest, context: KeywordContext) -> frozenset[str]:
    terms = set(context.brand_names)
    if request.brand:
        terms.add(normalize_keyword(request.brand))
    terms.discard("")
    return frozenset(terms)


# Words a keyword never starts or ends with, in English and Portuguese, the languages tracked questions come in.
_STOP_WORDS = frozenset(
    """
a an the and or but if because as until while of at by for with about against between into through during
before after above below to from up down in out on off over under again further then once here there when
where why how all any both each few more most other some such no nor not only own same so than too very can
will just should now i me my we our you your he she it its they them their what which who whom this that
these those am is are was were be been being have has had having do does did doing would could might must
shall may also like get got use using used need needs want wants best top good better vs versus
o os as um uma uns umas e ou mas se porque como até enquanto de do da dos das em no na nos nas por para com
sobre entre durante antes depois sem sob desde ao aos à às que qual quais quem onde quando quanto este esta
estes estas esse essa esses essas aquele aquela isso isto aquilo eu tu ele ela nós vós eles elas meu minha
seu sua nosso nossa é são foi foram ser estar tem têm ter há não sim mais menos muito pouco já ainda também
melhor melhores
""".split()
)
_WORD = re.compile(r"[^\W_]+(?:[-'][^\W_]+)*")
MAX_KEYWORD_CANDIDATES = 96
# The de-duplication compares each phrase with every one kept, so only the most widely shared phrases enter it.
MAX_RANKED_PHRASES = 4 * MAX_KEYWORD_CANDIDATES
# The decision model's share of the suggestion deadline: Claude keeps the rest when the model stalls.
JEV_KEYWORD_SECONDS = 60
KEEP_KEYWORD_PROBABILITY = 0.5
_KEYWORD_QUESTION = DecisionQuestion(
    type=DecisionQuestionType.NOUL,
    instructions="Is `{key}` a keyword worth tracking for the AI visibility of `site`: a product category, a "
    "feature, a use case or a problem that a buyer of what `site` sells would type into an AI assistant, where the "
    "brand should come up in the answer?",
    criteria={
        "true": "A clear, self-contained phrase about the category, a feature, a use case or a problem the site "
        "solves, written the way a person types it.",
        "false": "A fragment that is not a phrase on its own, a generic word, a brand or company name, a place or a "
        "date, a phrase about something the site does not sell, or wording nobody would type.",
    },
)


def _phrases(text: str) -> set[str]:
    """Every run of up to MAX_KEYWORD_WORDS words that neither starts nor ends with a stop word or a short word."""
    words = [match.group().lower() for match in _WORD.finditer(text)]
    edge = [word not in _STOP_WORDS and len(word) >= 3 for word in words]
    return {
        " ".join(words[start:end])
        for start in range(len(words))
        for end in range(start + 1, min(start + MAX_KEYWORD_WORDS, len(words)) + 1)
        if edge[start] and edge[end - 1] and len(" ".join(words[start:end])) <= KEYWORD_MAX_LENGTH
    }


def keyword_candidates(
    request: KeywordSuggestionRequest, context: KeywordContext
) -> list[tuple[str, Mapping[str, int]]]:
    """Phrases from the project's material, with the distinct texts per source each appears in. A search is a
    candidate on its own; anything else must recur and be two words or more. Most widely shared first."""
    texts = {
        "prompt": context.prompts,
        "topic": context.topics,
        "description": (request.description,),
        "search": [s.search for s in context.top_searches],
    }
    counts = {source: Counter(p for text in items for p in _phrases(text)) for source, items in texts.items()}
    excluded = _excluded_terms(request, context)
    ranked: list[tuple[str, Mapping[str, int]]] = []
    for phrase in sorted({phrase for found in counts.values() for phrase in found}):
        sources = {source: found[phrase] for source, found in counts.items() if found[phrase]}
        if phrase in context.existing_keywords or _names_a_term(phrase, excluded):
            continue
        if "search" in sources or (sum(sources.values()) >= 2 and " " in phrase):
            ranked.append((phrase, sources))
    ranked.sort(key=lambda item: (-len(item[1]), -sum(item[1].values()), -len(item[0].split())))
    ranked = ranked[:MAX_RANKED_PHRASES]
    # "replay tool" inside "session replay tool" with the same counts is the same term asked twice.
    kept: list[tuple[str, Mapping[str, int]]] = []
    for phrase, found in ranked:
        if not any(phrase in other and phrase != other and found == other_found for other, other_found in kept):
            kept.append((phrase, found))
    return kept[:MAX_KEYWORD_CANDIDATES]


def _candidate_reason(sources: Mapping[str, int]) -> str:
    parts = [f"{n} tracked question{'s' * (n != 1)}" for n in [sources.get("prompt", 0)] if n]
    parts += [f"{n} engine search{'es' * (n != 1)}" for n in [sources.get("search", 0)] if n]
    parts += ["the project's topics"] if sources.keys() & {"topic", "description"} else []
    return "Appears in " + ", ".join(parts) + "." if parts else ""


def select_keyword_suggestions(
    team_id: int, request: KeywordSuggestionRequest, context: KeywordContext, *, count: int, deadline: float
) -> list[KeywordSuggestion]:
    """The candidates Jev rates most worth tracking, most likely first. Raises when the model gives no answer."""
    candidates = keyword_candidates(request, context)
    if not candidates:
        return []
    answers = jev.ask(
        team_id,
        _KEYWORD_QUESTION,
        feature="keyword_selection",
        # The same treatment as Claude's instructions. The phrases are runs of plain words, so they need none.
        context={
            "site": _plain(request.domain, 200),
            "brand": _plain(request.brand, 200) or "unknown",
            "description": _plain(request.description, 1000) or "unknown",
        },
        items=[phrase for phrase, _ in candidates],
        item_key="phrases",
        deadline=min(deadline, time.monotonic() + JEV_KEYWORD_SECONDS),
    )
    scored = sorted(
        zip(candidates, map(jev.probability, answers)), key=lambda item: (-item[1], -sum(item[0][1].values()))
    )
    return [
        KeywordSuggestion(
            keyword=phrase,
            reason=_candidate_reason(sources),
            searched_checks=sum(1 for check in context.searches if any(phrase in search for search in check)),
        )
        for (phrase, sources), probability in scored[:count]
        if probability >= KEEP_KEYWORD_PROBABILITY
    ]


def generate_keyword_suggestions(
    team_id: int, request: KeywordSuggestionRequest, context: KeywordContext, *, count: int
) -> list[KeywordSuggestion]:
    # One deadline for both paths, so the fallback after a slow model still finishes inside the task's time limit.
    deadline = time.monotonic() + DEADLINE_SECONDS
    if jev.mode(team_id) == "live":
        picked = jev.with_fallback(
            lambda: select_keyword_suggestions(team_id, request, context, count=count, deadline=deadline),
            lambda: [],
            team_id=team_id,
            feature="keyword_selection",
        )
        # A project with no phrases yet, such as a fresh setup, gets nothing from Jev, so Claude writes them.
        if picked:
            return picked
    return write_keyword_suggestions(team_id, request, context, count=count, deadline=deadline)


def write_keyword_suggestions(
    team_id: int, request: KeywordSuggestionRequest, context: KeywordContext, *, count: int, deadline: float
) -> list[KeywordSuggestion]:
    """Keywords Claude writes after researching the site."""
    gateway = resolve_ai_gateway_config()
    if gateway is None:
        raise KeywordSuggestionError("Keyword suggestions are not available on this instance")
    trace_id = str(uuid.uuid4())
    try:
        answer = ask_with_web_search(
            gateway,
            build_keyword_instructions(request, context, count=count),
            team_id=team_id,
            trace_id=trace_id,
            aeo_feature="keyword_suggestions",
            max_tokens=BASE_KEYWORD_TOKENS + TOKENS_PER_KEYWORD * count,
            max_searches=MAX_KEYWORD_SEARCHES,
            deadline=deadline,
        )
    except AICreditsExhausted as error:
        logger.info("aeo_keyword_suggestions_out_of_credits", team_id=team_id, trace_id=trace_id)
        raise KeywordSuggestionError(OUT_OF_AI_CREDITS_MESSAGE) from error
    except (requests.RequestException, ValueError) as error:
        logger.warning("aeo_keyword_suggestions_failed", team_id=team_id, trace_id=trace_id, error=type(error).__name__)
        raise KeywordSuggestionError(FAILED_ERROR) from error
    if answer is None:
        logger.warning("aeo_keyword_suggestions_timed_out", team_id=team_id, trace_id=trace_id)
        raise KeywordSuggestionError("Keyword suggestions took too long. Try again with fewer keywords.")
    try:
        # Keywords added while Claude worked are removed later, so every usable item is kept here.
        return parse_keyword_suggestions(
            answer.text,
            count=MAX_SUGGESTED_KEYWORDS,
            existing_keywords=context.existing_keywords,
            excluded_terms=_excluded_terms(request, context),
            searches=context.searches,
        )
    except KeywordSuggestionError:
        # The gateway logs this call as a success, so an unreadable answer is only visible here.
        logger.warning(
            "aeo_keyword_suggestions_unreadable", team_id=team_id, trace_id=trace_id, stop_reason=answer.stop_reason
        )
        raise


def _job_key(team_id: int, job_id: str) -> str:
    return f"aeo_keyword_suggestions:{team_id}:{job_id}"


def _save_job(team_id: int, job: KeywordSuggestionJob, *, started_at: float | None = None) -> None:
    if started_at is None:
        stored = caches[SUGGESTION_CACHE_ALIAS].get(_job_key(team_id, job.id))
        started_at = stored.get("started_at", time.time()) if isinstance(stored, dict) else time.time()
    caches[SUGGESTION_CACHE_ALIAS].set(
        _job_key(team_id, job.id),
        {
            "started_at": started_at,
            "status": job.status.value,
            "error": job.error,
            "suggestions": [
                {"keyword": s.keyword, "reason": s.reason, "searched_checks": s.searched_checks}
                for s in job.suggestions
            ],
        },
        timeout=SUGGESTION_JOB_TTL_SECONDS,
    )


def load_job(team_id: int, job_id: str) -> KeywordSuggestionJob:
    stored = caches[SUGGESTION_CACHE_ALIAS].get(_job_key(team_id, job_id))
    if not isinstance(stored, dict):
        raise KeywordSuggestionJobNotFoundError(job_id)
    started_at = stored.get("started_at", 0)
    if stored["status"] == SuggestionJobStatus.PENDING and time.time() - started_at > SUGGESTION_JOB_STALE_SECONDS:
        # A hard kill or a lost task never writes a final status.
        job = KeywordSuggestionJob(id=job_id, status=SuggestionJobStatus.FAILED, error=STALE_JOB_ERROR)
        _save_job(team_id, job, started_at=started_at)
        return job
    return KeywordSuggestionJob(
        id=job_id,
        status=SuggestionJobStatus(stored["status"]),
        error=stored["error"],
        suggestions=tuple(
            KeywordSuggestion(keyword=item["keyword"], reason=item["reason"], searched_checks=item["searched_checks"])
            for item in stored["suggestions"]
        ),
    )


def create_job(team_id: int) -> KeywordSuggestionJob:
    job = KeywordSuggestionJob(id=str(uuid.uuid4()), status=SuggestionJobStatus.PENDING)
    _save_job(team_id, job, started_at=time.time())
    return job


def fail_job(team_id: int, job_id: str, error: str) -> None:
    _save_job(team_id, KeywordSuggestionJob(id=job_id, status=SuggestionJobStatus.FAILED, error=error))


def suggest_keywords(team_id: int, request: KeywordSuggestionRequest) -> list[KeywordSuggestion]:
    """Ask the model for keywords that fit the room left in the list. Raises KeywordSuggestionError."""
    context = read_context(team_id)
    count = suggestion_count(request.count, len(context.existing_keywords))
    if count == 0:
        raise KeywordSuggestionError(NO_ROOM_ERROR)
    candidates = generate_keyword_suggestions(team_id, request, context, count=count)
    # Read the list again, so keywords a person added while the model worked are neither suggested nor overflow the cap.
    existing = existing_keywords(team_id)
    room = suggestion_count(request.count, len(existing))
    return [candidate for candidate in candidates if candidate.keyword not in existing][:room]


def run_job(team_id: int, job_id: str, request: KeywordSuggestionRequest) -> None:
    # A task that waited in a backed-up queue may start after readers saw the job fail, so it must not pay for a call.
    try:
        if load_job(team_id, job_id).status != SuggestionJobStatus.PENDING:
            return
    except KeywordSuggestionJobNotFoundError:
        return
    try:
        suggestions = suggest_keywords(team_id, request)
    except KeywordSuggestionError as error:
        fail_job(team_id, job_id, str(error))
        return
    _save_job(
        team_id,
        KeywordSuggestionJob(id=job_id, status=SuggestionJobStatus.COMPLETED, suggestions=tuple(suggestions)),
    )
