"""
Read pages from a Notion workspace and render them as Markdown.

The customer creates an internal integration in Notion and shares pages with it.
Its token reads only those pages, so Notion's own sharing is the allowlist.
"""

import time
from collections.abc import Callable, Iterator
from typing import Any

import requests

from posthog.dataclasses import frozen

NOTION_API_URL = "https://api.notion.com"
NOTION_API_VERSION = "2026-03-11"
NOTION_PAGE_SIZE = 100

# Notion allows an average of three requests per second for each integration.
NOTION_MIN_REQUEST_INTERVAL_SECONDS = 1.0 / 3.0
NOTION_REQUEST_TIMEOUT_SECONDS = 30
NOTION_MAX_ATTEMPTS = 5
NOTION_MAX_RETRY_WAIT_SECONDS = 60.0

# Bounds for one page, so a pathological page cannot use the whole sync.
NOTION_MAX_BLOCK_DEPTH = 6
NOTION_MAX_BLOCK_REQUESTS_PER_PAGE = 30

INVALID_TOKEN_MESSAGE = "Notion rejected this token. Create a new internal integration token in Notion, then try again."
MISSING_CAPABILITIES_MESSAGE = (
    "This Notion integration cannot read content. Give it the read content capability in Notion, then try again."
)
NOTION_UNAVAILABLE_MESSAGE = "PostHog could not reach Notion. Wait a few minutes, then try again."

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
        title=title,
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


class NotionClient:
    def __init__(
        self,
        token: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_API_VERSION,
                "Content-Type": "application/json",
            }
        )
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None

    def check_token(self) -> None:
        """Raise `NotionAuthError` when Notion refuses the token."""
        self._request("GET", "/v1/users/me")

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
            data = self._request("POST", "/v1/search", json_body=body)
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
        budget = [NOTION_MAX_BLOCK_REQUESTS_PER_PAGE]
        return render_blocks(self._children(page_id, depth=0, budget=budget))

    def _children(self, block_id: str, *, depth: int, budget: list[int]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        cursor: str | None = None
        while budget[0] > 0:
            budget[0] -= 1
            params: dict[str, Any] = {"page_size": NOTION_PAGE_SIZE}
            if cursor:
                params["start_cursor"] = cursor
            data = self._request("GET", f"/v1/blocks/{block_id}/children", params=params)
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

    def _pace(self) -> None:
        if self._last_request_at is not None:
            wait = NOTION_MIN_REQUEST_INTERVAL_SECONDS - (self._clock() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._clock()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for attempt in range(1, NOTION_MAX_ATTEMPTS + 1):
            self._pace()
            try:
                response = self._session.request(
                    method,
                    f"{NOTION_API_URL}{path}",
                    json=json_body,
                    params=params,
                    timeout=NOTION_REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException:
                if attempt == NOTION_MAX_ATTEMPTS:
                    raise NotionError(NOTION_UNAVAILABLE_MESSAGE) from None
                self._sleep(min(2.0**attempt, NOTION_MAX_RETRY_WAIT_SECONDS))
                continue

            if response.status_code == 401:
                raise NotionAuthError(INVALID_TOKEN_MESSAGE)
            if response.status_code == 403:
                raise NotionAuthError(MISSING_CAPABILITIES_MESSAGE)
            if response.status_code in (400, 404):
                raise NotionNotFoundError("Notion could not read this content.")
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == NOTION_MAX_ATTEMPTS:
                    raise NotionError(NOTION_UNAVAILABLE_MESSAGE)
                self._sleep(self._retry_wait(response, attempt))
                continue
            try:
                data = response.json()
            except ValueError:
                raise NotionError(NOTION_UNAVAILABLE_MESSAGE) from None
            if not response.ok or not isinstance(data, dict):
                raise NotionError(NOTION_UNAVAILABLE_MESSAGE)
            return data
        raise NotionError(NOTION_UNAVAILABLE_MESSAGE)

    @staticmethod
    def _retry_wait(response: requests.Response, attempt: int) -> float:
        try:
            retry_after = float(response.headers.get("Retry-After") or "")
        except ValueError:
            retry_after = 2.0**attempt
        return max(0.0, min(retry_after, NOTION_MAX_RETRY_WAIT_SECONDS))
