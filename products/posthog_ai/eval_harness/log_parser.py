"""Unified log accessor for sandboxed-eval scorers.

Wraps :func:`acp_log.parse_log` with a typed accessor API so scorers can ask
first-class questions ("was skill X called?", "give me every call to tool X
with input + result") instead of re-walking the flat message list with
ad-hoc helpers.

Pure data layer — no Braintrust, PostHog, or model dependency. Same
contract as ``acp_log`` so this is exercised by the same lightweight unit
test config.
"""

from __future__ import annotations

import json
import functools
from typing import Any

from pydantic import BaseModel, ConfigDict

from products.posthog_ai.backend.exec_commands import normalize_tool_name, parse_exec_command

from .acp_log import ParsedLog, parse_log

SKILL_TOOL_NAME = "Skill"
EXEC_TOOL_NAME = "exec"
EXECUTE_SQL_TOOL_NAME = "execute-sql"
MCP_TOOL_PREFIX = "mcp__"
QUERY_TOOL_PREFIX = "query-"
"""Prefix marking a typed query runner. The MCP server treats every ``query-*``
tool as a typed runner (see the ``query-run`` fallback in ``tools/exec.ts``),
so new runners are covered without an enumerated list going stale."""


def describe_tool_use(name: str | None, tool_input: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Resolve a raw ``tool_use`` name and input to the tool the agent actually invoked.

    Single-exec mode routes every PostHog tool through one ``exec`` call, so the raw
    name says ``exec`` for all of them and only the command string tells them apart.
    Falls back to the normalized raw name for command shapes that wrap no inner tool
    (``search``, ``tools``, ``schema``).
    """
    normalized = normalize_tool_name(name)
    if normalized == EXEC_TOOL_NAME:
        command = tool_input.get("command", "")
        if isinstance(command, str):
            unwrapped = parse_exec_command(command)
            if unwrapped is not None:
                return unwrapped
    return (normalized, tool_input)


class ToolCall(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    """Normalized tool name. ``mcp__x__y`` → ``y``; ``exec`` is unwrapped to the
    inner tool when the command shape is recognised (see ``is_exec_unwrapped``)."""

    input: dict[str, Any]
    """Tool input arguments. For unwrapped exec calls this is the parsed JSON
    payload from ``call <tool> <json>``."""

    output: str
    """Tool result content as a string. Dict outputs are ``json.dumps``-ed
    upstream by the ACP parser."""

    is_error: bool
    """True when the paired ``tool_result`` had ``is_error: true`` OR when no
    result was captured (unpaired tool_use)."""

    call_id: str
    position: int
    """Index of the enclosing assistant message in the flat message list —
    preserves chronological order across calls."""

    raw_name: str
    """Tool name before normalisation / exec-unwrapping (the on-the-wire name)."""

    is_exec_unwrapped: bool
    """True when this entry was synthesised from an ``exec`` call's command."""

    requested_output_format: str | None = None
    """The ``output_format`` value the agent passed on the ``exec`` call sibling
    to ``command``. ``"json"`` opts into raw-JSON output (suitable for
    Python/Bash post-processing); ``"optimized"`` or ``None`` is the default
    token-efficient view. ``None`` for non-``exec`` calls and for unwrapped
    discovery commands. See ``services/mcp/src/tools/exec.ts`` for the schema."""

    sequence: int
    """Zero-based order of the call across the run, skill calls included. Unlike ``position``,
    parallel calls in one assistant message get distinct values."""

    started_at: str = ""
    """ISO timestamp of the ``tool_call`` line."""

    ended_at: str = ""
    """ISO timestamp of the terminal ``tool_call_update`` line. Empty when the call never finished."""

    @property
    def server(self) -> str | None:
        """MCP server name from an ``mcp__<server>__<tool>`` raw name, ``None`` for built-in tools."""
        if not self.raw_name.startswith(MCP_TOOL_PREFIX):
            return None
        server, separator, _ = self.raw_name[len(MCP_TOOL_PREFIX) :].partition("__")
        return server if separator else None


def is_answer_query_tool(name: str) -> bool:
    """True when a tool produces a query result that can answer the user's question.

    The typed ``query-*`` runners (trends, funnel, retention, stickiness,
    lifecycle, paths, web analytics, llm-trace, and their ``-actors``
    variants) and arbitrary ``execute-sql`` are the answer-producing tools.
    Discovery, schema, and skill calls (``ToolSearch``, ``read-data-schema``,
    bare ``exec``) are intermediary: they run constantly in a healthy run and
    never count as the answer.
    """
    return name == EXECUTE_SQL_TOOL_NAME or name.startswith(QUERY_TOOL_PREFIX)


def is_schema_discovery_call(call: ToolCall) -> bool:
    """True when an ``execute-sql`` call is a catalog lookup rather than an answer query.

    The MCP instructions make catalog lookups mandatory and route them through
    ``execute-sql`` against ``system.information_schema.*``: table and column
    discovery (``sections/schema-discovery.md``), the metric catalog
    (``products/data_catalog/mcp/instructions/metric-discovery.md``), and join validation
    (``sections/catalog-trust-discovery.md``). Those calls land in the same
    ``execute-sql`` call list as the query that answers the user, so a scorer
    that grades SQL usage must drop them first, otherwise it grades the
    instructions the agent was told to follow instead of the route it chose.

    Non-``execute-sql`` calls are never discovery, so callers can apply this to
    a mixed call list.
    """
    if call.name != EXECUTE_SQL_TOOL_NAME:
        return False
    query = call.input.get("query")
    return isinstance(query, str) and "information_schema" in query.lower()


class SkillCall(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    """Skill name extracted from the ``Skill`` tool's ``input.skill`` field."""

    args: str | None = None
    """Optional ``input.args`` string."""

    call_id: str
    output: str
    is_error: bool
    position: int


class LogParser:
    """Public log accessor for scorers, built from raw ACP JSONL.

    Internally delegates to :func:`acp_log.parse_log` and indexes the
    resulting flat message list. Cheap to construct repeatedly per scorer
    if needed — most scorers will hold one instance.
    """

    def __init__(self, raw_log: str, *, initial_prompt: str = "") -> None:
        self._load(parse_log(raw_log, initial_prompt=initial_prompt), initial_prompt)

    @classmethod
    def from_parsed_log(cls, parsed: ParsedLog, *, initial_prompt: str = "") -> LogParser:
        """Wrap a log that is already parsed, so a caller that holds a ``ParsedLog`` does not parse it again."""
        parser = cls.__new__(cls)
        parser._load(parsed, initial_prompt)
        return parser

    def _load(self, parsed: ParsedLog, initial_prompt: str) -> None:
        self._parsed = parsed
        self._messages = parsed.messages
        self._initial_prompt = initial_prompt
        self._tool_results = _index_tool_results(self._messages)
        self._tool_use_positions = _index_tool_use_positions(self._messages)

    @classmethod
    def cached(cls, raw_log: str, initial_prompt: str = "") -> LogParser:
        """Return a shared parser for ``(raw_log, initial_prompt)``, parsed once.

        Every deterministic scorer runs against the same per-case log, so
        without memoization one case gets parsed ~10 times. The public getters
        are read-only, so scorers can safely share a single instance. The
        cache key hashes the raw log once, which is far cheaper than reparsing.
        """
        return _cached_parser(raw_log, initial_prompt)

    def was_skill_called(self, name: str) -> bool:
        return any(call.name == name for call in self._iter_skill_calls())

    def get_skill_calls(self, name: str | None = None) -> list[SkillCall]:
        return [call for call in self._iter_skill_calls() if name is None or call.name == name]

    def get_tool_calls(self, name: str | None = None, *, include_skills: bool = False) -> list[ToolCall]:
        """Tool calls in log order. ``Skill`` calls are left out unless ``include_skills`` is set."""
        calls: list[ToolCall] = []
        for sequence, (tool_use, position) in enumerate(self._iter_tool_uses()):
            raw_name = str(tool_use.get("name") or "")
            if raw_name == SKILL_TOOL_NAME and not include_skills:
                continue
            normalized = normalize_tool_name(raw_name)
            tool_input = tool_use.get("input")
            if not isinstance(tool_input, dict):
                tool_input = {}
            tool_call = self._build_tool_call(
                tool_use=tool_use,
                raw_name=raw_name,
                normalized=normalized,
                tool_input=tool_input,
                position=position,
                sequence=sequence,
            )
            if name is None or tool_call.name == name:
                calls.append(tool_call)
        return calls

    def get_final_agent_message(self) -> str | None:
        for msg in reversed(self._messages):
            if msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            texts = [
                block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
            ]
            joined = "\n".join(t for t in texts if t)
            if joined:
                return joined
        return None

    def get_user_prompt(self) -> str:
        for msg in self._messages:
            if msg.get("role") != "user":
                continue
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "")
                        if text:
                            return text
        return self._initial_prompt

    def _iter_skill_calls(self) -> list[SkillCall]:
        calls: list[SkillCall] = []
        for tool_use, position in self._iter_tool_uses():
            if tool_use.get("name") != SKILL_TOOL_NAME:
                continue
            tool_input = tool_use.get("input") if isinstance(tool_use.get("input"), dict) else {}
            assert isinstance(tool_input, dict)
            skill_name = tool_input.get("skill")
            if not isinstance(skill_name, str) or not skill_name:
                continue
            args = tool_input.get("args")
            args_str = args if isinstance(args, str) else None
            call_id = str(tool_use.get("id") or "")
            output, is_error = self._lookup_result(call_id)
            calls.append(
                SkillCall(
                    name=skill_name,
                    args=args_str,
                    call_id=call_id,
                    output=output,
                    is_error=is_error,
                    position=position,
                )
            )
        return calls

    def _iter_tool_uses(self):
        for idx, msg in enumerate(self._messages):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    yield block, idx

    def _build_tool_call(
        self,
        *,
        tool_use: dict[str, Any],
        raw_name: str,
        normalized: str,
        tool_input: dict[str, Any],
        position: int,
        sequence: int,
    ) -> ToolCall:
        call_id = str(tool_use.get("id") or "")
        if normalized == EXEC_TOOL_NAME:
            command = tool_input.get("command", "")
            if isinstance(command, str):
                unwrapped = parse_exec_command(command)
                if unwrapped is not None:
                    inner_name, inner_input = unwrapped
                    output_format = tool_input.get("output_format")
                    requested_output_format = output_format if isinstance(output_format, str) else None
                    output, is_error = self._lookup_result(call_id)
                    return ToolCall(
                        name=inner_name,
                        input=inner_input,
                        output=output,
                        is_error=is_error,
                        call_id=call_id,
                        position=position,
                        sequence=sequence,
                        raw_name=raw_name,
                        is_exec_unwrapped=True,
                        requested_output_format=requested_output_format,
                        **self._timing_fields(call_id),
                    )
        output, is_error = self._lookup_result(call_id)
        return ToolCall(
            name=normalized,
            input=tool_input,
            output=output,
            is_error=is_error,
            call_id=call_id,
            position=position,
            sequence=sequence,
            raw_name=raw_name,
            is_exec_unwrapped=False,
            **self._timing_fields(call_id),
        )

    def _timing_fields(self, call_id: str) -> dict[str, Any]:
        timing = self._parsed.tool_timings.get(call_id) if call_id else None
        if timing is None:
            return {}
        return {"started_at": timing.started_at, "ended_at": timing.ended_at}

    def _lookup_result(self, call_id: str) -> tuple[str, bool]:
        if not call_id:
            return ("", True)
        result = self._tool_results.get(call_id)
        if result is None:
            return ("", True)
        content = result.get("content")
        output = content if isinstance(content, str) else (json.dumps(content) if content is not None else "")
        return (output, bool(result.get("is_error", False)))


@functools.lru_cache(maxsize=32)
def _cached_parser(raw_log: str, initial_prompt: str) -> LogParser:
    return LogParser(raw_log, initial_prompt=initial_prompt)


def _index_tool_results(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_result":
                continue
            call_id = block.get("tool_use_id")
            if isinstance(call_id, str) and call_id:
                by_id[call_id] = block
    return by_id


def _index_tool_use_positions(messages: list[dict[str, Any]]) -> dict[str, int]:
    positions: dict[str, int] = {}
    for idx, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                call_id = block.get("id")
                if isinstance(call_id, str) and call_id and call_id not in positions:
                    positions[call_id] = idx
    return positions
