"""A Slack message rendered as text, with everything a person sees in it.

Slack posts from apps and alerts (subscriptions, log alerts, hog-function destinations,
feedback cards) often put the substance in `blocks` and `attachments`, while the top-level
`text` is a short fallback or empty. Slack's fallback also names a button without its URL.
The renderer reads each Block Kit type on purpose, so links keep their URLs and rich text
keeps its mentions, lists, quotes and code.
"""

import re
import html
from typing import Any

import structlog

from posthog.slack.formatting import escape_slack_mrkdwn

logger = structlog.get_logger(__name__)


def slack_message_to_text(msg: dict[str, Any]) -> str:
    """A full text snapshot of a Slack message: its `text`, its blocks and its legacy attachments.

    The output is Slack mrkdwn. Links are `<url|label>`, and mentions stay Slack tokens
    (`<@U…>`, `<#C…>`, `<!here>`) so the caller can resolve them. A piece repeated across
    `text`, blocks and attachments (a header that equals the fallback) appears once.
    """
    pieces: list[str] = []
    text = _clean(msg.get("text"))
    if text:
        pieces.append(text)

    # A person's message carries a `rich_text` mirror of `text`. Its rendering differs from
    # `text` only in markup, so the exact dedup below misses it. An app's `rich_text` body
    # holds more than its short fallback `text`, so it is kept.
    text_words = _words(text) if text else None
    blocks = [
        block
        for block in _as_list(msg.get("blocks"))
        if not (
            text_words is not None
            and isinstance(block, dict)
            and block.get("type") == "rich_text"
            and _words(_render_rich_text(block)) in text_words
        )
    ]
    pieces.extend(_render_blocks(blocks))

    for attachment in _as_list(msg.get("attachments")):
        try:
            pieces.extend(_render_attachment(attachment))
        except Exception:
            logger.warning("slack_message_attachment_render_failed", exc_info=True)

    return "\n".join(dict.fromkeys(piece for piece in pieces if piece))


def _render_blocks(blocks: Any) -> list[str]:
    out: list[str] = []
    for block in _as_list(blocks):
        # Slack adds block types over time. One block that fails costs that block, not the message.
        try:
            out.extend(_render_block(block))
        except Exception:
            block_type = block.get("type") if isinstance(block, dict) else type(block).__name__
            logger.warning("slack_message_block_render_failed", block_type=block_type, exc_info=True)
    return out


def _render_block(block: Any) -> list[str]:
    if not isinstance(block, dict):
        return []
    match block.get("type"):
        case "section":
            return [
                *_non_empty(_clean_text(block.get("text"))),
                *(line for field in _as_list(block.get("fields")) for line in _non_empty(_clean_text(field))),
                *_render_element(block.get("accessory")),
            ]
        case "header" | "markdown":
            return _non_empty(_clean_text(block.get("text")))
        case "context" | "actions":
            return [line for element in _as_list(block.get("elements")) for line in _render_element(element)]
        case "rich_text":
            return _non_empty(_render_rich_text(block))
        case "image":
            # The caption only. The image URL is often private to Slack and adds nothing an agent can read.
            return _non_empty(_clean_text(block.get("title")))
        case "container":
            return [*_non_empty(_clean_text(block.get("title"))), *_render_blocks(block.get("child_blocks"))]
        case "video":
            return _non_empty(
                _link(_clean(block.get("title_url")) or _clean(block.get("video_url")), _clean_text(block.get("title")))
            )
        case "table":
            return _non_empty("\n".join(_render_table_row(row) for row in _as_list(block.get("rows"))))
        case _:
            # Dividers, files and inputs carry none of the keys the fallback reads, so they render empty.
            return _fallback_text(block)


