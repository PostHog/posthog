"""Answer engines backed by DataForSEO, on PostHog's own account.

DataForSEO runs the prompt on the consumer surface, such as the ChatGPT app or Google's AI Mode, and returns the
answer with the sources it cites. The code holds these engines to these rules:

- A request carries the prompt text, the fixed market from settings and the engine's fixed switches, and nothing
  else: no project, organization or person identifier, and no `tag`. `live_task` builds every request, and
  `test_dataforseo.py` pins its keys and values.
- Each engine is off by default, and only the projects its `EngineSpec.feature_flag` lets in see it
  (`engine_settings.py`). For any other project, or with the engine off, nothing builds the engine, so no call is
  made.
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
from urllib.parse import urlparse

from django.conf import settings

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.egress.dataforseo.limiter import pace_seconds_dataforseo
from posthog.egress.dataforseo.transport import (
    DataForSEOEgressBudgetExhausted,
    DataForSEOJSON,
    DataForSEOProjectBudgetExhausted,
    dataforseo_request,
)
from posthog.egress.limiter.policies import Priority
from posthog.security.llm_prompt_sanitization import sanitize_user_text

from products.aeo.backend.engines import (
    CHATGPT_APP,
    GEMINI_APP,
    GOOGLE_AI_MODE,
    GOOGLE_AI_OVERVIEW,
    MAX_ANSWER_TEXT_LENGTH,
    PERPLEXITY_API,
    CitationCheck,
    ParsedAnswer,
    _dedupe_urls,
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
# Only a 429 says the task was not accepted. Any 5xx can come after a live task that ran and was billed, like a
# timeout, so none is sent again.
RETRYABLE_HTTP_STATUS_CODES = frozenset({429})
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 10
MAX_PACE_SECONDS = 60.0
# The width of the check row's model column, because the model name comes from the provider, not from us.
MAX_MODEL_LENGTH = 128

DATAFORSEO_BACKOFF = _SharedBackoff()

# Bounded so a marker without its closing bracket costs a fixed scan, not a scan to the end of the answer.
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]\n]{0,1000}\]\([^)\s]{0,4000}\)")
_BLANK_LINES = re.compile(r"\n{3,}")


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
    # Twice the storage cap, so an answer whose images are dropped still fills the cap.
    return _BLANK_LINES.sub("\n\n", _MARKDOWN_IMAGE.sub("", markdown[: 2 * MAX_ANSWER_TEXT_LENGTH])).strip()


def _web_link(url: str) -> bool:
    """An http(s) link whose host is the one a browser opens. A backslash or user info in the authority can make the
    parsed host differ from the browser's, which would credit the wrong site."""
    if not url.lower().startswith(("https://", "http://")) or "\\" in url:
        return False
    try:
        parsed = urlparse(url)
        return bool(parsed.hostname) and parsed.username is None and parsed.password is None
    except ValueError:
        return False


def source_urls(entries: object) -> list[str]:
    """The `url` of each entry of a DataForSEO list, in order. Only web links count, because reports open them."""
    if not isinstance(entries, list):
        return []
    urls = (str(entry["url"]) for entry in entries if isinstance(entry, dict) and entry.get("url"))
    return [url for url in urls if _web_link(url)]


@frozen
class LiveResult:
    """One live call: its first result, or the reason there is none. `cost_usd` is what DataForSEO billed."""

    result: dict[str, Any] | None = None
    cost_usd: float | None = None
    error: str | None = None


@frozen
class _CallStatus:
    code: int | None
    task: dict[str, Any]


def _status(body: dict[str, Any]) -> _CallStatus:
    """The status that decides the call: the envelope's when it failed as a whole, else the task's. A status that is
    not a number reads as None, which no retry or success rule matches."""
    tasks = body.get("tasks")
    task = tasks[0] if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict) else {}
    source = body if body.get("status_code") != STATUS_OK else task
    code = source.get("status_code")
    return _CallStatus(
        code=code if isinstance(code, int) and not isinstance(code, bool) else None,
        task=task,
    )


def _cost(body: dict[str, Any], task: dict[str, Any]) -> float | None:
    for value in (task.get("cost"), body.get("cost")):
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    return None


def _pause_before_retry(attempt: int) -> None:
    DATAFORSEO_BACKOFF.pause(RETRY_BASE_SECONDS * 2**attempt)


EGRESS_BUDGET_SPENT = "egress_budget_exhausted: PostHog's DataForSEO budget is spent"
TEAM_BUDGET_SPENT = "team_budget_exhausted: the project's daily DataForSEO budget is spent"
TURNED_OFF = "engine_turned_off: the engine was turned off during the run"


