"""
Read pages from a Notion workspace and render them as Markdown.

The customer creates an internal integration in Notion and shares pages with it.
Its token reads only those pages, so Notion's own sharing is the allowlist.
"""

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import requests

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.egress.notion.transport import NotionEgressBudgetExhausted, notion_request, notion_retry_after_seconds

NOTION_API_VERSION = "2026-03-11"
NOTION_PAGE_SIZE = 100

# Notion allows an average of three requests per second for each integration.
NOTION_MIN_REQUEST_INTERVAL_SECONDS = 1.0 / 3.0
NOTION_REQUEST_TIMEOUT_SECONDS = 30
NOTION_MAX_ATTEMPTS = 5
NOTION_MAX_BACKOFF_SECONDS = 60.0
# A shed means PostHog's own budget for the token is spent, not that Notion failed, so the client
# waits for capacity instead of spending an HTTP retry. The waits cover two budget windows, or stop
# at the deadline when it is nearer.
NOTION_BUDGET_WAIT_SECONDS = 5.0
NOTION_MAX_BUDGET_WAITS = 24
# Notion can ask for a wait of several minutes. A retry inside that window fails again,
# so the client waits the full time up to this bound, or stops when its deadline is nearer.
NOTION_MAX_RETRY_AFTER_SECONDS = 600.0
# The token check runs inside an API request, so it gets one short attempt and never sleeps.
NOTION_TOKEN_CHECK_TIMEOUT_SECONDS = 10
NOTION_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
NOTION_MAX_TITLE_CHARS = 512

# Bounds for one page, so a pathological page cannot use the whole sync.
NOTION_MAX_BLOCK_DEPTH = 6
NOTION_MAX_BLOCK_REQUESTS_PER_PAGE = 30

INVALID_TOKEN_MESSAGE = "Notion rejected this token. Create a new internal integration token in Notion, then try again."
MISSING_CAPABILITIES_MESSAGE = (
    "This Notion integration cannot read content. Give it the read content capability in Notion, then try again."
)
NOTION_UNAVAILABLE_MESSAGE = "PostHog could not reach Notion. Wait a few minutes, then try again."
NOTION_OUT_OF_TIME_MESSAGE = (
    "This Notion sync ran out of time before it read every page. Refresh this source to continue."
)

# These blocks are pages of their own, which the search lists separately.
_SEPARATE_PAGE_BLOCKS = frozenset({"child_page", "child_database"})
_LINK_BLOCKS = frozenset({"bookmark", "embed", "link_preview"})
_HEADING_PREFIXES = {"heading_1": "# ", "heading_2": "## ", "heading_3": "### "}


class NotionError(Exception):
    """A Notion request failed. The message is safe to show to the user."""


class NotionAuthError(NotionError):
    """Notion refused the token, so no later request with it can succeed."""


class NotionNotFoundError(NotionError):
    """The page or block is gone, or is no longer shared with the integration."""


class NotionPageTooLargeError(NotionError):
    """The page holds more text than one document may store."""


class NotionDeadlineError(NotionError):
    """The next request or wait would pass the client's deadline."""


@frozen
class NotionPage:
    id: str
    url: str
    title: str
    last_edited_time: str
    # The page's database properties as Markdown lines. Empty for a page outside a database.
    properties_text: str


def rich_text_to_markdown(rich_text: object) -> str:
    if not isinstance(rich_text, list):
        return ""
    parts: list[str] = []
    for item in rich_text:
        if not isinstance(item, dict):
            continue
        text = str(item.get("plain_text") or "")
        href = item.get("href")
        if text.strip() and isinstance(href, str) and href.startswith(("http://", "https://")):
            parts.append(f"[{text}]({href})")
        else:
            parts.append(text)
    return "".join(parts)