def _render_element(element: Any) -> list[str]:
    """An inline or interactive element, as found in `context`, `actions` and a section's `accessory`."""
    if not isinstance(element, dict):
        return []
    match element.get("type"):
        case "mrkdwn" | "plain_text":
            return _non_empty(_clean_text(element))
        case "button":
            # A button with no URL only sends an action back to its app, so it carries no content.
            url = _clean(element.get("url"))
            return [_link(url, _clean_text(element.get("text")))] if url else []
        case "overflow":
            return [
                _link(_clean(option.get("url")), _clean_text(option.get("text")))
                for option in _as_list(element.get("options"))
                if isinstance(option, dict) and _clean(option.get("url"))
            ]
        case _:
            # Selects, date pickers and inputs show a placeholder, and context images are icons.
            return []


def _render_rich_text(block: dict[str, Any]) -> str:
    parts = [_render_rich_text_part(part).strip("\n") for part in _as_list(block.get("elements"))]
    return "\n".join(part for part in parts if part.strip())


def _render_rich_text_part(part: Any) -> str:
    if not isinstance(part, dict):
        return ""
    match part.get("type"):
        case "rich_text_section":
            return _render_inline(part.get("elements"))
        case "rich_text_quote":
            return "\n".join(f"> {line}" for line in _render_inline(part.get("elements")).strip("\n").split("\n"))
        case "rich_text_preformatted":
            return f"```\n{_render_inline(part.get('elements')).strip('\n')}\n```"
        case "rich_text_list":
            indent = "  " * _as_int(part.get("indent"))
            ordered = part.get("style") == "ordered"
            offset = _as_int(part.get("offset"))
            lines = []
            for index, item in enumerate(_as_list(part.get("elements"))):
                marker = f"{offset + index + 1}." if ordered else "•"
                lines.append(f"{indent}{marker} {_render_rich_text_part(item).strip()}")
            return "\n".join(lines)
        case _:
            return ""


_SLACK_ID = re.compile(r"[A-Z0-9]+")
_INLINE_TOKENS = {
    "user": ("<@{}>", "user_id", _SLACK_ID),
    "usergroup": ("<!subteam^{}>", "usergroup_id", _SLACK_ID),
    "channel": ("<#{}>", "channel_id", _SLACK_ID),
    "broadcast": ("<!{}>", "range", re.compile(r"here|channel|everyone")),
    "emoji": (":{}:", "name", re.compile(r"[\w+'-]+")),
}


def _render_inline(elements: Any) -> str:
    return "".join(_render_inline_element(element) for element in _as_list(elements) if isinstance(element, dict))


def _render_inline_element(element: dict[str, Any]) -> str:
    """One rich text element. Its text is raw, and callers decode the output as escaped wire
    mrkdwn, so it is escaped: unescaped, a literal `<!channel>` in a code span would become live."""
    element_type = element.get("type")
    if element_type in _INLINE_TOKENS:
        # An app writes these fields itself, so a value that is not a real id could close the
        # token and open a live mention after it. Such a value is shown escaped instead.
        token, field, valid = _INLINE_TOKENS[element_type]
        value = element.get(field)
        if isinstance(value, str) and valid.fullmatch(value):
            return token.format(value)
        return _plain(value)
    match element_type:
        case "text":
            raw = element.get("text")
            value = escape_slack_mrkdwn(raw if isinstance(raw, str) else "")
            style = element.get("style")
            return f"`{value}`" if isinstance(style, dict) and style.get("code") and value.strip() else value
        case "link":
            return _link(_clean(element.get("url")), escape_slack_mrkdwn(_clean(element.get("text"))))
        case "date":
            return _plain(element.get("fallback")) or _plain(str(element.get("timestamp", "")))
        case "color":
            return _plain(element.get("value"))
        case _:
            return _plain(element.get("text"))


def _render_table_row(row: Any) -> str:
    cells = []
    for cell in _as_list(row):
        if isinstance(cell, dict) and cell.get("type") == "rich_text":
            cells.append(_render_rich_text(cell).replace("\n", " "))
        elif isinstance(cell, dict):
            cells.append(_plain(cell.get("text")))
    return " | ".join(cells)