def post_live(
    path: str,
    task: dict[str, DataForSEOJSON],
    sessions: _ThreadSessions,
    *,
    team_id: str,
    turned_off: Callable[[], bool] = lambda: False,
) -> LiveResult:
    """Send one live task for a project and read DataForSEO's answer. Throttling and transient failures get a short
    bounded retry. `team_id` draws on the project's daily budget, and never reaches DataForSEO.

    Every request draws on the project's daily share of the account in the egress domain, a retry included, so
    the project cap and the account cap are one budget. `turned_off` is read after every wait and before every request, so an
    engine revoked during a wait sends nothing more. When the shared budget frees only past `MAX_PACE_SECONDS`, the
    call gives up at once rather than hold a worker. A request that timed out is not retried: DataForSEO may have
    run and billed it."""
    for attempt in range(MAX_ATTEMPTS):
        last = attempt == MAX_ATTEMPTS - 1
        DATAFORSEO_BACKOFF.wait()
        pace = pace_seconds_dataforseo(Priority.BATCH)
        if pace > MAX_PACE_SECONDS:
            return LiveResult(error=EGRESS_BUDGET_SPENT)
        if pace > 0:
            time.sleep(pace)
        if turned_off():
            return LiveResult(error=TURNED_OFF)
        try:
            response = dataforseo_request(
                "POST",
                path,
                login=settings.DATAFORSEO_LOGIN,
                password=settings.DATAFORSEO_PASSWORD,
                source=EGRESS_SOURCE,
                timeout=LIVE_TIMEOUT_SECONDS,
                priority=Priority.BATCH,
                project_id=team_id,
                json_body=[task],
                session=sessions.get(),
            )
        except DataForSEOProjectBudgetExhausted:
            return LiveResult(error=TEAM_BUDGET_SPENT)
        except DataForSEOEgressBudgetExhausted:
            if last:
                return LiveResult(error=EGRESS_BUDGET_SPENT)
            # PostHog's own budget shed the call, not the provider, so only this worker waits.
            time.sleep(RETRY_BASE_SECONDS * 2**attempt)
            continue
        except requests.RequestException as e:
            # The exception class alone, because the exception text can carry the response body.
            return LiveResult(error=type(e).__name__)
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
            # The code alone: the provider's message can quote the request, which holds the project's prompt.
            return LiveResult(cost_usd=cost, error=f"dataforseo_{status.code}")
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


