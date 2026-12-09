"""The Slack threads the work focus agent reports on, read before the run with the person's own Slack token.

Behind `slack-daily-focus-agent-light` the run mounts no Slack MCP. The server searches Slack with the user token of
the person's account link, so the reads cover what the person can see, and the threads go into the agent's prompt.
The token never enters the sandbox. Slack counts every search against the person and against their workspace, so the
queries are few and fixed, and the agent cannot ask for more.
"""

import re
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import structlog
from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.egress.slack.client import SlackWebClient

from products.slack_app.backend.services.slack_auth import SLACK_AUTH_FAILURE_CODES
from products.slack_app.backend.services.slack_user_info import normalize_slack_response
from products.slack_app.backend.services.slack_user_oauth import LinkedUserToken

logger = structlog.get_logger(__name__)

SlackUnavailable = Literal["rate_limited", "not_authorized", "other"]

_PRIVATE_SEARCH_SCOPE = "search:read.private"
_SEARCH_METHOD = "assistant.search.context"
_PAGE_SIZE = 20
# Slack counts every page against small limits for the person and for the workspace, so a run makes 6 searches at most.
_THREAD_PAGES = 2
_NEWS_PAGES = 2
# The person's own posts in this window name the channels they work in.
_ACTIVE_CHANNEL_DAYS = 14
# Each channel adds a filter to one query, and Slack refuses a query that is too long without a stated limit.
_MAX_NEWS_CHANNELS = 8
_MAX_THREADS = 40
_MAX_THREAD_MESSAGES = 30
_MAX_TEXT_CHARS = 1500
_MAX_PROMPT_CHARS = 60_000
# A run waits once for a short rate limit. A longer wait, or one for each search, would use the time the agent needs
# before the activity ends.
_MAX_RETRY_AFTER_SECONDS = 30

_NOT_AUTHORIZED = SLACK_AUTH_FAILURE_CODES | {"missing_scope", "not_allowed_token_type", "access_denied"}
# Channels only. The work focus never reports on a direct message, so a hit from one is dropped even if Slack sends it.
CHANNEL_ID = re.compile(r"[CG][A-Z0-9]+")
USER_ID = re.compile(r"[UW][A-Z0-9_]+")
_TS = re.compile(r"\d+\.\d+")


class SlackReadFailed(Exception):
    def __init__(self, reason: SlackUnavailable) -> None:
        super().__init__(reason)
        self.reason: SlackUnavailable = reason


@frozen
class ThreadMessage:
    at: datetime
    user_id: str | None
    text: str
    is_app: bool = False


@frozen
class SlackThread:
    channel_id: str
    channel_name: str | None
    permalink: str
    messages: tuple[ThreadMessage, ...]


@frozen
class _ThreadKey:
    channel_id: str
    thread_ts: str


@frozen(frozen=False)
class _ThreadDraft:
    channel_name: str | None
    permalink: str
    with_person: bool
    messages: dict[str, ThreadMessage] = field(default_factory=dict)


def fetch_threads(
    token: LinkedUserToken, *, slack_user_id: str, workspace_id: str, since: datetime
) -> list[SlackThread]:
    """The channel threads that moved since `since`: first the ones the person is in or is named in, then the rest of
    the channels they post in. Raises `SlackReadFailed` when Slack refuses a search and leaves no thread to show."""
    search = _Search(
        SlackWebClient(
            token=token.access_token, source="slack_daily_focus", app_id="posthog", workspace_id=workspace_id
        ),
        channel_types="public_channel,private_channel" if _PRIVATE_SEARCH_SCOPE in token.scopes else "public_channel",
    )
    person = f"<@{slack_user_id}>"
    in_threads = search.hits(f"with:{person} is:thread", after=since, pages=_THREAD_PAGES)
    mentions = search.hits(person, after=since, pages=1)
    try:
        news = _news(search, person, mentions, since)
    except SlackReadFailed:
        # The news is extra. A refused news search must not discard the threads that ask the person something.
        if not in_threads and not mentions:
            raise
        news = []

    drafts: dict[_ThreadKey, _ThreadDraft] = {}
    _add_hits(drafts, [*in_threads, *mentions], with_person=True)
    _add_hits(drafts, news, with_person=False)
    threads = [
        (
            draft.with_person,
            SlackThread(
                channel_id=key.channel_id,
                channel_name=draft.channel_name,
                permalink=draft.permalink,
                messages=tuple(sorted(draft.messages.values(), key=lambda message: message.at))[-_MAX_THREAD_MESSAGES:],
            ),
        )
        for key, draft in drafts.items()
    ]
    # The person's threads first and the newest first, so a cut drops old news before anything that asks the person.
    threads.sort(key=lambda entry: (entry[0], entry[1].messages[-1].at), reverse=True)
    return [thread for _, thread in threads[:_MAX_THREADS]]


def threads_text(threads: Sequence[SlackThread], zone: ZoneInfo) -> str:
    """The threads as the prompt shows them, in order, up to the prompt's budget."""
    blocks: list[str] = []
    used = 0
    for thread in threads:
        block = _thread_block(thread, zone)
        if used + len(block) > _MAX_PROMPT_CHARS:
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks)


def _thread_block(thread: SlackThread, zone: ZoneInfo) -> str:
    where = f"#{thread.channel_name} (channel {thread.channel_id})" if thread.channel_name else thread.channel_id
    lines = [f"Thread in {where}: {thread.permalink}"]
    for message in thread.messages:
        author = f"<@{message.user_id}>" if message.user_id else "Someone"
        if message.is_app:
            author += " (app)"
        # One line for each message, so the text of a message cannot pass for the next message in the thread.
        text = " ".join(message.text.split())[:_MAX_TEXT_CHARS]
        lines.append(f"[{message.at.astimezone(zone):%a %H:%M}] {author}: {text}")
    return "\n".join(lines)


