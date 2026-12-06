import re
import copy
from typing import TYPE_CHECKING, Any, Optional
from uuid import UUID

from pydantic import JsonValue
from rest_framework.request import Request

from posthog.hogql.direct_connection import (
    get_direct_connection_source,
    raw_query_uses_organization_grant,
    require_browser_session_for_organization_grant,
)
from posthog.hogql.errors import ExposedHogQLError

from posthog.dataclasses import frozen
from posthog.hogql_queries.access_controlled_resources import preload_warehouse_lookups, shared_warehouse_lookups
from posthog.permissions import request_subject, scopes_caller_lacks
from posthog.query_status_access import read_scopes_readable

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.notebooks.backend.models import NotebookNodeRun
from products.notebooks.backend.sql_v2_direct import stored_run_read_scopes
from products.notebooks.backend.util import (
    _MARKDOWN_COMPONENT_TAG_REGEX,
    MARKDOWN_NOTEBOOK_NODE_TYPE,
    _is_markdown_notebook_prop_value,
    _parse_markdown_expression_value,
    _read_markdown_component_block,
    _read_markdown_component_prop_value,
    _skip_markdown_component_whitespace,
    iter_prosemirror_nodes,
)

if TYPE_CHECKING:
    from posthog.models import Team, User

RESULT_PROP = "result"
RUN_ID_PROP = "runId"
_COMPONENT_START_REGEX = re.compile(r"^\\?<([A-Z][A-Za-z0-9]*)(\s|>|/|$)")
_RESULT_TEXT_REGEX = re.compile(r"\bresult\b")
_UNPARSED_RUN_ID_REGEX = re.compile(r"""runId\s*=\s*\{?\s*\\?["']([0-9a-fA-F-]{36})\\?["']""")
_PROP_NAME_REGEX = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_RAW_PROP_VALUE_REGEX = re.compile(r"[^\s/>]+")
_CODE_FENCE_REGEX = re.compile(r"^`{3,}")
_BLOCKQUOTE_MARKER_REGEX = re.compile(r"^>\s?")


@frozen
class _PropSpan:
    value: Any
    start: int
    end: int


@frozen
class _MarkdownResultPreview:
    run_ids: frozenset[str | None]
    start: int
    end: int
    replacement: str


@frozen
class _MarkdownLines:
    lines: list[str]
    offsets: list[int]
    result_counts: list[int]
    next_close: list[int]

    @classmethod
    def build(cls, lines: list[str]) -> "_MarkdownLines":
        offsets = [0]
        result_counts = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line) + 1)
            result_counts.append(result_counts[-1] + (1 if _RESULT_TEXT_REGEX.search(line) else 0))
        next_close = [len(lines) - 1] * len(lines)
        for index in range(len(lines) - 2, -1, -1):
            next_close[index] = index if lines[index].rstrip().endswith("/>") else next_close[index + 1]
        return cls(lines=lines, offsets=offsets, result_counts=result_counts, next_close=next_close)

    def mentions_result(self, start: int, end: int) -> bool:
        return self.result_counts[end] > self.result_counts[start]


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
    run_ids = set().union(*(preview.run_ids for preview in previews))
    readable = _readable_run_ids(run_ids, team, principal, request)
    return _apply_previews(markdown, previews, readable)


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
            for preview in _markdown_result_previews(attrs["markdown"]):
                run_ids |= preview.run_ids
    return run_ids


def _readable_run_ids(
    run_ids: set[str | None], team: "Team", principal: Optional["User"], request: Optional[Request]
) -> set[str | None]:
    """The runs whose rows the run-result endpoint would serve this principal.

    A missing, malformed or other-team run id stays out of the result, so its preview is dropped.
    """
    known = {run_id for run_id in run_ids if run_id is not None}
    if not known or not _has_query_access(team, request):
        return set()
    with shared_warehouse_lookups():
        runs = list(
            NotebookNodeRun.objects.for_team(team.id)
            .filter(id__in=known)
            .only("id", "team_id", "node_type", "code", "envelope", "connection_id", "send_raw_query")
        )
        preload_warehouse_lookups(
            team.id,
            [
                run.code
                for run in runs
                if run.node_type == NotebookNodeRun.NodeType.HOGQL and "read_scopes" not in (run.envelope or {})
            ],
        )
        scope_verdicts: dict[frozenset[str], bool] = {}
        source_verdicts: dict[tuple[str, bool], bool] = {}
        readable: set[str | None] = set()
        for run in runs:
            scopes = frozenset(stored_run_read_scopes(run, team))
            if scopes not in scope_verdicts:
                scope_verdicts[scopes] = read_scopes_readable(scopes, team, principal, request)
            if not scope_verdicts[scopes]:
                continue
            if run.connection_id:
                source_key = (str(run.connection_id), bool(run.send_raw_query))
                if source_key not in source_verdicts:
                    source_verdicts[source_key] = _run_source_readable(run, team, principal)
                if not source_verdicts[source_key]:
                    continue
            readable.add(str(run.id))
    return readable


