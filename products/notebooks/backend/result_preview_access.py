import re
import copy
from typing import TYPE_CHECKING, Any, Optional
from uuid import UUID

from pydantic import JsonValue
from rest_framework.request import Request

from posthog.dataclasses import frozen
from posthog.query_status_access import read_scopes_readable

from products.notebooks.backend.models import NotebookNodeRun
from products.notebooks.backend.sql_v2_direct import stored_run_read_scopes
from products.notebooks.backend.util import (
    _MARKDOWN_COMPONENT_PROP_NAME_REGEX,
    _MARKDOWN_COMPONENT_TAG_REGEX,
    MARKDOWN_NOTEBOOK_NODE_TYPE,
    _get_markdown_code_block_end,
    _is_markdown_notebook_prop_value,
    _read_markdown_component_block,
    _read_markdown_component_prop_value,
    _skip_markdown_component_whitespace,
    iter_prosemirror_nodes,
)

if TYPE_CHECKING:
    from posthog.models import Team, User

RESULT_PROP = "result"
RUN_ID_PROP = "runId"
_UNPARSED_COMPONENT_START_REGEX = re.compile(r"^\\?<[A-Z][A-Za-z0-9]*(\s|>|/|$)")
_UNPARSED_RUN_ID_REGEX = re.compile(r'runId\s*=\s*\\?"([0-9a-fA-F-]{36})\\?"')


@frozen
class _PropSpan:
    value: Any
    start: int
    end: int


@frozen
class _MarkdownResultPreview:
    run_id: str | None
    start: int
    end: int
    replacement: str


def gate_content_result_previews(
    content: JsonValue, team: "Team", principal: Optional["User"], request: Optional[Request] = None
) -> JsonValue:
    """Drop each saved run preview (`result`) the principal may not read from a notebook document.

    The editor saves the first rows, stdout and stderr of a run onto its code node. Those rows can
    come from gated tables, so a node keeps its preview only when the run it names is readable.
    Returns `content` itself when nothing changes, and a copy otherwise.
    """
    run_ids = _content_run_ids(content)
    if not run_ids:
        return content
    readable = _readable_run_ids(run_ids, team, principal, request)
    if readable.issuperset(run_ids):
        return content
    gated = copy.deepcopy(content)
    for node in iter_prosemirror_nodes(gated):
        attrs = node.get("attrs")
        if not isinstance(attrs, dict):
            continue
        if _has_result_preview(attrs) and _run_id(attrs) not in readable:
            del attrs[RESULT_PROP]
        if node.get("type") == MARKDOWN_NOTEBOOK_NODE_TYPE and isinstance(attrs.get("markdown"), str):
            attrs["markdown"] = _strip_markdown_previews(attrs["markdown"], readable)
    return gated


def gate_markdown_result_previews(
    markdown: str, team: "Team", principal: Optional["User"], request: Optional[Request] = None
) -> str:
    previews = _markdown_result_previews(markdown)
    if not previews:
        return markdown
    readable = _readable_run_ids({preview.run_id for preview in previews}, team, principal, request)
    return _strip_markdown_previews(markdown, readable)


def _has_result_preview(props: dict[str, Any]) -> bool:
    return RESULT_PROP in props and RUN_ID_PROP in props


def _run_id(props: dict[str, Any]) -> str | None:
    value = props.get(RUN_ID_PROP)
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _content_run_ids(content: JsonValue) -> set[str | None]:
    run_ids: set[str | None] = set()
    for node in iter_prosemirror_nodes(content):
        attrs = node.get("attrs")
        if not isinstance(attrs, dict):
            continue
        if _has_result_preview(attrs):
            run_ids.add(_run_id(attrs))
        if node.get("type") == MARKDOWN_NOTEBOOK_NODE_TYPE and isinstance(attrs.get("markdown"), str):
            run_ids.update(preview.run_id for preview in _markdown_result_previews(attrs["markdown"]))
    return run_ids


def _readable_run_ids(
    run_ids: set[str | None], team: "Team", principal: Optional["User"], request: Optional[Request]
) -> set[str | None]:
    # A missing, malformed or other-team run id stays out of the result, so its preview is dropped.
    known = {run_id for run_id in run_ids if run_id is not None}
    if not known:
        return set()
    runs = (
        NotebookNodeRun.objects.for_team(team.id)
        .filter(id__in=known)
        .only("id", "team_id", "node_type", "code", "envelope")
    )
    verdicts: dict[frozenset[str], bool] = {}
    readable: set[str | None] = set()
    for run in runs:
        scopes = frozenset(stored_run_read_scopes(run, team))
        if scopes not in verdicts:
            verdicts[scopes] = read_scopes_readable(scopes, team, principal, request)
        if verdicts[scopes]:
            readable.add(str(run.id))
    return readable


