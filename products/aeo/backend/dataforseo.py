"""Answer engines backed by DataForSEO, on PostHog's own account.

DataForSEO runs the prompt on the consumer surface, such as the ChatGPT app or Google's AI Mode, and returns the
answer with the sources it cites. Legal cleared these engines on three conditions, and the code holds each one:

- A request carries the prompt text, the fixed market from settings and the engine's fixed switches, and nothing
  else: no project, organization or person identifier, and no `tag`. `live_task` builds every request, and
  `test_dataforseo.py` pins its keys and values.
- Each engine is off by default, and only the projects in `AEO_DATAFORSEO_ENGINES_FLAG` see it
  (`engine_settings.py`). Without the flag, or with the engine off, nothing builds the engine, so no call is made.
- The settings, the answers and the prompt editor tell people that a third-party data provider answers for these
  engines, and that prompts should not hold personal data.

The engines use DataForSEO's live endpoints. A run checks each prompt on a worker thread and records it when every
engine has answered, and a standard-queue task can take up to 45 minutes, so polling the queue would hold a worker
that long per prompt. Live costs more per answer and answers within about two minutes, like the gateway engines.
"""

from __future__ import annotations

import re
import time
import threading
from collections.abc import Callable
from typing import Any

from django.conf import settings

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.egress.dataforseo.limiter import pace_seconds_dataforseo
from posthog.egress.dataforseo.transport import DataForSEOEgressBudgetExhausted, DataForSEOJSON, dataforseo_request
from posthog.egress.limiter.policies import Priority
from posthog.rate_budgets.limiter import get_rate_budget_limiter
from posthog.rate_budgets.policies import BudgetPolicy, register_policy

from products.aeo.backend.engines import (
    CHATGPT_APP,
    GEMINI_APP,
    GOOGLE_AI_MODE,
    GOOGLE_AI_OVERVIEW,
    PERPLEXITY_API,
    CitationCheck,
    ParsedAnswer,
    _dedupe_urls,
    _request_error,
    _SharedBackoff,
    _ThreadSessions,
)
from products.aeo.backend.facade.contracts import CheckMode

logger = structlog.get_logger(__name__)

EGRESS_SOURCE = "aeo"
LIVE_TIMEOUT_SECONDS: tuple[float, float] = (10.0, 150.0)

STATUS_OK = 20000
# 40101 is the search engine failing the request, which a retry usually gets past. DataForSEO bills no failed task.
RETRYABLE_STATUS_CODES = frozenset({40101, 40202, 40209, 50000, 50301, 50401})
# A 502 or 504 can come after a live task that ran and was billed, like a timeout, so neither is sent again.
RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 500, 503})
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 10
MAX_PACE_SECONDS = 60.0
MAX_ERROR_MESSAGE_LENGTH = 200

DATAFORSEO_BACKOFF = _SharedBackoff()

_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_BLANK_LINES = re.compile(r"\n{3,}")


TEAM_BUDGET_PREFIX = "aeo_dataforseo_team"


def _team_daily_policy(_key: str) -> BudgetPolicy:
    return BudgetPolicy(limits=((int(settings.AEO_DATAFORSEO_TEAM_DAILY_CALLS), 86400.0),), in_memory_divider=4)


# One project's DataForSEO spend per day, so a project that churns its prompts or runs a raised prompt limit cannot
# take the account's whole budget from the others.
register_policy(TEAM_BUDGET_PREFIX, _team_daily_policy)


def encode_keyword(prompt: str) -> str:
    """DataForSEO URL-decodes the keyword, so a literal `%` or `+` must be sent encoded or the prompt changes."""
    return prompt.replace("%", "%25").replace("+", "%2B")


def live_task(prompt: str, switches: dict[str, bool]) -> dict[str, DataForSEOJSON]:
    """The whole request for one prompt. Only the prompt, the market and the engine's fixed switches go out."""
    return {
        "keyword": encode_keyword(prompt),
        "location_code": settings.AEO_DATAFORSEO_LOCATION_CODE,
        "language_code": settings.AEO_DATAFORSEO_LANGUAGE_CODE,
        **switches,
    }


def answer_markdown(markdown: object) -> str:
    """The answer without its images. ChatGPT's answers embed image links hundreds of characters long, which carry no
    brand or citation and would only crowd out answer text under the storage cap."""
    if not isinstance(markdown, str):
        return ""
    return _BLANK_LINES.sub("\n\n", _MARKDOWN_IMAGE.sub("", markdown)).strip()


def source_urls(entries: object) -> list[str]:
    """The `url` of each entry of a DataForSEO list, in order."""
    if not isinstance(entries, list):
        return []
    return [str(entry["url"]) for entry in entries if isinstance(entry, dict) and entry.get("url")]