def _news(search: "_Search", person: str, mentions: list[dict[str, Any]], since: datetime) -> list[dict[str, Any]]:
    own_posts = search.hits(f"from:{person}", after=since - timedelta(days=_ACTIVE_CHANNEL_DAYS), pages=1)
    channels = _news_channels(mentions, own_posts)
    if not channels:
        return []
    return search.hits(" ".join(f"in:<#{channel_id}>" for channel_id in channels), after=since, pages=_NEWS_PAGES)


def _news_channels(mentions: Iterable[dict[str, Any]], own_posts: Iterable[dict[str, Any]]) -> list[str]:
    # A mention's channel comes first, so the search also returns the replies that show whether someone took the ask.
    named = [_channel_id(hit) for hit in mentions]
    active = [channel_id for channel_id, _ in Counter(_channel_id(hit) for hit in own_posts).most_common()]
    return list(dict.fromkeys(channel_id for channel_id in [*named, *active] if channel_id))[:_MAX_NEWS_CHANNELS]


def _channel_id(hit: dict[str, Any]) -> str | None:
    value = hit.get("channel_id")
    return value if isinstance(value, str) and CHANNEL_ID.fullmatch(value) else None


def _add_hits(drafts: dict[_ThreadKey, _ThreadDraft], hits: Iterable[dict[str, Any]], *, with_person: bool) -> None:
    for hit in hits:
        channel_id = _channel_id(hit)
        ts = hit.get("message_ts")
        permalink = hit.get("permalink")
        if not channel_id or not isinstance(ts, str) or not _TS.fullmatch(ts) or not isinstance(permalink, str):
            continue
        link = urlsplit(permalink)
        thread_ts = parse_qs(link.query).get("thread_ts", [ts])[0]
        if not _TS.fullmatch(thread_ts):
            continue
        draft = drafts.setdefault(
            _ThreadKey(channel_id=channel_id, thread_ts=thread_ts),
            _ThreadDraft(
                channel_name=_optional_str(hit.get("channel_name")),
                permalink=f"{link.scheme}://{link.netloc}/archives/{channel_id}/p{thread_ts.replace('.', '')}",
                with_person=with_person,
            ),
        )
        draft.with_person = draft.with_person or with_person
        draft.messages[ts] = _message(
            ts, hit.get("author_user_id"), hit.get("content"), is_app=bool(hit.get("is_author_bot"))
        )
        # Slack limits the context of a reply to its thread. The context of any other message is the channel around
        # it, which is other threads.
        if thread_ts == ts:
            continue
        context = hit.get("context_messages")
        context = context if isinstance(context, dict) else {}
        for near in [*(context.get("before") or ()), *(context.get("after") or ())]:
            near_ts = near.get("ts") if isinstance(near, dict) else None
            if isinstance(near_ts, str) and _TS.fullmatch(near_ts):
                draft.messages.setdefault(near_ts, _message(near_ts, near.get("user_id"), near.get("text")))


def _message(ts: str, user_id: object, text: object, *, is_app: bool = False) -> ThreadMessage:
    return ThreadMessage(
        at=datetime.fromtimestamp(float(ts), tz=UTC),
        user_id=user_id if isinstance(user_id, str) and USER_ID.fullmatch(user_id) else None,
        text=text if isinstance(text, str) else "",
        is_app=is_app,
    )


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


class _Search:
    def __init__(self, client: SlackWebClient, *, channel_types: str) -> None:
        self._client = client
        self._channel_types = channel_types
        self._waited = False

    def hits(self, query: str, *, after: datetime, pages: int) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(pages):
            params: dict[str, Any] = {
                "query": query,
                "after": int(after.timestamp()),
                "channel_types": self._channel_types,
                "content_types": "messages",
                "include_context_messages": "true",
                # An app's reply is how the thread shows that an agent took the work.
                "include_bots": "true",
                "sort": "timestamp",
                "limit": _PAGE_SIZE,
            }
            if cursor:
                params["cursor"] = cursor
            response = self._call(params)
            results = response.get("results")
            messages = results.get("messages") if isinstance(results, dict) else None
            hits.extend(message for message in messages or () if isinstance(message, dict))
            metadata = response.get("response_metadata")
            cursor = _optional_str(metadata.get("next_cursor")) if isinstance(metadata, dict) else None
            if not cursor:
                break
        return hits

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        while True:
            try:
                return normalize_slack_response(self._client.api_call(_SEARCH_METHOD, params=params))
            except SlackApiError as error:
                code = error.response.get("error")
                wait = _short_wait(error) if code == "ratelimited" and not self._waited else None
                if wait is None:
                    logger.warning(
                        "slack_app_daily_focus_search_failed", error=code, workspace_id=self._client.workspace_id
                    )
                    raise SlackReadFailed(_reason(code)) from error
                self._waited = True
                time.sleep(wait)


def _reason(code: object) -> SlackUnavailable:
    if code == "ratelimited":
        return "rate_limited"
    return "not_authorized" if code in _NOT_AUTHORIZED else "other"


def _short_wait(error: SlackApiError) -> int | None:
    headers = getattr(error.response, "headers", None) or {}
    try:
        seconds = int(str(headers.get("Retry-After")))
    except ValueError:
        return None
    return seconds if 0 <= seconds <= _MAX_RETRY_AFTER_SECONDS else None
