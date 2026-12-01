"""A Slack message rendered as text, with everything a person sees in it.

Slack posts from apps and alerts (subscriptions, log alerts, hog-function destinations,
feedback cards) often put the substance in `blocks` and `attachments`, while the top-level
`text` is a short fallback or empty. Slack's fallback also names a button without its URL.
The renderer reads each Block Kit type on purpose, so links keep their URLs and rich text
keeps its mentions, lists, quotes and code.
"""

from typing import Any

import structlog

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

    blocks = _as_list(msg.get("blocks"))
    if text:
        # A `rich_text` block is Slack's structured mirror of `text`, so rendering it too only
        # repeats the message, close enough to read twice but not equal for the dedup below.
        blocks = [block for block in blocks if not (isinstance(block, dict) and block.get("type") == "rich_text")]
    pieces.extend(_render_blocks(blocks))

    for attachment in _as_list(msg.get("attachments")):
        try:
            pieces.extend(_render_attachment(attachment))
        except Exception:
            logger.warning("slack_message_attachment_render_failed", exc_info=True)

    seen: set[str] = set()
    deduped: list[str] = []
    for piece in pieces:
        if piece and piece not in seen:
            seen.add(piece)
            deduped.append(piece)
    return "\n".join(deduped)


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
                *_text_object(block.get("text")),
                *(line for field in _as_list(block.get("fields")) for line in _text_object(field)),
                *_render_element(block.get("accessory")),
            ]
        case "header" | "markdown":
            return _text_object(block.get("text"))
        case "context" | "actions":
            return [line for element in _as_list(block.get("elements")) for line in _render_element(element)]
        case "rich_text":
            return _non_empty(_render_rich_text(block))
        case "image":
            return _non_empty(
                _link(_image_url(block), _clean_text(block.get("title")) or _clean(block.get("alt_text")))
            )
        case "video":
            return _non_empty(
                _link(_clean(block.get("title_url")) or _clean(block.get("video_url")), _clean_text(block.get("title")))
            )
        case "table":
            return _non_empty("\n".join(_render_table_row(row) for row in _as_list(block.get("rows"))))
        case "divider" | "file" | "input":
            return []
        case _:
            return _fallback_text(block)


def _render_element(element: Any) -> list[str]:
    """An inline or interactive element, as found in `context`, `actions` and a section's `accessory`."""
    if not isinstance(element, dict):
        return []
    match element.get("type"):
        case "mrkdwn" | "plain_text":
            return _text_object(element)
        case "button":
            # Block Kit wraps the label in a text object, and a legacy attachment action gives a plain string.
            label = _clean_text(element.get("text"))
            url = _clean(element.get("url"))
            if url:
                return [_link(url, label)]
            return [f"[{label}]"] if label else []
        case "image":
            return _non_empty(_link(_image_url(element), _clean(element.get("alt_text"))))
        case "overflow":
            return [
                _link(_clean(option.get("url")), _clean_text(option.get("text")))
                for option in _as_list(element.get("options"))
                if isinstance(option, dict) and _clean(option.get("url"))
            ]
        case _:
            # Selects, date pickers and inputs show a placeholder, not content.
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
            return f"```\n{_render_inline(part.get('elements')).strip(chr(10))}\n```"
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


def _render_inline(elements: Any) -> str:
    out: list[str] = []
    for element in _as_list(elements):
        if not isinstance(element, dict):
            continue
        match element.get("type"):
            case "text":
                out.append(element.get("text") or "")
            case "link":
                out.append(_link(_clean(element.get("url")), _clean(element.get("text"))))
            case "user":
                out.append(f"<@{element.get('user_id', '')}>")
            case "usergroup":
                out.append(f"<!subteam^{element.get('usergroup_id', '')}>")
            case "channel":
                out.append(f"<#{element.get('channel_id', '')}>")
            case "broadcast":
                out.append(f"<!{element.get('range', 'here')}>")
            case "emoji":
                out.append(f":{element.get('name', '')}:")
            case "date":
                out.append(_clean(element.get("fallback")) or str(element.get("timestamp", "")))
            case "color":
                out.append(_clean(element.get("value")))
            case _:
                out.append(_clean(element.get("text")))
    return "".join(out)


def _render_table_row(row: Any) -> str:
    cells = []
    for cell in _as_list(row):
        if isinstance(cell, dict) and cell.get("type") == "rich_text":
            cells.append(_render_rich_text(cell).replace("\n", " "))
        elif isinstance(cell, dict):
            cells.append(_clean(cell.get("text")))
    return " | ".join(cells)


def _render_attachment(attachment: Any) -> list[str]:
    """A legacy attachment, the pre-Block Kit card format that alerting tools still send."""
    if not isinstance(attachment, dict):
        return []
    out = [
        *_non_empty(_clean(attachment.get("pretext"))),
        *_non_empty(_link(_clean(attachment.get("author_link")), _clean(attachment.get("author_name")))),
        *_non_empty(_link(_clean(attachment.get("title_link")), _clean(attachment.get("title")))),
        *_non_empty(_clean(attachment.get("text"))),
    ]
    for field in _as_list(attachment.get("fields")):
        if not isinstance(field, dict):
            continue
        title, value = _clean(field.get("title")), _clean(field.get("value"))
        out.extend(_non_empty(f"{title}: {value}" if title and value else title or value))
    out.extend(_render_blocks(attachment.get("blocks")))
    out.extend(line for action in _as_list(attachment.get("actions")) for line in _render_element(action))
    out.extend(_non_empty(_link(_clean(attachment.get("image_url")), "")))
    out.extend(_non_empty(_clean(attachment.get("footer"))))
    # `fallback` restates the attachment for clients that cannot render it, so it is the
    # content only when the attachment carries nothing else.
    return out or _non_empty(_clean(attachment.get("fallback")))


def _fallback_text(node: Any) -> list[str]:
    """The text-like values of a block type this renderer does not know, so new types are not lost."""
    if isinstance(node, str):
        return _non_empty(node.strip())
    if isinstance(node, list):
        return [line for item in node for line in _fallback_text(item)]
    if isinstance(node, dict):
        return [line for key in ("text", "fields", "elements", "title") for line in _fallback_text(node.get(key))]
    return []


def _text_object(value: Any) -> list[str]:
    return _non_empty(_clean_text(value))


def _clean_text(value: Any) -> str:
    """The string inside a Block Kit text object, or the value itself when it is already a string."""
    if isinstance(value, dict):
        value = value.get("text")
    return _clean(value)


def _image_url(node: dict[str, Any]) -> str:
    slack_file = node.get("slack_file")
    return _clean(node.get("image_url")) or (_clean(slack_file.get("url")) if isinstance(slack_file, dict) else "")


def _link(url: str, label: str) -> str:
    if url:
        return f"<{url}|{label}>" if label else f"<{url}>"
    return label


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _non_empty(value: str) -> list[str]:
    return [value] if value else []


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