@frozen
class LiveResult:
    """One live call: its first result, or the reason there is none. `cost_usd` is what DataForSEO billed."""

    result: dict[str, Any] | None = None
    cost_usd: float | None = None
    error: str | None = None


@frozen
class _CallStatus:
    code: int | None
    message: str
    task: dict[str, Any]


def _status(body: dict[str, Any]) -> _CallStatus:
    """The status that decides the call: the envelope's when it failed as a whole, else the task's."""
    tasks = body.get("tasks")
    task = tasks[0] if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict) else {}
    source = body if body.get("status_code") != STATUS_OK else task
    return _CallStatus(code=source.get("status_code"), message=str(source.get("status_message") or ""), task=task)


def _cost(body: dict[str, Any], task: dict[str, Any]) -> float | None:
    for value in (task.get("cost"), body.get("cost")):
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    return None


def _pause_before_retry(attempt: int) -> None:
    DATAFORSEO_BACKOFF.pause(RETRY_BASE_SECONDS * 2**attempt)


def _wait_for_budget() -> None:
    pace = pace_seconds_dataforseo(Priority.BATCH)
    if pace > 0:
        time.sleep(min(pace, MAX_PACE_SECONDS))


def post_live(path: str, task: dict[str, DataForSEOJSON], sessions: _ThreadSessions, *, team_id: str) -> LiveResult:
    """Send one live task for a project and read DataForSEO's answer. Throttling and transient failures get a short
    bounded retry. `team_id` draws on the project's daily budget, and never reaches DataForSEO.

    A request that timed out is not retried: DataForSEO may have run and billed it."""
    if not get_rate_budget_limiter().consume_sync(f"{TEAM_BUDGET_PREFIX}:team:{team_id}"):
        return LiveResult(error="team_budget_exhausted: the project's daily DataForSEO budget is spent")
    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        DATAFORSEO_BACKOFF.wait()
        _wait_for_budget()
        try:
            response = dataforseo_request(
                "POST",
                path,
                login=settings.DATAFORSEO_LOGIN,
                password=settings.DATAFORSEO_PASSWORD,
                source=EGRESS_SOURCE,
                timeout=LIVE_TIMEOUT_SECONDS,
                priority=Priority.BATCH,
                json_body=[task],
                session=sessions.get(),
            )
        except DataForSEOEgressBudgetExhausted:
            if last:
                return LiveResult(error="egress_budget_exhausted: PostHog's DataForSEO budget is spent")
            _pause_before_retry(attempt)
            continue
        except requests.RequestException as e:
            return LiveResult(error=_request_error(e))
        if response.status_code in RETRYABLE_HTTP_STATUS_CODES and not last:
            _pause_before_retry(attempt)
            continue
        if not response.ok:
            return LiveResult(error=f"http_{response.status_code}")
        try:
            body = response.json()
        except ValueError:
            return LiveResult(error="invalid_response: the body is not JSON")
        if not isinstance(body, dict):
            return LiveResult(error="invalid_response: the body is not an object")
        status = _status(body)
        if status.code in RETRYABLE_STATUS_CODES and not last:
            logger.info("aeo_dataforseo_retry", status_code=status.code, attempt=attempt)
            _pause_before_retry(attempt)
            continue
        cost = _cost(body, status.task)
        if status.code != STATUS_OK:
            return LiveResult(
                cost_usd=cost, error=f"dataforseo_{status.code}: {status.message[:MAX_ERROR_MESSAGE_LENGTH]}"
            )
        results = status.task.get("result")
        first = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None
        return LiveResult(result=first, cost_usd=cost)
    raise AssertionError("unreachable: the last attempt returns")


@frozen
class DataForSEOEndpoint:
    """One DataForSEO surface as an engine.

    `switches` are fixed per engine, never derived from the project. `answer_required` fails a check whose result
    holds no answer, for surfaces that always answer; where a missing answer is a real outcome (Google shows no AI
    Overview for many searches), the check is recorded as an empty answer instead. An endpoint whose request is not
    the keyword shape passes `build_task`, and names the field that holds the prompt in `prompt_field`."""

    engine: str
    model: str
    path: str
    switches: dict[str, bool]
    max_keyword_chars: int
    parse: Callable[[dict[str, Any]], ParsedAnswer]
    build_task: Callable[[str], dict[str, DataForSEOJSON]] | None = None
    prompt_field: str = "keyword"
    answer_required: bool = True
    # Organic search bills five times for a keyword with a search operator such as `site:`.
    refuse_search_operators: bool = False


_SEARCH_OPERATOR = re.compile(
    r"\b(?:allinanchor|allintext|allintitle|allinurl|cache|define|definition|filetype|id|inanchor|info|intext|"
    r"intitle|inurl|link|site):",
    re.IGNORECASE,
)