# An operator with its operand attached, such as `site:example.com`. Prose such as "Link: see below" has a space
# after the colon and is not an operator, but the `allin` operators take the words after a space as their operand.
_SEARCH_OPERATOR = re.compile(
    r"\b(?:allinanchor|allinpostauthor|allintext|allintitle|allinurl):|"
    r"\b(?:after|around|before|blogurl|cache|daterange|define|definition|ext|filetype|id|inanchor|info|inpostauthor|"
    r"inposttitle|intext|intitle|inurl|link|loc|location|map|movie|related|site|source|stocks|weather):(?=\S)",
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
        # Set once the project's daily share is spent, so the rest of the run stops drawing on the shared account.
        self._project_spent = threading.Event()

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
        if self._project_spent.is_set():
            return self._failed(TEAM_BUDGET_SPENT)
        live = post_live(endpoint.path, task, self._sessions, team_id=team_id, turned_off=self._revoked.is_set)
        if live.error == TEAM_BUDGET_SPENT:
            self._project_spent.set()
        if live.error is not None:
            logger.warning("aeo_dataforseo_check_failed", engine=self.name, error=live.error)
            return self._failed(live.error, cost_usd=live.cost_usd)
        if not endpoint.answer_required and not isinstance((live.result or {}).get("items"), list):
            # An absent answer counts only on a whole search result, or a broken reply would read as "no overview".
            return self._failed("no_result: the result holds no search results", cost_usd=live.cost_usd)
        try:
            parsed = endpoint.parse(live.result or {})
        except Exception:
            # A reply in a shape the parser does not expect fails this check alone, and keeps its cost, so the
            # other engines' answers for the prompt are still recorded.
            logger.warning("aeo_dataforseo_result_unreadable", engine=self.name)
            return self._failed("invalid_result: the result is not in the expected shape", cost_usd=live.cost_usd)
        if endpoint.answer_required and not parsed.answer_text:
            return self._failed("no_answer: the result holds no answer", cost_usd=live.cost_usd)
        model = (live.result or {}).get("model") or (live.result or {}).get("model_name")
        return CitationCheck(
            engine=self.name,
            model=(sanitize_user_text(model, MAX_MODEL_LENGTH) if isinstance(model, str) else "") or self.model,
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
# The markers are found as literals and the padding around each is trimmed piece by piece, so a long run of spaces
# costs one pass.
_HIGHLIGHT_MARKER = re.compile(r"\[Highlight (?:start|end)\]")
_MARKER_PADDING = " \t`"
_CLOSING_PUNCTUATION = ",.;:!?)"
_INNER_SPACES = re.compile(r"(?<=\S)[ \t]{2,}(?=\S)")
# Google hides some sources behind an opaque redirect, whose target only a fetch would reveal. Counting it would cite
# google.com in place of the page.
_GOOGLE_HOST = re.compile(r"google\.(?:com|[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})")
_GOOGLE_REDIRECT_PATHS = frozenset({"/url", "/goto"})


def _is_cited_page(url: str) -> bool:
    """False for a Google redirect, and for a link that does not parse, which recording the check would trip on."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").removeprefix("www.")
    except ValueError:
        return False
    return not (_GOOGLE_HOST.fullmatch(host) and parsed.path.lower() in _GOOGLE_REDIRECT_PATHS)


def _without_highlights(text: str) -> str:
    pieces = _HIGHLIGHT_MARKER.split(text)
    last = len(pieces) - 1
    trimmed = [piece.lstrip(_MARKER_PADDING) if index else piece for index, piece in enumerate(pieces)]
    trimmed = [piece.rstrip(_MARKER_PADDING) if index < last else piece for index, piece in enumerate(trimmed)]
    joined = trimmed[0]
    parts = [joined]
    for piece in trimmed[1:]:
        parts.append("" if not piece or piece[0] in _CLOSING_PUNCTUATION else " ")
        parts.append(piece)
    return _INNER_SPACES.sub(" ", "".join(parts))


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


# A Google result can list any number of references. Only the first ones in reading order are kept, so the domain
# rollup and storage work on a bounded list.
MAX_OVERVIEW_CITED_URLS = 50


def parse_ai_overview(result: dict[str, Any]) -> ParsedAnswer:
    """A Google SERP result's `ai_overview` items. Each element lists the pages it drew on in `references`, in
    reading order, and the item's own `references` add the ones that back the overview as a whole."""
    texts: list[str] = []
    cited: list[str] = []
    for item in _list(result.get("items")):
        if not isinstance(item, dict) or item.get("type") != "ai_overview":
            continue
        texts.append(_without_highlights(answer_markdown(item.get("markdown"))))
        for element in _list(item.get("items")):
            if not isinstance(element, dict):
                continue
            cited.extend(source_urls(element.get("references")))
            # An expanded element splits into components, each with references of its own.
            for component in _list(element.get("components")):
                if isinstance(component, dict):
                    cited.extend(source_urls(component.get("references")))
        cited.extend(source_urls(item.get("references")))
    return ParsedAnswer(
        answer_text="\n\n".join(text for text in texts if text),
        cited_urls=_dedupe_urls([url for url in cited if _is_cited_page(url)])[:MAX_OVERVIEW_CITED_URLS],
    )


# The one model the engine runs, Perplexity's cheapest search model. Its price per answer is known, and the project's
# budget counts answers, so a pricier model would let the same budget spend more. The provider does not pass
# Perplexity's search context size, so it runs at the default.
PERPLEXITY_MODEL = "sonar"


def perplexity_task(prompt: str) -> dict[str, DataForSEOJSON]:
    """LLM Responses takes the prompt as is, without the keyword encoding, and the market as a country code."""
    return {
        "user_prompt": prompt,
        "model_name": PERPLEXITY_MODEL,
        "web_search_country_iso_code": settings.AEO_DATAFORSEO_COUNTRY_ISO_CODE,
    }


# Perplexity's numbered citation markers, "[1]" or "[2][5]", each the position of a page in its result list. A
# bracketed number before "(" is a Markdown link, and before ":" a reference definition, so neither is a marker.
_CITATION_MARKER = re.compile(r"\[(\d{1,3})\](?![(:])")


def _positional_urls(entries: object) -> list[str | None]:
    """The web link of each entry, with None where an entry has none, so a marker still finds its own position."""
    if not isinstance(entries, list):
        return []
    return [next(iter(source_urls([entry])), None) for entry in entries]


def _referenced_urls(text: str, results: list[str | None]) -> list[str]:
    """The results the answer's markers point at, in the order the answer first cites them. An answer without
    markers cites nothing: the results are what it read, not what it cited."""
    referenced = (
        results[number - 1]
        for number in (int(match.group(1)) for match in _CITATION_MARKER.finditer(text))
        if 0 < number <= len(results)
    )
    return [url for url in referenced if url]


def parse_llm_responses(result: dict[str, Any]) -> ParsedAnswer:
    """An LLM Responses result. Perplexity numbers its citations against `search_results`, so the pages the answer's
    markers point at are cited and the whole list is what it retrieved. Without `search_results` nothing says which
    number belongs to which page, so the sections' `annotations` count as cited in the order given, and no marker
    is read."""
    texts: list[str] = []
    annotated: list[str] = []
    for item in _list(result.get("items")):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for section in _list(item.get("sections")):
            if isinstance(section, dict) and section.get("type") == "text":
                texts.append(str(section.get("text") or ""))
                annotated.extend(source_urls(section.get("annotations")))
    text = "".join(texts).strip()
    numbered = _positional_urls(result.get("search_results"))
    retrieved = [url for url in numbered if url] or annotated
    queries = result.get("fan_out_queries")
    return ParsedAnswer(
        answer_text=text,
        cited_urls=_dedupe_urls(_referenced_urls(text, numbered) if numbered else annotated),
        retrieved_urls=_dedupe_urls(retrieved),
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
            # The provider does not say whether AI Mode bills the search operator surcharge, so refuse them here too.
            refuse_search_operators=True,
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
