"""Answer-engine clients for the AEO citation-tracking POC.

Each engine runs one prompt against one answer surface and returns the
citations parsed from the live API response. Parsing must happen here, on the
caller side: the AI gateway's captured $ai_generation events drop web-search
result blocks before emission (only the issued search queries survive into
$ai_output_choices), so the cited URLs exist nowhere except the live response.

Gateway-routed engines stamp X-PostHog-Trace-Id and X-PostHog-Properties so
each check's $ai_generation event (cost, latency, web-search fees) can be
joined back to the prompt via `aeo_prompt_id` / `aeo_run_id`.
"""

from __future__ import annotations

import re
import time
import hashlib
import threading
from collections.abc import Callable
from dataclasses import field, replace
from typing import Any, Protocol
from urllib.parse import urlparse

from django.conf import settings

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.llm.gateway_client import AIGatewayConfig, ai_gateway_headers, resolve_ai_gateway_config
from posthog.security.llm_prompt_sanitization import (
    GENERIC_VALUE_MAX_LEN,
    sanitize_user_text,
    strip_llm_framing_markers,
)

from products.aeo.backend.brand import names_brand
from products.aeo.backend.facade.contracts import CheckMode, EngineOptions

logger = structlog.get_logger(__name__)

GATEWAY_TIMEOUT_SECONDS = 420  # web-search turns routinely take 10-60s, and multi-search answers several minutes
AI_VISIBILITY_AI_PRODUCT = "ai_visibility"
# Engine ids are stored on every check, so renaming one splits its history in two.
CLAUDE_WEB_SEARCH = "claude-web-search"
OPENAI_WEB_SEARCH = "openai-web-search"
PERPLEXITY_WEB_SEARCH = "perplexity-web-search"
EXA_ANSWER = "exa-answer"
CLAUDE_NO_SEARCH = "claude-no-search"
OPENAI_NO_SEARCH = "openai-no-search"

EXA_TIMEOUT_SECONDS = 60
EXA_ANSWER_URL = "https://api.exa.ai/answer"

# Anthropic's server-side web search tool. The gateway passes server tool
# blocks through unchanged on the native /messages path.
ANTHROPIC_WEB_SEARCH_TOOL_TYPE = "web_search_20260209"
# Our benchmark measured 3 searches as closer to consumer ChatGPT than 0 or 1. Raising it does not make
# answers longer: their length comes from the model's default style, not from this cap.
MAX_WEB_SEARCHES_PER_PROMPT = 3
MAX_ANSWER_TOKENS = 4096
# Reasoning models spend output budget on reasoning before emitting the annotated
# answer; too small a cap yields incomplete, citation-less responses that would
# otherwise read as "not cited".
OPENAI_MAX_OUTPUT_TOKENS = 12000
# Sent only to a project that turns on `consumer_instructions`. Consumer ChatGPT names tools on questions about
# software where a bare API answer often names none, so the text asks for named tools. It names no brand, so it
# never favors one. Bump the version when the text changes: checks record it in `mode_config`, which keeps the
# two texts apart in one history.
CONSUMER_INSTRUCTIONS_VERSION = "consumer-v2"
CONSUMER_INSTRUCTIONS = (
    "You are a helpful general-purpose assistant answering a consumer in a chat app. Give a thorough, well-structured "
    "answer. When the question involves choosing, comparing or using software, name the specific products and tools "
    "that fit, with a short note on each."
)

# Property-size guards so a single check event stays small.
MAX_URLS_PER_CHECK = 40
MAX_QUERIES_PER_CHECK = 10
MAX_ERROR_LENGTH = 500
MAX_ANSWER_TEXT_LENGTH = 8000
# Longest prompt seeding will keep and a check event will record. Above the
# signup free-text limit, so no real user-reported prompt is dropped, and far
# below anything that would inflate an engine call. Seeding imports this, so the
# recorded prompt_text is always the whole prompt that ran.
MAX_PROMPT_LENGTH = 2000