def _property_value(prop: dict[str, Any]) -> str:
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if value is None or value == "" or value == []:
        return ""
    if kind in ("title", "rich_text"):
        return rich_text_to_markdown(value)
    if kind in ("select", "status"):
        return str(value.get("name") or "") if isinstance(value, dict) else ""
    if kind == "multi_select":
        return ", ".join(str(option.get("name") or "") for option in value if isinstance(option, dict))
    if kind == "date":
        if not isinstance(value, dict):
            return ""
        start, end = value.get("start"), value.get("end")
        return f"{start} to {end}" if start and end else str(start or "")
    if kind == "checkbox":
        return "Yes" if value else "No"
    if kind in ("number", "url", "email", "phone_number", "created_time", "last_edited_time"):
        return str(value)
    if kind == "people":
        return ", ".join(str(person.get("name") or "") for person in value if isinstance(person, dict))
    if kind == "formula":
        inner = value.get(value.get("type")) if isinstance(value, dict) else None
        return "" if inner is None or isinstance(inner, dict) else str(inner)
    if kind == "unique_id":
        if not isinstance(value, dict) or value.get("number") is None:
            return ""
        prefix = value.get("prefix")
        return f"{prefix}-{value['number']}" if prefix else str(value["number"])
    return ""


def page_from_search_result(result: dict[str, Any]) -> NotionPage:
    title = ""
    lines: list[str] = []
    properties = result.get("properties")
    for name, prop in (properties if isinstance(properties, dict) else {}).items():
        if not isinstance(prop, dict):
            continue
        value = _property_value(prop).strip()
        if prop.get("type") == "title":
            title = value
        elif value:
            lines.append(f"{name}: {value}")
    return NotionPage(
        id=str(result["id"]),
        url=str(result.get("url") or ""),
        title=title[:NOTION_MAX_TITLE_CHARS],
        last_edited_time=str(result.get("last_edited_time") or ""),
        properties_text="\n".join(lines),
    )


def _block_line(block: dict[str, Any]) -> str:
    kind = block.get("type")
    payload = block.get(kind) if isinstance(kind, str) else None
    if not isinstance(kind, str) or not isinstance(payload, dict) or kind in _SEPARATE_PAGE_BLOCKS:
        return ""
    text = rich_text_to_markdown(payload.get("rich_text"))
    if kind in _HEADING_PREFIXES:
        return f"{_HEADING_PREFIXES[kind]}{text}" if text else ""
    if kind == "bulleted_list_item":
        return f"- {text}"
    if kind == "numbered_list_item":
        return f"1. {text}"
    if kind == "to_do":
        return f"- [{'x' if payload.get('checked') else ' '}] {text}"
    if kind == "quote":
        return f"> {text}" if text else ""
    if kind == "code":
        return f"```{payload.get('language') or ''}\n{text}\n```" if text else ""
    if kind == "equation":
        return str(payload.get("expression") or "")
    if kind == "table_row":
        cells = payload.get("cells")
        if not isinstance(cells, list):
            return ""
        return "| " + " | ".join(rich_text_to_markdown(cell) for cell in cells) + " |"
    if kind in _LINK_BLOCKS:
        caption = rich_text_to_markdown(payload.get("caption"))
        url = str(payload.get("url") or "")
        return f"{caption} {url}".strip()
    # File blocks carry signed URLs that expire, so only the caption is worth indexing.
    return text or rich_text_to_markdown(payload.get("caption"))


def render_blocks(blocks: list[dict[str, Any]], *, indent: str = "") -> str:
    """Render a block tree as Markdown. Each block holds its fetched children under `_children`."""
    lines: list[str] = []
    for block in blocks:
        line = _block_line(block)
        if line:
            lines.extend(f"{indent}{part}" for part in line.split("\n"))
        children = block.get("_children")
        if isinstance(children, list) and children:
            is_list_item = block.get("type") in ("bulleted_list_item", "numbered_list_item", "to_do")
            child_text = render_blocks(children, indent=f"{indent}  " if is_list_item else indent)
            if child_text:
                lines.append(child_text)
        if block.get("type") not in ("bulleted_list_item", "numbered_list_item", "to_do", "table_row"):
            lines.append("")
    return "\n".join(lines).strip("\n")


@frozen(frozen=False)
class _PageBudget:
    requests: int
    bytes: int


