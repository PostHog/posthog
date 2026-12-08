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

import time
import hashlib
import threading
from collections.abc import Callable
from dataclasses import field
from typing import Any, Protocol, runtime_checkable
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
from products.aeo.backend.facade.contracts import AEO_DATAFORSEO_ENGINES_FLAG, ANSWER_SNIPPET_CHARS, CheckMode

logger = structlog.get_logger(__name__)

GATEWAY_TIMEOUT_SECONDS = 420  # web-search turns routinely take 10-60s, and multi-search answers several minutes
AI_VISIBILITY_AI_PRODUCT = "ai_visibility"
# Engine ids are stored on every check, so renaming one splits its history in two.
CLAUDE_WEB_SEARCH = "claude-web-search"
OPENAI_WEB_SEARCH = "openai-web-search"
OPENAI_NO_SEARCH = "openai-no-search"
GEMINI_NO_SEARCH = "gemini-no-search"
# Answered by DataForSEO from the assistant's consumer app or page (see dataforseo.py).
CHATGPT_APP = "chatgpt-app"
GOOGLE_AI_MODE = "google-ai-mode"
GEMINI_APP = "gemini-app"
GOOGLE_AI_OVERVIEW = "google-ai-overview"
# Perplexity's API answer through DataForSEO's LLM Responses, not the perplexity.ai page.
PERPLEXITY_API = "perplexity-api"

# Anthropic's server-side web search tool. The gateway passes server tool
# blocks through unchanged on the native /messages path.
ANTHROPIC_WEB_SEARCH_TOOL_TYPE = "web_search_20260209"
MAX_WEB_SEARCHES_PER_PROMPT = 3
# A cap bounds what an engine may write, not what it usually writes, so a higher cap costs more only on an
# answer that the lower cap would cut. A cut Claude answer that has not cited yet fails the check.
# Target: room for a 40,000-character answer, plus OpenAI's reasoning tokens.
CLAUDE_MAX_OUTPUT_TOKENS = 12000
# Reasoning models spend output budget on reasoning before emitting the annotated
# answer; too small a cap yields incomplete, citation-less responses that would
# otherwise read as "not cited".
OPENAI_MAX_OUTPUT_TOKENS = 12000

# Property-size guards so a single check event stays small.
MAX_URLS_PER_CHECK = 40
MAX_QUERIES_PER_CHECK = 10
MAX_ERROR_LENGTH = 500
# Sized to what the largest output cap above lets an engine write, so an answer is stored whole and the
# brand matching sees every brand it names. Postgres stores a long value out of line (TOAST), and no index
# includes this column.
MAX_ANSWER_TEXT_LENGTH = 60000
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
    # URLs the engine retrieved/saw but didn't necessarily cite (Anthropic only).
    retrieved_urls: list[str] = field(default_factory=list)
    # Search queries the model issued.
    search_queries: list[str] = field(default_factory=list)
    answer_text: str = ""
    # Engine-reported cost. The gateway engines leave it empty and report cost on their $ai_generation event,
    # which joins on trace_id.
    cost_usd: float | None = None
    billed_searches: int | None = None
    trace_id: str | None = None
    error: str | None = None


@frozen
class ParsedAnswer:
    """What one engine's raw response yields once parsed.

    Each engine fills only the fields its API exposes: the Responses API has no
    retrieved-result list.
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


@runtime_checkable
class RevocableEngine(Protocol):
    """An engine a run can turn off part way, when the project's flag or setting closes on it."""

    name: str

    def revoke(self) -> None: ...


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
ENGINE_TURNED_OFF = "engine_turned_off: the engine was turned off during the run"


class AICreditsExhausted(Exception):
    pass


def gateway_request_headers(
    gateway: AIGatewayConfig,
    *,
    trace_id: str,
    properties: dict[str, str],
    anthropic: bool = False,
    privacy_mode: bool = False,
) -> dict[str, str]:
    labels = ai_gateway_headers(
        ai_product=AI_VISIBILITY_AI_PRODUCT, trace_id=trace_id, properties=properties, privacy_mode=privacy_mode
    )
    headers = {"Authorization": f"Bearer {gateway.api_key}", **(labels or {})}
    if anthropic:
        headers["anthropic-version"] = "2023-06-01"
    return headers


def raise_for_gateway_status(response: requests.Response) -> None:
    if response.status_code == 402 and response.headers.get("X-PostHog-Denial", "").startswith(CREDIT_REFUSAL_DENIAL):
        raise AICreditsExhausted(response.headers["X-PostHog-Denial"])
    response.raise_for_status()


class EngineTurnedOff(Exception):
    """The run revoked the engine while a request waited to go out."""