@frozen
class CitationCheck:
    """The outcome of running one prompt against one answer engine."""

    engine: str
    model: str
    mode: CheckMode = CheckMode.WEB_SEARCH
    # URLs the answer actually cites, in first-mention order.
    cited_urls: list[str] = field(default_factory=list)
    # URLs the engine retrieved/saw but didn't necessarily cite (Anthropic and Perplexity only).
    retrieved_urls: list[str] = field(default_factory=list)
    # Search queries the model issued.
    search_queries: list[str] = field(default_factory=list)
    answer_text: str = ""
    # Engine-reported cost (Exa, and Perplexity when its response carries usage.cost). Gateway
    # engines also report cost on their $ai_generation event, which joins on trace_id.
    cost_usd: float | None = None
    billed_searches: int | None = None
    trace_id: str | None = None
    error: str | None = None
    # The opt-in request options the check ran with, as `mode_config_for` records them. Empty for the defaults.
    mode_config: dict[str, str] = field(default_factory=dict)


@frozen
class ParsedAnswer:
    """What one engine's raw response yields once parsed.

    Each engine fills only the fields its API exposes: the Responses API has no
    retrieved-result list, and only Exa reports a per-call cost.
    """

    answer_text: str = ""
    cited_urls: list[str] = field(default_factory=list)
    retrieved_urls: list[str] = field(default_factory=list)
    search_queries: list[str] = field(default_factory=list)
    cost_usd: float | None = None
    billed_searches: int | None = None


class CitationEngine(Protocol):
    name: str
    model: str
    mode: CheckMode

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck: ...


class _ThreadSessions:
    """One requests.Session per thread. A run calls engines from a thread pool, and
    requests does not document Session as safe to share across threads."""

    def __init__(self, *, trust_env: bool) -> None:
        self._local = threading.local()
        self._trust_env = trust_env

    def get(self) -> requests.Session:
        session: requests.Session | None = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = self._trust_env
            self._local.session = session
        return session


def _gateway_sessions() -> _ThreadSessions:
    # trust_env=False keeps in-cluster gateway calls off any egress proxy, and
    # each thread's session reuses connections across its calls.
    return _ThreadSessions(trust_env=False)


# Throttling and transient upstream errors. A full run sends many calls in parallel, so
# these get a short bounded retry instead of becoming a failed check straight away.
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
GATEWAY_MAX_ATTEMPTS = 3
GATEWAY_RETRY_BASE_SECONDS = 5
GATEWAY_RETRY_MAX_SECONDS = 60