class NotionClient:
    def __init__(
        self,
        token: str,
        *,
        deadline: float | None = None,
        max_page_bytes: int = NOTION_MAX_RESPONSE_BYTES,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`deadline` is a `clock` time. The client raises `NotionDeadlineError` and does not work past it."""
        self._token = token
        self._session = requests.Session()
        self._deadline = deadline
        self._max_page_bytes = max_page_bytes
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None

    def check_token(self) -> str:
        """
        Return the name of the workspace or integration behind the token, or an empty string when Notion gives none.

        Raise `NotionAuthError` when Notion refuses the token. One attempt, so an API request can call it.
        """
        data, _size = self._request(
            "GET",
            "/v1/users/me",
            priority=Priority.NORMAL,
            token_check=True,
            max_attempts=1,
            timeout=NOTION_TOKEN_CHECK_TIMEOUT_SECONDS,
        )
        bot = data.get("bot")
        for name in ((bot.get("workspace_name") if isinstance(bot, dict) else None), data.get("name")):
            if isinstance(name, str) and name.strip():
                return name.strip()[:NOTION_MAX_TITLE_CHARS]
        return ""

    def iter_pages(self, *, limit: int) -> Iterator[NotionPage]:
        """Yield the pages shared with the integration, most recently edited first."""
        cursor: str | None = None
        yielded = 0
        while yielded < limit:
            body: dict[str, Any] = {
                "filter": {"property": "object", "value": "page"},
                "sort": {"timestamp": "last_edited_time", "direction": "descending"},
                "page_size": NOTION_PAGE_SIZE,
            }
            if cursor:
                body["start_cursor"] = cursor
            data, _size = self._request("POST", "/v1/search", priority=Priority.BATCH, json_body=body)
            for result in data.get("results") or []:
                if not isinstance(result, dict) or not result.get("id"):
                    continue
                if result.get("in_trash") or result.get("archived"):
                    continue
                yield page_from_search_result(result)
                yielded += 1
                if yielded >= limit:
                    return
            cursor = data.get("next_cursor")
            if not data.get("has_more") or not cursor:
                return

    def page_markdown(self, page_id: str) -> str:
        """Render a page. Raise `NotionPageTooLargeError` when its blocks pass the page byte limit."""
        budget = _PageBudget(requests=NOTION_MAX_BLOCK_REQUESTS_PER_PAGE, bytes=self._max_page_bytes)
        return render_blocks(self._children(page_id, depth=0, budget=budget))

    def _children(self, block_id: str, *, depth: int, budget: "_PageBudget") -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            if budget.requests <= 0:
                # A partial page would be stored as if it were whole, so the page is refused.
                raise NotionPageTooLargeError("This Notion page has too many blocks to index.")
            budget.requests -= 1
            params: dict[str, Any] = {"page_size": NOTION_PAGE_SIZE}
            if cursor:
                params["start_cursor"] = cursor
            data, size = self._request("GET", f"/v1/blocks/{block_id}/children", priority=Priority.BATCH, params=params)
            budget.bytes -= size
            if budget.bytes < 0:
                raise NotionPageTooLargeError("This Notion page is too large to index.")
            for block in data.get("results") or []:
                if not isinstance(block, dict):
                    continue
                blocks.append(block)
                can_expand = block.get("has_children") and block.get("type") not in _SEPARATE_PAGE_BLOCKS
                if can_expand and depth + 1 < NOTION_MAX_BLOCK_DEPTH:
                    try:
                        block["_children"] = self._children(str(block["id"]), depth=depth + 1, budget=budget)
                    except NotionNotFoundError:
                        # Notion refuses to expand some blocks, such as content synced from another page.
                        continue
            cursor = data.get("next_cursor")
            if not data.get("has_more") or not cursor:
                break
        return blocks

    def _wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self._deadline is not None and self._clock() + seconds > self._deadline:
            raise NotionDeadlineError(NOTION_OUT_OF_TIME_MESSAGE)
        self._sleep(seconds)

    def _pace(self) -> None:
        if self._last_request_at is not None:
            self._wait(NOTION_MIN_REQUEST_INTERVAL_SECONDS - (self._clock() - self._last_request_at))
        if self._deadline is not None and self._clock() > self._deadline:
            raise NotionDeadlineError(NOTION_OUT_OF_TIME_MESSAGE)
        self._last_request_at = self._clock()

    def _send_when_admitted(
        self,
        method: str,
        path: str,
        *,
        priority: Priority,
        token_check: bool,
        params: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
        timeout: float,
    ) -> requests.Response:
        for _ in range(NOTION_MAX_BUDGET_WAITS):
            try:
                return notion_request(
                    method,
                    path,
                    token=self._token,
                    notion_version=NOTION_API_VERSION,
                    source="business_knowledge",
                    priority=priority,
                    token_check=token_check,
                    params=params,
                    json_body=json_body,
                    timeout=timeout,
                    session=self._session,
                    stream=True,
                )
            except NotionEgressBudgetExhausted:
                # The token check runs inside an API request, so it fails rather than sleep.
                if token_check:
                    raise NotionError(NOTION_UNAVAILABLE_MESSAGE) from None
                self._wait(NOTION_BUDGET_WAIT_SECONDS)
        raise NotionError(NOTION_UNAVAILABLE_MESSAGE)

    def _request(
        self,
        method: str,
        path: str,
        *,
        priority: Priority,
        token_check: bool = False,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        max_attempts: int = NOTION_MAX_ATTEMPTS,
        timeout: float = NOTION_REQUEST_TIMEOUT_SECONDS,
    ) -> tuple[dict[str, Any], int]:
        """Return the JSON body and its size in bytes."""
        for attempt in range(1, max_attempts + 1):
            self._pace()
            try:
                response = self._send_when_admitted(
                    method,
                    path,
                    priority=priority,
                    token_check=token_check,
                    params=params,
                    json_body=json_body,
                    timeout=timeout,
                )
            except requests.exceptions.InvalidHeader:
                # The token cannot go in a header, so no retry can succeed.
                raise NotionAuthError(INVALID_TOKEN_MESSAGE) from None
            except requests.RequestException:
                if attempt == max_attempts:
                    raise NotionError(NOTION_UNAVAILABLE_MESSAGE) from None
                self._wait(min(2.0**attempt, NOTION_MAX_BACKOFF_SECONDS))
                continue

            with response:
                if response.status_code == 401:
                    raise NotionAuthError(INVALID_TOKEN_MESSAGE)
                if response.status_code == 403:
                    raise NotionAuthError(MISSING_CAPABILITIES_MESSAGE)
                if response.status_code in (400, 404):
                    raise NotionNotFoundError("Notion could not read this content.")
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == max_attempts:
                        raise NotionError(NOTION_UNAVAILABLE_MESSAGE)
                    self._wait(self._retry_wait(response, attempt))
                    continue
                if not response.ok:
                    raise NotionError(NOTION_UNAVAILABLE_MESSAGE)
                return self._read_json(response)
        raise NotionError(NOTION_UNAVAILABLE_MESSAGE)

    @staticmethod
    def _read_json(response: requests.Response) -> tuple[dict[str, Any], int]:
        # Read at most one byte past the limit, so an oversized body never reaches memory in full.
        raw = response.raw.read(NOTION_MAX_RESPONSE_BYTES + 1, decode_content=True)
        if len(raw) > NOTION_MAX_RESPONSE_BYTES:
            raise NotionPageTooLargeError("Notion sent a response that is too large to index.")
        try:
            data = json.loads(raw)
        except ValueError:
            raise NotionError(NOTION_UNAVAILABLE_MESSAGE) from None
        if not isinstance(data, dict):
            raise NotionError(NOTION_UNAVAILABLE_MESSAGE)
        return data, len(raw)

    @staticmethod
    def _retry_wait(response: requests.Response, attempt: int) -> float:
        retry_after = notion_retry_after_seconds(response)
        if retry_after is None:
            return min(2.0**attempt, NOTION_MAX_BACKOFF_SECONDS)
        return float(min(retry_after, NOTION_MAX_RETRY_AFTER_SECONDS))