def gateway_post_json(
    session: requests.Session,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = GATEWAY_TIMEOUT_SECONDS,
    *,
    turned_off: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """POST and decode JSON, retrying throttled and transient errors a bounded number of
    times; raises requests.RequestException once the attempts run out or on any other failure,
    and AICreditsExhausted when the gateway refuses the team for lack of AI credits. `turned_off` is read after every
    wait, before each request, and raises EngineTurnedOff once it is true."""
    for attempt in range(GATEWAY_MAX_ATTEMPTS):
        GATEWAY_BACKOFF.wait()
        if turned_off():
            raise EngineTurnedOff()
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
        "answer_snippet": answer_text[:ANSWER_SNIPPET_CHARS] if answer_text else None,
        "answer_truncated": len(answer_text or "") > ANSWER_SNIPPET_CHARS,
        "names_brand": None if check.error is not None else names_brand(answer_text, target_domains),
        "target_urls": _safe_values(target_urls),
        "target_best_position": target_position(check.cited_urls, target_domains),
        "top_cited_domains": _safe_values(top_domains(check.cited_urls)),
        "cost_usd": check.cost_usd,
        "billed_searches": check.billed_searches,
        "gateway_trace_id": check.trace_id,
    }


def _request_error(e: requests.RequestException) -> str:
    detail = ""
    if e.response is not None:
        detail = f" status={e.response.status_code} body={e.response.text[:200]}"
    return f"{type(e).__name__}:{detail or ' ' + str(e)[:200]}"