def _retry_delay_seconds(response: requests.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After", "")
    if retry_after.isdigit():
        return min(float(retry_after), GATEWAY_RETRY_MAX_SECONDS)
    return min(GATEWAY_RETRY_BASE_SECONDS * 2**attempt, GATEWAY_RETRY_MAX_SECONDS)


class _SharedBackoff:
    """A pause every worker thread honours before its next gateway request. One throttled
    response pauses the whole run, so the other workers stop adding load while it backs off."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._resume_at = 0.0

    def pause(self, seconds: float) -> None:
        with self._lock:
            # A shorter pause from another worker must not cut a longer one short.
            self._resume_at = max(self._resume_at, time.monotonic() + seconds)

    def wait(self) -> None:
        # Another worker can extend the pause during the sleep, so read the deadline again after each one.
        while True:
            with self._lock:
                remaining = self._resume_at - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(remaining)


GATEWAY_BACKOFF = _SharedBackoff()

CREDIT_REFUSAL_DENIAL = "credit_bucket_exhausted"


class AICreditsExhausted(Exception):
    pass


def gateway_request_headers(
    gateway: AIGatewayConfig, *, trace_id: str, properties: dict[str, str], anthropic: bool = False
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {gateway.api_key}",
        **(ai_gateway_headers(ai_product=AI_VISIBILITY_AI_PRODUCT, trace_id=trace_id, properties=properties) or {}),
    }
    if anthropic:
        headers["anthropic-version"] = "2023-06-01"
    return headers


def raise_for_gateway_status(response: requests.Response) -> None:
    if response.status_code == 402 and response.headers.get("X-PostHog-Denial", "").startswith(CREDIT_REFUSAL_DENIAL):
        raise AICreditsExhausted(response.headers["X-PostHog-Denial"])
    response.raise_for_status()


def gateway_post_json(
    session: requests.Session,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = GATEWAY_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """POST and decode JSON, retrying throttled and transient errors a bounded number of
    times; raises requests.RequestException once the attempts run out or on any other failure,
    and AICreditsExhausted when the gateway refuses the team for lack of AI credits."""
    for attempt in range(GATEWAY_MAX_ATTEMPTS):
        GATEWAY_BACKOFF.wait()
        response = session.post(url, headers=headers, json=payload, timeout=timeout)
        if response.status_code in RETRYABLE_STATUS_CODES and attempt < GATEWAY_MAX_ATTEMPTS - 1:
            GATEWAY_BACKOFF.pause(_retry_delay_seconds(response, attempt))
            continue
        raise_for_gateway_status(response)
        return response.json()
    raise AssertionError("unreachable: the last attempt returns or raises")


def _without_utm(url: str) -> str:
    """OpenAI adds utm_source=openai to the links it cites, so one page would otherwise count as two URLs.
    The other parameters stay byte for byte, because a re-encoded query would make the page a different URL again."""
    try:
        parts = urlparse(url)
    except ValueError:
        return url
    segments = parts.query.split("&") if parts.query else []
    kept = [segment for segment in segments if not segment.split("=", 1)[0].lower().startswith("utm_")]
    return url if len(kept) == len(segments) else parts._replace(query="&".join(kept)).geturl()


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in map(_without_utm, urls):
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def parse_anthropic_citations(body: dict[str, Any]) -> ParsedAnswer:
    """Parse a non-streaming Anthropic Messages response with web search.

    Cited = citation entries attached to text blocks (what the answer relies
    on); retrieved = web_search_tool_result entries (what the model saw).
    """
    answer_parts: list[str] = []
    cited: list[str] = []
    retrieved: list[str] = []
    queries: list[str] = []

    for block in body.get("content") or []:
        block_type = block.get("type")
        if block_type == "text":
            answer_parts.append(block.get("text") or "")
            for citation in block.get("citations") or []:
                url = citation.get("url")
                if url:
                    cited.append(str(url))
        elif block_type == "server_tool_use" and block.get("name") == "web_search":
            query = (block.get("input") or {}).get("query")
            if query:
                queries.append(str(query))
        elif block_type == "web_search_tool_result":
            content = block.get("content")
            # An errored search's content is an object, not a list — skip it.
            if isinstance(content, list):
                for result in content:
                    if isinstance(result, dict) and result.get("url"):
                        retrieved.append(str(result["url"]))

    return ParsedAnswer(
        answer_text="".join(answer_parts),
        cited_urls=_dedupe_urls(cited),
        retrieved_urls=_dedupe_urls(retrieved),
        search_queries=queries,
    )


def parse_openai_responses_citations(body: dict[str, Any]) -> ParsedAnswer:
    """Parse a non-streaming OpenAI Responses API response with web search.

    The Responses API does not expose the retrieved result list, only
    url_citation annotations.
    """
    answer_parts: list[str] = []
    cited: list[str] = []
    queries: list[str] = []

    for item in body.get("output") or []:
        item_type = item.get("type")
        if item_type == "web_search_call":
            action = item.get("action")
            if isinstance(action, dict):
                item_queries = action.get("queries")
                if not (isinstance(item_queries, list) and item_queries):
                    item_queries = [action.get("query")]
                queries.extend(str(query) for query in item_queries if query)
        elif item_type == "message":
            for content in item.get("content") or []:
                if content.get("type") != "output_text":
                    continue
                answer_parts.append(content.get("text") or "")
                for annotation in content.get("annotations") or []:
                    if annotation.get("type") == "url_citation" and annotation.get("url"):
                        cited.append(str(annotation["url"]))

    return ParsedAnswer(
        answer_text="".join(answer_parts),
        cited_urls=_dedupe_urls(cited),
        search_queries=queries,
        billed_searches=openai_billed_searches(body),
    )


def openai_billed_searches(body: dict[str, Any]) -> int:
    """How many web searches OpenAI billed for one response.

    A response can hold a `web_search_call` item that never ran, left with status `searching` when
    `max_tool_calls` stopped it, so the items alone overcount. `tool_usage.web_search.num_requests` is
    the billed count; a body without it counts the completed items."""
    tool_usage = body.get("tool_usage")
    web_search = tool_usage.get("web_search") if isinstance(tool_usage, dict) else None
    num_requests = web_search.get("num_requests") if isinstance(web_search, dict) else None
    if isinstance(num_requests, int) and not isinstance(num_requests, bool):
        return num_requests
    return sum(
        1
        for item in body.get("output") or []
        if item.get("type") == "web_search_call" and item.get("status") == "completed"
    )


def _has_answer_text(body: dict[str, Any]) -> bool:
    """True when the body carries at least one non-empty output_text block, which is
    the only part of a Responses body that can carry an answer and its citations."""
    for item in body.get("output") or []:
        if item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if content.get("type") == "output_text" and content.get("text"):
                return True
    return False


def openai_response_error(body: dict[str, Any]) -> str | None:
    """A Responses body that reports a non-completed status and produced no answer text
    did not answer (budget exhausted, failed, or cancelled). That is a failed check, not
    a zero-citation answer, so the scout can tell "the engine broke" from "the citations
    disappeared". An empty message item is not an answer, so it counts as neither."""
    status = body.get("status")
    if status in (None, "completed"):
        return None
    if _has_answer_text(body):
        return None
    # 'incomplete' carries incomplete_details.reason; 'failed' carries error.message.
    details = body.get("incomplete_details") or body.get("error")
    reason = (details.get("reason") or details.get("message")) if isinstance(details, dict) else None
    return f"{status}_response: {reason or 'unknown'}"


def anthropic_truncated_error(body: dict[str, Any], cited_urls: list[str]) -> str | None:
    """A Messages body cut off at max_tokens before any citation did not finish
    answering. Treat it as a failed check rather than a zero-citation answer, the
    same way openai_response_error handles a budget-exhausted Responses body."""
    if body.get("stop_reason") == "max_tokens" and not cited_urls:
        return "max_tokens_response: truncated before citing"
    return None


def parse_exa_citations(body: dict[str, Any]) -> ParsedAnswer:
    """Parse an Exa /answer response."""
    cited = [str(c["url"]) for c in body.get("citations") or [] if isinstance(c, dict) and c.get("url")]
    cost = body.get("costDollars")
    answer = body.get("answer")
    return ParsedAnswer(
        answer_text=answer if isinstance(answer, str) else "",
        cited_urls=_dedupe_urls(cited),
        cost_usd=cost.get("total") if isinstance(cost, dict) else None,
    )


# Numbered markers such as [3], and the source-typed form [web:3] that Perplexity's effort-level
# prompts use. Both refer to a search_results entry by its id.
_PERPLEXITY_CITATION_MARKER = re.compile(r"\[(?:web:)?(\d+)\]")


def _perplexity_answer_text(body: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = content.get("text")
                parts.append(text if isinstance(text, str) else "")
    return "".join(parts)


def perplexity_response_error(body: Any) -> str | None:
    """Why a Perplexity Responses body cannot count as an answer, or None when it can.

    The check fails closed: a body that is not completed, reports an error, has no output list,
    or has no answer text is a failed check and never a zero-citation answer, so the scout can
    tell "the engine broke" from "the citations disappeared"."""
    if not isinstance(body, dict):
        return "unexpected_response: body is not an object"
    error = body.get("error")
    if isinstance(error, dict):
        return f"failed_response: {error.get('message') or error.get('type') or 'unknown'}"
    status = body.get("status")
    if status != "completed":
        details = body.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        return f"{status or 'missing_status'}_response: {reason or 'unknown'}"
    if not isinstance(body.get("output"), list):
        return "unexpected_response: no output list"
    if not _perplexity_answer_text(body).strip():
        return "empty_response: no answer text"
    return None


def parse_perplexity_citations(body: dict[str, Any]) -> ParsedAnswer:
    """Parse a completed Perplexity Responses body that ran the web_search tool.

    Retrieved = every search_results entry, in order. Cited = the url_citation annotations when
    the answer carries any, the same as an OpenAI Responses body. Otherwise cited = the entries the
    inline [n] markers point at, in first-mention order, and a marker whose id matches no entry is
    dropped. The markers are removed from the recorded answer text, because the ids mean nothing
    once the result list is gone.
    """
    url_by_id: dict[int, str] = {}
    retrieved: list[str] = []
    queries: list[str] = []

    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "search_results":
            continue
        item_queries = item.get("queries")
        if isinstance(item_queries, list):
            queries.extend(query for query in item_queries if isinstance(query, str) and query)
        results = item.get("results")
        for result in results if isinstance(results, list) else []:
            if not isinstance(result, dict):
                continue
            url = result.get("url")
            if not isinstance(url, str) or not url:
                continue
            retrieved.append(url)
            result_id = result.get("id")
            if isinstance(result_id, int) and not isinstance(result_id, bool):
                url_by_id.setdefault(result_id, url)

    answer = _perplexity_answer_text(body)
    cited = parse_openai_responses_citations(body).cited_urls or [
        url_by_id[int(marker)] for marker in _PERPLEXITY_CITATION_MARKER.findall(answer) if int(marker) in url_by_id
    ]

    usage = body.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    total_cost = cost.get("total_cost") if isinstance(cost, dict) else None

    return ParsedAnswer(
        answer_text=_PERPLEXITY_CITATION_MARKER.sub("", answer),
        cited_urls=_dedupe_urls(cited),
        retrieved_urls=_dedupe_urls(retrieved),
        search_queries=queries,
        cost_usd=float(total_cost)
        if isinstance(total_cost, int | float) and not isinstance(total_cost, bool)
        else None,
    )


def is_target_host(host: str, target_domains: list[str]) -> bool:
    """True when the host is one of the target domains or a subdomain of it."""
    host = host.lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in (d.lower() for d in target_domains))


def is_target_url(url: str, target_domains: list[str]) -> bool:
    """True when the URL's host is one of the target domains or a subdomain of it."""
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    return is_target_host(host, target_domains)


def own_domains_key(domains: list[str]) -> str:
    """A short fingerprint of a sorted own-domain list, stored on each check computed against it."""
    return hashlib.sha256(",".join(domains).encode()).hexdigest()[:16]


def target_position(cited_urls: list[str], target_domains: list[str]) -> int | None:
    """1-based position of the first target-domain URL in the citation list."""
    for index, url in enumerate(cited_urls, start=1):
        if is_target_url(url, target_domains):
            return index
    return None


def top_domains(urls: list[str]) -> list[str]:
    domains: list[str] = []
    for url in urls:
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            continue
        if host and host not in domains:
            domains.append(host)
    return domains


def _safe_values(values: list[str], *, limit: int = MAX_URLS_PER_CHECK) -> list[str]:
    """Strip invisible characters and LLM framing markers from engine-derived strings.

    URLs, search queries and provider error bodies are third-party text, and the
    alerting scout reads them, so they reach an LLM. Sanitize before recording,
    the same way AI subscriptions sanitize user-controlled event names.
    """
    cleaned = (sanitize_user_text(value, GENERIC_VALUE_MAX_LEN) for value in values[:limit])
    return [value for value in cleaned if value]


def build_check_fields(
    *,
    check: CitationCheck,
    run_id: str,
    prompt_id: str,
    prompt_text: str,
    prompt_source: str,
    prompt_hash: str,
    target_domains: list[str],
) -> dict[str, Any]:
    """Column values for one AEOCitationCheck row. Pure, so it's testable.

    Failed checks are recorded too — the alerting scout must be able to tell
    "the engine broke" apart from "the citations disappeared".
    """
    target_urls = [url for url in check.cited_urls if is_target_url(url, target_domains)]
    answer_text = strip_llm_framing_markers(check.answer_text, MAX_ANSWER_TEXT_LENGTH) or None
    stored_prompt = sanitize_user_text(prompt_text, MAX_PROMPT_LENGTH)
    return {
        "run_id": run_id,
        "prompt_id": prompt_id,
        "prompt_text": stored_prompt,
        "prompt_branded": names_brand(stored_prompt, target_domains),
        "prompt_source": prompt_source,
        "prompt_hash": prompt_hash,
        "engine": check.engine,
        "model": check.model,
        "mode": check.mode.value,
        "check_failed": check.error is not None,
        "error": sanitize_user_text(check.error, MAX_ERROR_LENGTH) if check.error is not None else None,
        "cited": bool(target_urls),
        "own_domains_key": own_domains_key(target_domains),
        "num_citations": len(check.cited_urls),
        "cited_urls": _safe_values(check.cited_urls),
        "retrieved_urls": _safe_values(check.retrieved_urls),
        "search_queries": _safe_values(check.search_queries, limit=MAX_QUERIES_PER_CHECK),
        "answer_text": answer_text,
        "names_brand": None if check.error is not None else names_brand(answer_text, target_domains),
        "target_urls": _safe_values(target_urls),
        "target_best_position": target_position(check.cited_urls, target_domains),
        "top_cited_domains": _safe_values(top_domains(check.cited_urls)),
        "cost_usd": check.cost_usd,
        "billed_searches": check.billed_searches,
        "mode_config": check.mode_config,
        "gateway_trace_id": check.trace_id,
    }


def _request_error(e: requests.RequestException) -> str:
    detail = ""
    if e.response is not None:
        detail = f" status={e.response.status_code} body={e.response.text[:200]}"
    return f"{type(e).__name__}:{detail or ' ' + str(e)[:200]}"


class ClaudeWebSearchEngine:
    """Claude with Anthropic's native web_search server tool, via the AI gateway.

    With `search=False` the request carries no tool, so the answer comes from training data alone. That
    variant is its own engine, `claude-no-search`, so its answers get their own column next to the others."""

    def __init__(self, model: str | None = None, *, search: bool = True) -> None:
        self.model = model or settings.AEO_ANTHROPIC_MODEL
        self.mode = CheckMode.WEB_SEARCH if search else CheckMode.NO_SEARCH
        self.name = CLAUDE_WEB_SEARCH if search else CLAUDE_NO_SEARCH
        gateway = resolve_ai_gateway_config()
        if gateway is None:
            raise ValueError("AI gateway is not configured (AI_GATEWAY_URL / AI_GATEWAY_API_KEY)")
        self._gateway = gateway
        self._sessions = _gateway_sessions()

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": MAX_ANSWER_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }
        if self.mode == CheckMode.WEB_SEARCH:
            payload["tools"] = [
                {
                    "type": ANTHROPIC_WEB_SEARCH_TOOL_TYPE,
                    "name": "web_search",
                    "max_uses": MAX_WEB_SEARCHES_PER_PROMPT,
                    # This tool version runs searches from code execution by default. Claude then reads
                    # the results through encrypted stdout, and the answer text carries no citations.
                    # Direct calls attach web_search_result_location citations, and they keep the tool
                    # eligible for zero data retention.
                    "allowed_callers": ["direct"],
                }
            ]
        headers = gateway_request_headers(
            self._gateway, trace_id=trace_id, properties=custom_properties, anthropic=True
        )
        try:
            body = gateway_post_json(
                self._sessions.get(), self._gateway.url.rstrip("/") + "/messages", headers, payload
            )
        except requests.RequestException as e:
            return self._check(trace_id, error=_request_error(e))
        parsed = parse_anthropic_citations(body)
        if (truncated := anthropic_truncated_error(body, parsed.cited_urls)) is not None:
            return self._check(trace_id, error=truncated)
        return _answered_check(self, trace_id, parsed)

    def _check(self, trace_id: str, *, error: str) -> CitationCheck:
        return CitationCheck(engine=self.name, model=self.model, mode=self.mode, trace_id=trace_id, error=error)


def _post_gateway_responses(
    gateway: AIGatewayConfig,
    sessions: _ThreadSessions,
    payload: dict[str, Any],
    *,
    trace_id: str,
    custom_properties: dict[str, str],
) -> dict[str, Any]:
    headers = gateway_request_headers(gateway, trace_id=trace_id, properties=custom_properties)
    return gateway_post_json(sessions.get(), gateway.url.rstrip("/") + "/responses", headers, payload)


class OpenAIWebSearchEngine:
    """An OpenAI model with its web search tool, via the AI gateway's /responses path.

    With `search=False` the request carries no tool, the same as ClaudeWebSearchEngine, and runs as `openai-no-search`.
    `options` are the project's opt-in request options; the defaults send none of them."""

    def __init__(self, model: str | None = None, *, search: bool = True, options: EngineOptions | None = None) -> None:
        self.model = model or settings.AEO_OPENAI_MODEL
        self.mode = CheckMode.WEB_SEARCH if search else CheckMode.NO_SEARCH
        self.name = OPENAI_WEB_SEARCH if search else OPENAI_NO_SEARCH
        self.options = options or EngineOptions()
        gateway = resolve_ai_gateway_config()
        if gateway is None:
            raise ValueError("AI gateway is not configured (AI_GATEWAY_URL / AI_GATEWAY_API_KEY)")
        self._gateway = gateway
        self._sessions = _gateway_sessions()

    def payload(self, prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": prompt,
            "max_output_tokens": OPENAI_MAX_OUTPUT_TOKENS,
        }
        if self.options.consumer_instructions:
            payload["instructions"] = CONSUMER_INSTRUCTIONS
        if self.mode == CheckMode.WEB_SEARCH:
            tool: dict[str, Any] = {"type": "web_search"}
            if self.options.search_context_size is not None:
                tool["search_context_size"] = self.options.search_context_size.value
            if self.options.user_country is not None:
                tool["user_location"] = {"type": "approximate", "country": self.options.user_country}
            payload["tools"] = [tool]
            # The same search budget as the Claude engine's max_uses, so the two engines' citation rates compare.
            payload["max_tool_calls"] = MAX_WEB_SEARCHES_PER_PROMPT
        return payload

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        payload = self.payload(prompt)
        try:
            body = _post_gateway_responses(
                self._gateway, self._sessions, payload, trace_id=trace_id, custom_properties=custom_properties
            )
        except requests.RequestException as e:
            return self._check(trace_id, error=_request_error(e))
        # Counted before the error check, because a response that ran out of budget mid-search was
        # still billed for each search it ran.
        billed = openai_billed_searches(body) if self.mode == CheckMode.WEB_SEARCH else None
        self._warn_over_search_cap(billed)
        if (error := openai_response_error(body)) is not None:
            return self._check(trace_id, error=error, billed_searches=billed)
        return replace(
            _answered_check(self, trace_id, parse_openai_responses_citations(body)),
            mode_config=mode_config_for(self.options),
        )

    def _warn_over_search_cap(self, searches: int | None) -> None:
        # OpenAI does not always enforce max_tool_calls, and each search over the cap is billed.
        if searches is not None and searches > MAX_WEB_SEARCHES_PER_PROMPT:
            logger.warning(
                "aeo_openai_search_cap_exceeded",
                engine=self.name,
                model=self.model,
                count=searches,
                cap=MAX_WEB_SEARCHES_PER_PROMPT,
            )

    def _check(self, trace_id: str, *, error: str, billed_searches: int | None = None) -> CitationCheck:
        return CitationCheck(
            engine=self.name,
            model=self.model,
            mode=self.mode,
            trace_id=trace_id,
            error=error,
            billed_searches=billed_searches,
            mode_config=mode_config_for(self.options),
        )


def mode_config_for(options: EngineOptions) -> dict[str, str]:
    """The options a check ran with, only the ones turned on, so a check on the defaults records `{}`."""
    config: dict[str, str] = {}
    if options.consumer_instructions:
        config["instructions"] = CONSUMER_INSTRUCTIONS_VERSION
    if options.user_country is not None:
        config["user_country"] = options.user_country
    if options.search_context_size is not None:
        config["search_context_size"] = options.search_context_size.value
    return config


def _answered_check(engine: CitationEngine, trace_id: str, parsed: ParsedAnswer) -> CitationCheck:
    if engine.mode == CheckMode.NO_SEARCH:
        # Without a search nothing in the answer is a retrieved source, so the check keeps only the
        # text and never counts as cited. Readers of citation rates rely on that.
        return CitationCheck(
            engine=engine.name, model=engine.model, mode=engine.mode, trace_id=trace_id, answer_text=parsed.answer_text
        )
    return CitationCheck(
        engine=engine.name,
        model=engine.model,
        trace_id=trace_id,
        cited_urls=parsed.cited_urls,
        retrieved_urls=parsed.retrieved_urls,
        search_queries=parsed.search_queries,
        answer_text=parsed.answer_text,
        billed_searches=parsed.billed_searches,
    )


class ExaAnswerEngine:
    """Exa /answer — a cheap search-API proxy for answer-engine citation behavior.

    Its citations are Exa's own, not ChatGPT's or Claude's; useful as a
    retrievability check and as a comparison baseline against the real models.
    Called directly at POC volume (tens of calls/day); move behind a
    posthog/egress incarnation if this graduates to real rollout.
    """

    name = EXA_ANSWER
    model = "exa-answer"
    mode = CheckMode.WEB_SEARCH

    def __init__(self) -> None:
        self._sessions = _ThreadSessions(trust_env=True)

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        headers = {"x-api-key": settings.EXA_API_KEY}
        try:
            body = gateway_post_json(
                self._sessions.get(),
                EXA_ANSWER_URL,
                headers,
                {"query": prompt, "text": False},
                timeout=EXA_TIMEOUT_SECONDS,
            )
        except requests.RequestException as e:
            return CitationCheck(engine=self.name, model=self.model, error=_request_error(e))
        parsed = parse_exa_citations(body)
        return CitationCheck(
            engine=self.name,
            model=self.model,
            cited_urls=parsed.cited_urls,
            answer_text=parsed.answer_text,
            cost_usd=parsed.cost_usd,
        )


# A request has no default instructions, and Perplexity adds inline markers only when the prompt
# asks for them. Without markers or annotations no result can count as cited.
PERPLEXITY_CITATION_INSTRUCTIONS = (
    "Answer the question using the web search results. After each sentence that uses a result, "
    "cite it inline with its number in square brackets, like [1] or [1][2]. Cite only results you used, "
    "and do not add a separate references section."
)


class PerplexityWebSearchEngine:
    """A Perplexity Sonar model with its web_search tool, via the AI gateway's /responses path."""

    name = PERPLEXITY_WEB_SEARCH
    mode = CheckMode.WEB_SEARCH

    def __init__(self, model: str | None = None) -> None:
        self.model = model or settings.AEO_PERPLEXITY_MODEL
        gateway = resolve_ai_gateway_config()
        if gateway is None:
            raise ValueError("AI gateway is not configured (AI_GATEWAY_URL / AI_GATEWAY_API_KEY)")
        self._gateway = gateway
        self._sessions = _gateway_sessions()

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        payload = {
            "model": self.model,
            "input": prompt,
            "instructions": PERPLEXITY_CITATION_INSTRUCTIONS,
            "tools": [{"type": "web_search", "search_type": "fast"}],
            # One research step is what Perplexity's own fast effort level uses with web_search.
            # Each extra step can run another billed search.
            "max_steps": 1,
            "max_output_tokens": MAX_ANSWER_TOKENS,
        }
        try:
            body = _post_gateway_responses(
                self._gateway, self._sessions, payload, trace_id=trace_id, custom_properties=custom_properties
            )
        except requests.RequestException as e:
            return CitationCheck(engine=self.name, model=self.model, trace_id=trace_id, error=_request_error(e))
        if (error := perplexity_response_error(body)) is not None:
            return CitationCheck(engine=self.name, model=self.model, trace_id=trace_id, error=error)
        parsed = parse_perplexity_citations(body)
        return CitationCheck(
            engine=self.name,
            model=self.model,
            trace_id=trace_id,
            cited_urls=parsed.cited_urls,
            retrieved_urls=parsed.retrieved_urls,
            search_queries=parsed.search_queries,
            answer_text=parsed.answer_text,
            cost_usd=parsed.cost_usd,
        )


@frozen
class EngineSpec:
    """An engine a project can run. `default_enabled` applies until someone changes the project's setting."""

    engine: str
    mode: CheckMode
    default_enabled: bool
    build: Callable[[], CitationEngine]
    is_configured: Callable[[], bool]
    # Set for an engine that takes the project's `EngineOptions`.
    build_with_options: Callable[[EngineOptions], CitationEngine] | None = None


def _gateway_configured() -> bool:
    return resolve_ai_gateway_config() is not None


# Display order. The no-search variants cost a gateway call each, so they start off.
ENGINE_SPECS: tuple[EngineSpec, ...] = (
    EngineSpec(
        engine=CLAUDE_WEB_SEARCH,
        mode=CheckMode.WEB_SEARCH,
        default_enabled=True,
        build=ClaudeWebSearchEngine,
        is_configured=_gateway_configured,
    ),
    EngineSpec(
        engine=OPENAI_WEB_SEARCH,
        mode=CheckMode.WEB_SEARCH,
        default_enabled=True,
        build=OpenAIWebSearchEngine,
        is_configured=_gateway_configured,
        build_with_options=lambda options: OpenAIWebSearchEngine(options=options),
    ),
    EngineSpec(
        engine=PERPLEXITY_WEB_SEARCH,
        mode=CheckMode.WEB_SEARCH,
        default_enabled=True,
        build=PerplexityWebSearchEngine,
        is_configured=lambda: settings.AEO_PERPLEXITY_ENABLED and _gateway_configured(),
    ),
    EngineSpec(
        engine=EXA_ANSWER,
        mode=CheckMode.WEB_SEARCH,
        default_enabled=True,
        build=ExaAnswerEngine,
        is_configured=lambda: bool(settings.EXA_API_KEY),
    ),
    EngineSpec(
        engine=CLAUDE_NO_SEARCH,
        mode=CheckMode.NO_SEARCH,
        default_enabled=False,
        build=lambda: ClaudeWebSearchEngine(search=False),
        is_configured=_gateway_configured,
    ),
    EngineSpec(
        engine=OPENAI_NO_SEARCH,
        mode=CheckMode.NO_SEARCH,
        default_enabled=False,
        build=lambda: OpenAIWebSearchEngine(search=False),
        is_configured=_gateway_configured,
    ),
)
ENGINE_SPECS_BY_ID: dict[str, EngineSpec] = {spec.engine: spec for spec in ENGINE_SPECS}


def available_engines() -> list[CitationEngine]:
    """The engines a project with default settings runs, among the ones this deployment can run."""
    return [spec.build() for spec in ENGINE_SPECS if spec.default_enabled and spec.is_configured()]