class DataForSEOEngine:
    mode = CheckMode.WEB_SEARCH

    def __init__(self, endpoint: DataForSEOEndpoint) -> None:
        if not (settings.DATAFORSEO_LOGIN and settings.DATAFORSEO_PASSWORD):
            raise ValueError("DataForSEO is not configured (DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD)")
        self.name = endpoint.engine
        self.model = endpoint.model
        self._endpoint = endpoint
        self._sessions = _ThreadSessions(trust_env=True)
        self._revoked = threading.Event()

    def revoke(self) -> None:
        """The project's flag or setting turned the engine off during a run: make no more calls."""
        self._revoked.set()

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        # `trace_id` and `custom_properties` carry PostHog ids for the gateway's events. None of them may reach
        # DataForSEO: only the team id is read, for the project's daily budget, and the request never carries it.
        endpoint = self._endpoint
        team_id = custom_properties.get("team_id")
        if not team_id:
            return self._failed("no_team: a DataForSEO check needs the project it runs for")
        task = endpoint.build_task(prompt) if endpoint.build_task else live_task(prompt, endpoint.switches)
        keyword_chars = len(str(task[endpoint.prompt_field]))
        if keyword_chars > endpoint.max_keyword_chars:
            return self._failed(
                f"prompt_too_long: {keyword_chars} characters, this engine takes up to {endpoint.max_keyword_chars}"
            )
        if endpoint.refuse_search_operators and _SEARCH_OPERATOR.search(prompt):
            return self._failed("search_operator: this engine does not run prompts with search operators such as site:")
        if self._revoked.is_set():
            return self._failed("engine_turned_off: the engine was turned off during the run")
        live = post_live(endpoint.path, task, self._sessions, team_id=team_id)
        if live.error is not None:
            logger.warning("aeo_dataforseo_check_failed", engine=self.name, error=live.error)
            return self._failed(live.error, cost_usd=live.cost_usd)
        parsed = endpoint.parse(live.result or {})
        if endpoint.answer_required and not parsed.answer_text:
            return self._failed("no_answer: the result holds no answer", cost_usd=live.cost_usd)
        model = (live.result or {}).get("model") or (live.result or {}).get("model_name")
        return CitationCheck(
            engine=self.name,
            model=model if isinstance(model, str) and model else self.model,
            mode=self.mode,
            cited_urls=parsed.cited_urls,
            retrieved_urls=parsed.retrieved_urls,
            search_queries=parsed.search_queries,
            answer_text=parsed.answer_text,
            cost_usd=live.cost_usd,
        )

    def _failed(self, error: str, *, cost_usd: float | None = None) -> CitationCheck:
        return CitationCheck(engine=self.name, model=self.model, mode=self.mode, error=error, cost_usd=cost_usd)


def parse_llm_scraper(result: dict[str, Any]) -> ParsedAnswer:
    """An LLM Scraper result: `sources` are what the answer cites, `search_results` what the assistant read, and
    `fan_out_queries` the searches it ran. An answer can come back without any of them, even with web search forced,
    and Gemini's results carry no search results or searches at all."""
    queries = result.get("fan_out_queries")
    return ParsedAnswer(
        answer_text=answer_markdown(result.get("markdown")),
        cited_urls=_dedupe_urls(source_urls(result.get("sources"))),
        retrieved_urls=_dedupe_urls(source_urls(result.get("search_results"))),
        search_queries=[str(query) for query in queries if query] if isinstance(queries, list) else [],
    )


# Google marks the passage it highlights, sometimes inside a code span: "` [Highlight start] Braze [Highlight end] `".
_HIGHLIGHT_END_BEFORE_PUNCTUATION = re.compile(r"[ \t]*\[Highlight end\][ \t]*`?[ \t]*(?=[,.;:!?)])")
_HIGHLIGHT_MARKER = re.compile(r"`?[ \t]*\[Highlight (?:start|end)\][ \t]*`?")
_INNER_SPACES = re.compile(r"(?<=\S)[ \t]{2,}(?=\S)")
# Google hides some sources behind an opaque redirect, whose target only a fetch would reveal. Counting it would cite
# google.com in place of the page.
_GOOGLE_REDIRECT = re.compile(r"^https?://(?:www\.)?google\.[a-z.]+/(?:goto|url)\b")


def _without_highlights(text: str) -> str:
    text = _HIGHLIGHT_END_BEFORE_PUNCTUATION.sub("", text)
    return _INNER_SPACES.sub(" ", _HIGHLIGHT_MARKER.sub(" ", text))