class ClaudeWebSearchEngine:
    """Claude with Anthropic's native web_search server tool, via the AI gateway."""

    name = CLAUDE_WEB_SEARCH
    mode = CheckMode.WEB_SEARCH
    # Gemini turns it on, so the gateway does not capture its prompts and answers.
    _privacy_mode = False

    def __init__(self, model: str | None = None) -> None:
        self.model = model or self._default_model()
        gateway = resolve_ai_gateway_config()
        if gateway is None:
            raise ValueError("AI gateway is not configured (AI_GATEWAY_URL / AI_GATEWAY_API_KEY)")
        self._gateway = gateway
        self._sessions = _gateway_sessions()

    def _default_model(self) -> str:
        return settings.AEO_ANTHROPIC_MODEL

    def _tools(self) -> list[dict[str, Any]]:
        return [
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

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": CLAUDE_MAX_OUTPUT_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }
        if tools := self._tools():
            payload["tools"] = tools
        headers = gateway_request_headers(
            self._gateway,
            trace_id=trace_id,
            properties=custom_properties,
            anthropic=True,
            privacy_mode=self._privacy_mode,
        )
        try:
            body = gateway_post_json(
                self._sessions.get(),
                self._gateway.url.rstrip("/") + "/messages",
                headers,
                payload,
                turned_off=self._turned_off,
            )
        except EngineTurnedOff:
            return self._check(trace_id, error=ENGINE_TURNED_OFF)
        except requests.RequestException as e:
            return self._check(trace_id, error=_request_error(e))
        parsed = parse_anthropic_citations(body)
        if (error := self._answer_error(body, parsed)) is not None:
            return self._check(trace_id, error=error)
        return _answered_check(self, trace_id, parsed)

    def _turned_off(self) -> bool:
        return False

    def _answer_error(self, body: dict[str, Any], parsed: ParsedAnswer) -> str | None:
        return anthropic_truncated_error(body, parsed.cited_urls)

    def _check(self, trace_id: str, *, error: str) -> CitationCheck:
        return CitationCheck(engine=self.name, model=self.model, mode=self.mode, trace_id=trace_id, error=error)


class GeminiNoSearchEngine(ClaudeWebSearchEngine):
    """Gemini through the gateway's Anthropic-format /messages path, which the gateway translates to Gemini's
    generateContent. It never searches: Google's search grounding terms forbid storing and analysing the results,
    so the gateway does not offer the tool."""

    name = GEMINI_NO_SEARCH
    mode = CheckMode.NO_SEARCH
    _privacy_mode = True

    def __init__(self, model: str | None = None) -> None:
        super().__init__(model)
        self._revoked = threading.Event()

    def revoke(self) -> None:
        """The project's flag or setting turned the engine off during a run: make no more calls."""
        self._revoked.set()

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        if self._revoked.is_set():
            return self._check(trace_id, error=ENGINE_TURNED_OFF)
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)

    def _turned_off(self) -> bool:
        return self._revoked.is_set()

    def _default_model(self) -> str:
        return settings.AEO_GEMINI_MODEL

    def _tools(self) -> list[dict[str, Any]]:
        return []

    def _answer_error(self, body: dict[str, Any], parsed: ParsedAnswer) -> str | None:
        # The request carries no tool, so a reply with search evidence is not a training-data answer and is not
        # stored as one. A reply cut at the token limit still holds an answer: no citation was ever coming.
        searches = (body.get("usage") or {}).get("server_tool_use") or {}
        if parsed.cited_urls or parsed.retrieved_urls or parsed.search_queries or searches.get("web_search_requests"):
            return "unexpected_search: the reply searched the web, which this engine never asks for"
        if not parsed.answer_text:
            return "no_answer: the reply holds no answer text"
        return None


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

    With `search=False` the request carries no tool, so the answer comes from training data alone. That variant
    is its own engine, `openai-no-search`, so its answers get their own column next to the others."""

    def __init__(self, model: str | None = None, *, search: bool = True) -> None:
        self.model = model or settings.AEO_OPENAI_MODEL
        self.mode = CheckMode.WEB_SEARCH if search else CheckMode.NO_SEARCH
        self.name = OPENAI_WEB_SEARCH if search else OPENAI_NO_SEARCH
        gateway = resolve_ai_gateway_config()
        if gateway is None:
            raise ValueError("AI gateway is not configured (AI_GATEWAY_URL / AI_GATEWAY_API_KEY)")
        self._gateway = gateway
        self._sessions = _gateway_sessions()

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": prompt,
            "max_output_tokens": OPENAI_MAX_OUTPUT_TOKENS,
        }
        if self.mode == CheckMode.WEB_SEARCH:
            payload["tools"] = [{"type": "web_search"}]
            # The same search budget as the Claude engine's max_uses, so the two engines' citation rates compare.
            payload["max_tool_calls"] = MAX_WEB_SEARCHES_PER_PROMPT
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
        return _answered_check(self, trace_id, parse_openai_responses_citations(body))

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
        )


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


@frozen
class EngineSpec:
    """An engine a project can run. `default_enabled` applies until someone changes the project's setting.

    `feature_flag` limits an engine to the projects the flag lets in: for any other project it is not listed and
    never runs."""

    engine: str
    mode: CheckMode
    default_enabled: bool
    build: Callable[[], CitationEngine]
    is_configured: Callable[[], bool]
    feature_flag: str | None = None
    # Shown wherever the engine is turned on or its answers are read, the UI and the API alike.
    notice: str | None = None


def _gateway_configured() -> bool:
    return resolve_ai_gateway_config() is not None


def dataforseo_configured() -> bool:
    return bool(settings.DATAFORSEO_LOGIN and settings.DATAFORSEO_PASSWORD)


DATAFORSEO_NOTICE = (
    "This engine sends the full text of each checked prompt to a third-party data provider, which answers it. "
    "Don't include personal data in prompts."
)


def _dataforseo_spec(engine: str) -> EngineSpec:
    """Each provider engine starts off, and only the projects its feature flag lets in can see it."""

    def build() -> CitationEngine:
        from products.aeo.backend.dataforseo import build_engine  # noqa: PLC0415 -- it builds on this module

        return build_engine(engine)

    return EngineSpec(
        engine=engine,
        mode=CheckMode.WEB_SEARCH,
        default_enabled=False,
        build=build,
        is_configured=dataforseo_configured,
        feature_flag=AEO_DATAFORSEO_ENGINES_FLAG,
        notice=DATAFORSEO_NOTICE,
    )


# Display order. OpenAI no-search starts off, and settings no longer offers it: a project runs it only while
# its saved setting turns it on.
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
    ),
    EngineSpec(
        engine=OPENAI_NO_SEARCH,
        mode=CheckMode.NO_SEARCH,
        default_enabled=False,
        build=lambda: OpenAIWebSearchEngine(search=False),
        is_configured=_gateway_configured,
    ),
    EngineSpec(
        engine=GEMINI_NO_SEARCH,
        mode=CheckMode.NO_SEARCH,
        default_enabled=False,
        build=GeminiNoSearchEngine,
        is_configured=_gateway_configured,
        feature_flag=AEO_DATAFORSEO_ENGINES_FLAG,
    ),
    _dataforseo_spec(CHATGPT_APP),
    _dataforseo_spec(GOOGLE_AI_MODE),
    _dataforseo_spec(GEMINI_APP),
    _dataforseo_spec(GOOGLE_AI_OVERVIEW),
    _dataforseo_spec(PERPLEXITY_API),
)
ENGINE_SPECS_BY_ID: dict[str, EngineSpec] = {spec.engine: spec for spec in ENGINE_SPECS}


def engine_notice(engine: str) -> str | None:
    spec = ENGINE_SPECS_BY_ID.get(engine)
    return spec.notice if spec else None


def available_engines() -> list[CitationEngine]:
    """The engines a project with default settings runs, among the ones this deployment can run."""
    return [
        spec.build()
        for spec in ENGINE_SPECS
        if spec.default_enabled and spec.is_configured() and spec.feature_flag is None
    ]