def _has_query_access(team: "Team", request: Optional[Request]) -> bool:
    # The run-result endpoint requires the `query:read` scope and query RBAC on top of notebook access.
    if request is None:
        return True
    if scopes_caller_lacks(request, ["query:read"]):
        return False
    return authorization.check(
        resource=Resource(type=ResourceType.QUERY, project_id=team.pk),
        action=Action.VIEW,
        subject=request_subject(request),
    )


def _run_source_readable(run: NotebookNodeRun, team: "Team", principal: Optional["User"]) -> bool:
    source = get_direct_connection_source(
        team, str(run.connection_id), user=principal, require_pure_direct=run.send_raw_query
    )
    if source is None:
        return False
    if run.send_raw_query and raw_query_uses_organization_grant(source):
        try:
            require_browser_session_for_organization_grant()
        except ExposedHogQLError:
            return False
    return True


def _strip_markdown_previews(markdown: str, readable: set[str | None]) -> str:
    return _apply_previews(markdown, _markdown_result_previews(markdown), readable)


def _apply_previews(markdown: str, previews: list[_MarkdownResultPreview], readable: set[str | None]) -> str:
    denied = [preview for preview in previews if not preview.run_ids <= readable]
    if not denied:
        return markdown
    return _splice(_normalize_newlines(markdown), denied)


def _splice(text: str, previews: list[_MarkdownResultPreview]) -> str:
    for preview in sorted(previews, key=lambda preview: preview.start, reverse=True):
        text = text[: preview.start] + preview.replacement + text[preview.end :]
    return text


def _normalize_newlines(markdown: str) -> str:
    return markdown.replace("\r\n", "\n").replace("\r", "\n")


def _markdown_result_previews(markdown: str) -> list[_MarkdownResultPreview]:
    """Find every component that carries a `result`, with the spans that remove it.

    Spans index the newline-normalized markdown. Code fences and quoted components follow the
    editor's parser (`MarkdownNotebook/markdown.ts`), since a component the editor renders is
    one whose preview must be gated. The walk is linear in the document.
    """
    if not _RESULT_TEXT_REGEX.search(markdown):
        return []
    doc = _MarkdownLines.build(_normalize_newlines(markdown).split("\n"))
    lines = doc.lines
    previews: list[_MarkdownResultPreview] = []
    line_index = 0
    while line_index < len(lines):
        stripped = lines[line_index].strip()
        if _CODE_FENCE_REGEX.match(stripped):
            line_index = _code_block_end(lines, line_index)
            continue
        if stripped.startswith(">"):
            line_index = _blockquote_previews(doc, line_index, previews)
            continue
        component = _read_markdown_component_block(lines, line_index)
        if component is None:
            line_index = _unparsed_component_previews(doc, line_index, previews)
            continue
        _tag_name, raw, next_line_index = component
        if doc.mentions_result(line_index, next_line_index):
            source = "\n".join(lines[line_index:next_line_index])
            previews.extend(_component_previews(raw, source, doc.offsets[line_index]))
        line_index = next_line_index
    return previews


def _code_block_end(lines: list[str], line_index: int) -> int:
    # Only a bare fence at least as long as the opener closes the block.
    opener = _CODE_FENCE_REGEX.match(lines[line_index].strip())
    fence_length = len(opener.group(0)) if opener else 3
    closing = re.compile(f"^`{{{fence_length},}}$")
    next_line_index = line_index + 1
    while next_line_index < len(lines):
        if closing.match(lines[next_line_index].strip()):
            return next_line_index + 1
        next_line_index += 1
    return next_line_index


def _blockquote_previews(doc: _MarkdownLines, line_index: int, previews: list[_MarkdownResultPreview]) -> int:
    """Gate a run of quoted lines. The editor renders a quoted component as the component itself.

    Quote markers break the offsets, so a run that holds a preview is swapped whole for its
    unquoted text with every preview removed, which the editor renders as the same cells.
    """
    end = line_index
    while end < len(doc.lines) and doc.lines[end].strip().startswith(">"):
        end += 1
    if not doc.mentions_result(line_index, end):
        return end
    unquoted = "\n".join(_strip_blockquote_markers(line) for line in doc.lines[line_index:end])
    inner = _markdown_result_previews(unquoted)
    if inner:
        previews.append(
            _MarkdownResultPreview(
                run_ids=frozenset().union(*(preview.run_ids for preview in inner)),
                start=doc.offsets[line_index],
                end=doc.offsets[end - 1] + len(doc.lines[end - 1]),
                replacement=_splice(unquoted, inner),
            )
        )
    return end


def _strip_blockquote_markers(line: str) -> str:
    stripped = _BLOCKQUOTE_MARKER_REGEX.sub("", line.strip(), count=1)
    while stripped.strip().startswith(">"):
        stripped = _BLOCKQUOTE_MARKER_REGEX.sub("", stripped.strip(), count=1)
    return stripped