def parse_ai_overview(result: dict[str, Any]) -> ParsedAnswer:
    """A Google SERP result's `ai_overview` items. Each element lists the pages it drew on in `references`, in
    reading order, and the item's own `references` add the ones that back the overview as a whole."""
    texts: list[str] = []
    cited: list[str] = []
    for item in result.get("items") or []:
        if not isinstance(item, dict) or item.get("type") != "ai_overview":
            continue
        texts.append(_without_highlights(answer_markdown(item.get("markdown"))))
        for element in item.get("items") or []:
            if isinstance(element, dict):
                cited.extend(source_urls(element.get("references")))
        cited.extend(source_urls(item.get("references")))
    return ParsedAnswer(
        answer_text="\n\n".join(text for text in texts if text),
        cited_urls=_dedupe_urls([url for url in cited if not _GOOGLE_REDIRECT.match(url)]),
    )


def perplexity_task(prompt: str) -> dict[str, DataForSEOJSON]:
    """LLM Responses takes the prompt as is, without the keyword encoding, and the market as a country code."""
    return {
        "user_prompt": prompt,
        "model_name": settings.AEO_PERPLEXITY_MODEL,
        "web_search_country_iso_code": settings.AEO_DATAFORSEO_COUNTRY_ISO_CODE,
    }


# Perplexity's numbered citation markers, "[1]" or "[2][5]", each the position of a page in its result list.
_CITATION_MARKER = re.compile(r"\[(\d{1,3})\](?!\()")


def _referenced_urls(text: str, results: list[str]) -> list[str]:
    """The results the answer's markers point at, in the order the answer first cites them. An answer without
    markers cites every result, the way it read them."""
    markers = [int(match.group(1)) for match in _CITATION_MARKER.finditer(text)]
    if not markers:
        return results
    return [results[number - 1] for number in markers if 0 < number <= len(results)]


def parse_llm_responses(result: dict[str, Any]) -> ParsedAnswer:
    """An LLM Responses result. Perplexity numbers its citations against `search_results`, so the pages the answer's
    markers point at are cited and the whole list is what it retrieved. The sections' `annotations` stand in for the
    list when a result has none."""
    texts: list[str] = []
    annotated: list[str] = []
    for item in result.get("items") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for section in item.get("sections") or []:
            if isinstance(section, dict) and section.get("type") == "text":
                texts.append(str(section.get("text") or ""))
                annotated.extend(source_urls(section.get("annotations")))
    text = "".join(texts).strip()
    results = source_urls(result.get("search_results")) or annotated
    queries = result.get("fan_out_queries")
    return ParsedAnswer(
        answer_text=text,
        cited_urls=_dedupe_urls(_referenced_urls(text, results)),
        retrieved_urls=_dedupe_urls(results),
        search_queries=[str(query) for query in queries if query] if isinstance(queries, list) else [],
    )


ENDPOINTS: dict[str, DataForSEOEndpoint] = {
    endpoint.engine: endpoint
    for endpoint in (
        DataForSEOEndpoint(
            engine=CHATGPT_APP,
            model="chatgpt",
            path="/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced",
            # Without it ChatGPT may answer from training data, and that answer cites nothing.
            switches={"force_web_search": True},
            max_keyword_chars=2000,
            parse=parse_llm_scraper,
        ),
        DataForSEOEndpoint(
            engine=GOOGLE_AI_MODE,
            model="google-ai-mode",
            path="/v3/serp/google/ai_mode/live/advanced",
            switches={},
            max_keyword_chars=700,
            parse=parse_ai_overview,
        ),
        DataForSEOEndpoint(
            engine=GEMINI_APP,
            model="gemini",
            path="/v3/ai_optimization/gemini/llm_scraper/live/advanced",
            switches={},
            max_keyword_chars=2000,
            parse=parse_llm_scraper,
        ),
        DataForSEOEndpoint(
            engine=GOOGLE_AI_OVERVIEW,
            model="google-ai-overview",
            path="/v3/serp/google/organic/live/advanced",
            # Without it the result holds only overviews Google served from its cache. DataForSEO refunds the
            # surcharge when the search shows no overview.
            switches={"load_async_ai_overview": True},
            max_keyword_chars=700,
            parse=parse_ai_overview,
            answer_required=False,
            refuse_search_operators=True,
        ),
        DataForSEOEndpoint(
            engine=PERPLEXITY_API,
            model="sonar",
            path="/v3/ai_optimization/perplexity/llm_responses/live",
            switches={},
            max_keyword_chars=500,
            parse=parse_llm_responses,
            build_task=perplexity_task,
            prompt_field="user_prompt",
        ),
    )
}


def build_engine(engine: str) -> DataForSEOEngine:
    return DataForSEOEngine(ENDPOINTS[engine])