def _strip_markdown_previews(markdown: str, readable: set[str | None]) -> str:
    previews = [preview for preview in _markdown_result_previews(markdown) if preview.run_id not in readable]
    if not previews:
        return markdown
    normalized = _normalize_newlines(markdown)
    for preview in reversed(previews):
        normalized = normalized[: preview.start] + preview.replacement + normalized[preview.end :]
    return normalized


def _normalize_newlines(markdown: str) -> str:
    return markdown.replace("\r\n", "\n").replace("\r", "\n")


def _markdown_result_previews(markdown: str) -> list[_MarkdownResultPreview]:
    """Find every component that carries both a `runId` and a `result`, with the span that removes its `result`.

    Spans index the newline-normalized markdown. The walk matches `util._filter_markdown_components_for_sharing`,
    so a component the server parses is a component it can gate.
    """
    lines = _normalize_newlines(markdown).split("\n")
    line_offsets = [0]
    for line in lines:
        line_offsets.append(line_offsets[-1] + len(line) + 1)

    previews: list[_MarkdownResultPreview] = []
    line_index = 0
    while line_index < len(lines):
        if lines[line_index].strip().startswith("```"):
            line_index = _get_markdown_code_block_end(lines, line_index)
            continue
        component = _read_markdown_component_block(lines, line_index)
        if component is None:
            unparsed = _unparsed_result_preview(lines, line_index, line_offsets)
            if unparsed is None:
                line_index += 1
                continue
            preview, line_index = unparsed
            previews.append(preview)
            continue
        _tag_name, raw, next_line_index = component
        spans = _component_prop_spans(raw)
        if RESULT_PROP in spans and RUN_ID_PROP in spans:
            run_id = _run_id({RUN_ID_PROP: spans[RUN_ID_PROP].value})
            result_start, result_end = spans[RESULT_PROP].start, spans[RESULT_PROP].end
            source = "\n".join(lines[line_index:next_line_index])
            start = line_offsets[line_index]
            indent = len(source) - len(source.lstrip())
            if source.strip() == raw:
                previews.append(
                    _MarkdownResultPreview(
                        run_id=run_id,
                        start=start + indent + result_start,
                        end=start + indent + result_end,
                        replacement="",
                    )
                )
            else:
                # The scanner unescaped this component, so the stored text and `raw` differ.
                # Swap in the parsed form without its preview rather than splice offsets that do not line up.
                previews.append(
                    _MarkdownResultPreview(
                        run_id=run_id,
                        start=start,
                        end=start + len(source),
                        replacement=raw[:result_start] + raw[result_end:],
                    )
                )
        line_index = next_line_index
    return previews


def _unparsed_result_preview(
    lines: list[str], line_index: int, line_offsets: list[int]
) -> tuple[_MarkdownResultPreview, int] | None:
    """Cover a component the parser gave up on, such as one past its size limit, that still holds a preview.

    The client renders it anyway, so its preview cannot be left ungated. Its props cannot be split
    reliably, so the whole component goes, unless the run id found in its text is readable.
    """
    first_line = lines[line_index].strip()
    if not _UNPARSED_COMPONENT_START_REGEX.match(first_line):
        return None
    end_index = line_index
    while end_index < len(lines) - 1 and not lines[end_index].rstrip().endswith("/>"):
        end_index += 1
    source = "\n".join(lines[line_index : end_index + 1])
    if "result=" not in source:
        return None
    match = _UNPARSED_RUN_ID_REGEX.search(source)
    preview = _MarkdownResultPreview(
        run_id=_run_id({RUN_ID_PROP: match.group(1)}) if match else None,
        start=line_offsets[line_index],
        end=line_offsets[end_index] + len(lines[end_index]),
        replacement="",
    )
    return preview, end_index + 1


def _component_prop_spans(raw: str) -> dict[str, _PropSpan]:
    """Parse props as `util._parse_markdown_component_props` does, and keep where each one sits in `raw`.

    A span starts at the whitespace before the prop name, so cutting it leaves the tag well formed.
    """
    match = _MARKDOWN_COMPONENT_TAG_REGEX.match(raw)
    if not match:
        return {}
    offset = match.start(2)
    source = match.group(2) or ""
    spans: dict[str, _PropSpan] = {}
    index = 0
    while index < len(source):
        prop_start = index
        index = _skip_markdown_component_whitespace(source, index)
        if index >= len(source):
            break
        name_match = _MARKDOWN_COMPONENT_PROP_NAME_REGEX.match(source[index:])
        if not name_match:
            break
        name = name_match.group(1)
        index += len(name)
        after_name = index
        index = _skip_markdown_component_whitespace(source, index)
        if index >= len(source) or source[index] != "=":
            spans[name] = _PropSpan(value=True, start=offset + prop_start, end=offset + after_name)
            continue
        index = _skip_markdown_component_whitespace(source, index + 1)
        value, index = _read_markdown_component_prop_value(source, index)
        if _is_markdown_notebook_prop_value(value):
            spans[name] = _PropSpan(value=value, start=offset + prop_start, end=offset + index)
    return spans