def _render_attachment(attachment: Any) -> list[str]:
    """A legacy attachment, the pre-Block Kit card format that alerting tools still send.

    Only the fields named in `mrkdwn_in` (`pretext`, `text`, `fields`) are wire mrkdwn. Every
    other value shows as typed, so it is escaped.
    """
    if not isinstance(attachment, dict):
        return []
    markdown_keys = set(_as_list(attachment.get("mrkdwn_in")))

    def value_of(key: str, value: Any) -> str:
        return _clean(value) if key in markdown_keys else _plain(value)

    out = [
        *_non_empty(value_of("pretext", attachment.get("pretext"))),
        *_non_empty(_link(_clean(attachment.get("author_link")), _plain(attachment.get("author_name")))),
        *_non_empty(_link(_clean(attachment.get("title_link")), _plain(attachment.get("title")))),
        *_non_empty(value_of("text", attachment.get("text"))),
    ]
    for field in _as_list(attachment.get("fields")):
        if not isinstance(field, dict):
            continue
        title, value = _plain(field.get("title")), value_of("fields", field.get("value"))
        out.extend(_non_empty(f"{title}: {value}" if title and value else title or value))
    out.extend(_render_blocks(attachment.get("blocks")))
    out.extend(line for action in _as_list(attachment.get("actions")) for line in _render_element(action))
    out.extend(_non_empty(_plain(attachment.get("footer"))))
    # `fallback` restates the attachment for clients that cannot render it, so it is the
    # content only when the attachment carries nothing else.
    return out or _non_empty(_plain(attachment.get("fallback")))


def _fallback_text(node: Any) -> list[str]:
    """The text-like values of a block type this renderer does not know, so new types are not lost."""
    if isinstance(node, str):
        return _non_empty(_plain(node))
    if isinstance(node, list):
        return [line for item in node for line in _fallback_text(item)]
    if isinstance(node, dict) and node.get("type") in ("mrkdwn", "plain_text"):
        return _non_empty(_clean_text(node))
    if isinstance(node, dict):
        return [line for key in ("text", "fields", "elements", "title") for line in _fallback_text(node.get(key))]
    return []


def _clean_text(value: Any) -> str:
    """The string inside a Block Kit text object, or the value itself when it is already a string.

    Only a `mrkdwn` object is wire mrkdwn, with live links and mentions. A `plain_text` object
    and a bare string (a legacy action label) hold raw characters that Slack shows as typed.
    Callers decode the output as wire mrkdwn, so raw text is escaped, or a literal `<!channel>`
    in it would become a live broadcast.
    """
    if isinstance(value, dict):
        if value.get("type") == "mrkdwn":
            return _clean(value.get("text"))
        value = value.get("text")
    return _plain(value)


def _plain(value: Any) -> str:
    return escape_slack_mrkdwn(_clean(value))


# Each pattern stops at the next opening delimiter, so a run of unmatched `<` or `[` costs
# linear time rather than a rescan of the rest of the text from each one.
_SLACK_LINK = re.compile(r"<[^|<>\s]+\|([^<>]*)>")
_MARKDOWN_LINK = re.compile(r"\[([^\[\]]*)\]\(<?[^()<>\[\]\s]*>?\)")
_NON_WORD = re.compile(r"[\W_]+")


def _words(text: str) -> str:
    """The words of ``text`` without markup, so the same message in mrkdwn and Markdown compares equal.

    A link becomes its label, because mrkdwn puts the URL first (`<url|label>`) and Markdown puts
    it last (`[label](url)`), and the order would hide the match.
    """
    text = _MARKDOWN_LINK.sub(r"\1", _SLACK_LINK.sub(r"\1", html.unescape(text)))
    return _NON_WORD.sub("", text).lower()


_URL_BREAKERS = re.compile(r"[|\s]")


def _link(url: str, label: str) -> str:
    """A `<url|label>` token. The URL is raw, so `<`, `>` and `&` are escaped and `|` and spaces are
    percent-encoded, or a crafted URL could close the token and open a live mention after it."""
    if not url:
        return label
    url = _URL_BREAKERS.sub(lambda match: f"%{ord(match.group()):02X}", escape_slack_mrkdwn(url))
    return f"<{url}|{label}>" if label else f"<{url}>"


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _non_empty(value: str) -> list[str]:
    return [value] if value else []


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