def _unparsed_component_previews(doc: _MarkdownLines, line_index: int, previews: list[_MarkdownResultPreview]) -> int:
    """Cover a component the parser gave up on, such as one past its size limit.

    The client renders it anyway, so its preview cannot be left ungated. Returns the next line to read.
    """
    start_match = _COMPONENT_START_REGEX.match(doc.lines[line_index].strip())
    if not start_match:
        return line_index + 1
    end_index = doc.next_close[line_index]
    if not doc.mentions_result(line_index, end_index + 1):
        return line_index + 1
    source = "\n".join(doc.lines[line_index : end_index + 1])
    raw = source.strip()
    found = None
    if raw.startswith("<") and raw.endswith("/>"):
        props_start = len(start_match.group(1)) + 1
        spans = _prop_spans(raw[props_start:-2], props_start)
        if spans is not None:
            found = _previews_from_spans(spans)
    previews.extend(_located_previews(found, raw, source, doc.offsets[line_index]))
    return end_index + 1


def _component_previews(raw: str, source: str, start: int) -> list[_MarkdownResultPreview]:
    match = _MARKDOWN_COMPONENT_TAG_REGEX.match(raw)
    spans = _prop_spans(match.group(2) or "", match.start(2)) if match else None
    return _located_previews(_previews_from_spans(spans) if spans is not None else None, raw, source, start)


def _located_previews(
    found: list[_MarkdownResultPreview] | None, raw: str, source: str, start: int
) -> list[_MarkdownResultPreview]:
    """Place previews found in `raw` onto the stored `source` that begins at `start`.

    `found` is None when the props could not be parsed. Then the whole component goes unless
    every run id written in it is readable, since text alone cannot say which run owns the result.
    """
    if found is None:
        run_ids = frozenset(_run_id({RUN_ID_PROP: match.group(1)}) for match in _UNPARSED_RUN_ID_REGEX.finditer(source))
        return [
            _MarkdownResultPreview(
                run_ids=run_ids or frozenset({None}), start=start, end=start + len(source), replacement=""
            )
        ]
    if not found:
        return []
    indent = len(source) - len(source.lstrip())
    if source.strip() == raw:
        return [
            _MarkdownResultPreview(
                run_ids=preview.run_ids,
                start=start + indent + preview.start,
                end=start + indent + preview.end,
                replacement="",
            )
            for preview in found
        ]
    # The scanner unescaped this component, so the stored text and `raw` differ.
    # Swap in the parsed form without its previews rather than splice offsets that do not line up.
    return [
        _MarkdownResultPreview(
            run_ids=found[0].run_ids, start=start, end=start + len(source), replacement=_splice(raw, found)
        )
    ]


def _previews_from_spans(spans: dict[str, list[_PropSpan]]) -> list[_MarkdownResultPreview]:
    # The editor keeps the last valid value of a repeated prop, but every `result` copy is cut.
    run_id_values = [span.value for span in spans.get(RUN_ID_PROP, []) if _is_markdown_notebook_prop_value(span.value)]
    run_id = _run_id({RUN_ID_PROP: run_id_values[-1]}) if run_id_values else None
    return [
        _MarkdownResultPreview(run_ids=frozenset({run_id}), start=span.start, end=span.end, replacement="")
        for span in spans.get(RESULT_PROP, [])
    ]


def _prop_spans(source: str, offset: int) -> dict[str, list[_PropSpan]] | None:
    """Parse props as `util._parse_markdown_component_props` does, and keep where each copy sits.

    A span starts at the whitespace before the prop name, so cutting it leaves the tag well formed.
    Matches at a position instead of slicing, so a large component parses in linear time.
    Returns None when the props do not parse to the end.
    """
    spans: dict[str, list[_PropSpan]] = {}
    index = 0
    while index < len(source):
        prop_start = index
        index = _skip_markdown_component_whitespace(source, index)
        if index >= len(source):
            break
        name_match = _PROP_NAME_REGEX.match(source, index)
        if not name_match:
            return None
        name = name_match.group(0)
        index = name_match.end()
        after_name = index
        index = _skip_markdown_component_whitespace(source, index)
        if index >= len(source) or source[index] != "=":
            spans.setdefault(name, []).append(_PropSpan(value=True, start=offset + prop_start, end=offset + after_name))
            continue
        index = _skip_markdown_component_whitespace(source, index + 1)
        if index < len(source) and source[index] in "'\"{":
            value, index = _read_markdown_component_prop_value(source, index)
        else:
            raw_match = _RAW_PROP_VALUE_REGEX.match(source, index)
            raw = raw_match.group(0) if raw_match else ""
            value, index = _parse_markdown_expression_value(raw), index + len(raw)
        spans.setdefault(name, []).append(_PropSpan(value=value, start=offset + prop_start, end=offset + index))
    return spans
