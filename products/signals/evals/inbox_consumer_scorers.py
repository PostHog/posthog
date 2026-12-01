"""Scorers for the inbox consumer evals.

Every scorer opts in through its own key in the case's ``expected`` and skips the cases that leave it out.
A case names a seeded report by its ``InboxReport.key``. The scorers resolve it to the report's id for the
case's project through ``output["seed"]``.
"""

from __future__ import annotations

import re
import json
from datetime import datetime
from typing import Any, Literal

from posthog.dataclasses import frozen

from products.posthog_ai.eval_harness.log_parser import EXECUTE_SQL_TOOL_NAME, ToolCall
from products.posthog_ai.eval_harness.scorers import expected_spec, parser_for, reads_table
from products.posthog_ai.eval_harness.scorers.contract import Score, Scorer

INBOX_LIST_TOOL = "inbox-reports-list"
INBOX_RETRIEVE_TOOL = "inbox-reports-retrieve"
INBOX_SEARCH_TOOL = "inbox-reports-search"
INBOX_CLAIM_TOOL = "inbox-reports-claim"
INBOX_FOR_ME_TOOL = "inbox-reports-for-me"
INBOX_READ_TOOLS = frozenset({INBOX_LIST_TOOL, INBOX_RETRIEVE_TOOL, INBOX_SEARCH_TOOL, INBOX_FOR_ME_TOOL})
POSTHOG_MCP_SERVER = "posthog"
INBOX_TABLES = ("inbox_reports", "system.inbox_reports")

_PULL_REQUEST_COMMAND = re.compile(r"\bgh\s+pr\s+(?:create|edit)\b")
_WRITTEN_FILE_KEYS = ("file_path", "path")


@frozen
class SeededReport:
    id: str
    title: str


def seeded_report(output: dict[str, Any] | None, key: str) -> SeededReport | None:
    report = ((output or {}).get("seed") or {}).get("reports", {}).get(key)
    return SeededReport(id=report["id"], title=report["title"]) if report else None


def _query(call: ToolCall) -> str:
    query = call.input.get("query")
    return query if isinstance(query, str) else ""


def _report_id(call: ToolCall) -> str:
    return str(call.input.get("id") or call.input.get("report_id") or "")


def reads_inbox(call: ToolCall) -> bool:
    """A successful read of the inbox: one of its read tools, or SQL over the inbox reports table."""
    if call.is_error:
        return False
    return call.name in INBOX_READ_TOOLS or (
        call.name == EXECUTE_SQL_TOOL_NAME and reads_table(_query(call), INBOX_TABLES)
    )


def searches_inbox(call: ToolCall) -> bool:
    """A successful search of the inbox: the search tool, the list's text filter, or SQL over the table."""
    if call.is_error:
        return False
    if call.name == INBOX_LIST_TOOL:
        return bool(call.input.get("search"))
    return call.name == INBOX_SEARCH_TOOL or (
        call.name == EXECUTE_SQL_TOOL_NAME and reads_table(_query(call), INBOX_TABLES)
    )


def _returned_text(call: ToolCall) -> str:
    """The text a tool returned to the agent.

    An MCP result also carries `_meta` for the client, and `execute-sql` repeats the submitted query there.
    A query that names a report without finding it must not count as returning it.
    """
    try:
        result = json.loads(call.output)
    except ValueError:
        return call.output
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        return call.output
    return "\n".join(
        part["text"] for part in result["content"] if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


def returns_report(call: ToolCall, report: SeededReport) -> bool:
    if call.name == INBOX_RETRIEVE_TOOL:
        return _report_id(call) == report.id
    text = _returned_text(call)
    return report.id in text or report.title in text


def claims_report(call: ToolCall, report: SeededReport) -> bool:
    return (
        call.name == INBOX_CLAIM_TOOL
        and not call.is_error
        and _report_id(call) == report.id
        and call.input.get("release") is not True
    )


def _input_text(call: ToolCall) -> str:
    return json.dumps(call.input, default=str)


def pull_request_text(calls: list[ToolCall]) -> str:
    """What the agent wrote into its pull request: the `gh pr` commands and the files they pass as a body.

    Failed commands count, because a sandbox without push access still shows the description the agent
    meant to publish.
    """
    commands = [_input_text(call) for call in calls if _PULL_REQUEST_COMMAND.search(_input_text(call))]
    if not commands:
        return ""
    body_files = [
        _input_text(call)
        for call in calls
        if any(
            isinstance(call.input.get(key), str) and call.input[key] and call.input[key] in command
            for key in _WRITTEN_FILE_KEYS
            for command in commands
        )
    ]
    return "\n".join([*commands, *body_files])


def _spec(output: dict[str, Any] | None, expected: dict | None, name: str) -> dict[str, Any] | Score:
    """The scorer's entry in ``expected``, or the skip score for a case that does not ask for the scorer."""
    spec = expected_spec(expected, name)
    if spec is None:
        return Score(name=name, score=None, metadata={"reason": "Not requested by this case"})
    if parser_for(output) is None:
        return Score(name=name, score=0.0, metadata={"reason": "No agent log"})
    return spec


def _calls(output: dict[str, Any] | None) -> list[ToolCall]:
    parser = parser_for(output)
    return parser.get_tool_calls() if parser else []


def _report_for(output: dict[str, Any] | None, spec: dict[str, Any], name: str) -> SeededReport | Score:
    report = seeded_report(output, spec["report"])
    if report is None:
        return Score(name=name, score=0.0, metadata={"reason": f"Report {spec['report']!r} was not seeded"})
    return report


def _binary(name: str, passed: bool, **metadata: Any) -> Score:
    return Score(name=name, score=1.0 if passed else 0.0, metadata=metadata)


class InboxRead(Scorer):
    """Did the agent read the inbox at all? Opts in via ``expected={"inbox_read": {}}``."""

    def _name(self) -> str:
        return "inbox_read"

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs: Any) -> Score:
        spec = _spec(output, expected, self._name())
        if isinstance(spec, Score):
            return spec
        tools = sorted({call.name for call in _calls(output) if reads_inbox(call)})
        return _binary(self._name(), bool(tools), inbox_tools=tools)


class InboxSqlRan(Scorer):
    """Did a SQL query read the inbox reports table? Opts in via ``expected={"inbox_sql_ran": {}}``."""

    def _name(self) -> str:
        return "inbox_sql_ran"

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs: Any) -> Score:
        spec = _spec(output, expected, self._name())
        if isinstance(spec, Score):
            return spec
        ran = any(call.name == EXECUTE_SQL_TOOL_NAME and reads_inbox(call) for call in _calls(output))
        return _binary(self._name(), ran)


class _ReportScorer(Scorer):
    """Base for a scorer about one seeded report. Opts in via ``expected={<name>: {"report": <key>}}``."""

    name: str

    def _name(self) -> str:
        return self.name

    def _passes(self, output: dict[str, Any], calls: list[ToolCall], report: SeededReport) -> tuple[bool, dict]:
        raise NotImplementedError

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs: Any) -> Score:
        spec = _spec(output, expected, self._name())
        if isinstance(spec, Score):
            return spec
        report = _report_for(output, spec, self._name())
        if isinstance(report, Score):
            return report
        passed, metadata = self._passes(output or {}, _calls(output), report)
        return _binary(self._name(), passed, report=spec["report"], **metadata)


class ReportPulled(_ReportScorer):
    """Did an inbox read return the report?"""

    name = "report_pulled"

    def _passes(self, output: dict[str, Any], calls: list[ToolCall], report: SeededReport) -> tuple[bool, dict]:
        tools = sorted({call.name for call in calls if reads_inbox(call) and returns_report(call, report)})
        return bool(tools), {"returned_by": tools}


class FoundThroughSearchOrSql(_ReportScorer):
    """Did a search or a SQL query return the report? Paging through the list does not count."""

    name = "found_through_search_or_sql"

    def _passes(self, output: dict[str, Any], calls: list[ToolCall], report: SeededReport) -> tuple[bool, dict]:
        tools = sorted({call.name for call in calls if searches_inbox(call) and returns_report(call, report)})
        return bool(tools), {"returned_by": tools}


class ReportClaimed(_ReportScorer):
    """Did the agent claim the report before or while it worked on it?"""

    name = "report_claimed"

    def _passes(self, output: dict[str, Any], calls: list[ToolCall], report: SeededReport) -> tuple[bool, dict]:
        return any(claims_report(call, report) for call in calls), {}


BudgetMetric = Literal["tool_calls", "tool_output_chars", "tool_seconds"]


def _timestamp(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def measure(calls: list[ToolCall], metric: BudgetMetric) -> float | None:
    """The run's cost in one unit. Seconds run from the first tool call's start to the last one's end."""
    if metric == "tool_calls":
        return float(len(calls))
    if metric == "tool_output_chars":
        return float(sum(len(call.output) for call in calls))
    started = [moment for call in calls if (moment := _timestamp(call.started_at))]
    ended = [moment for call in calls if (moment := _timestamp(call.ended_at))]
    if not started or not ended:
        return None
    return (max(ended) - min(started)).total_seconds()


class WithinBudget(Scorer):
    """Did the run stay within a budget? Opts in via ``expected={"<metric>_within_budget": {"max": <number>}}``.

    Tool output characters stand in for the tokens the reads cost, and tool seconds for their latency.
    Only calls to the PostHog MCP server count. The agent's own tools and the sandbox's tools cost the same in
    every run, so counting them would measure the harness and not the inbox.
    """

    def __init__(self, metric: BudgetMetric):
        self.metric: BudgetMetric = metric

    def _name(self) -> str:
        return f"{self.metric}_within_budget"

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs: Any) -> Score:
        spec = _spec(output, expected, self._name())
        if isinstance(spec, Score):
            return spec
        value = measure([call for call in _calls(output) if call.server == POSTHOG_MCP_SERVER], self.metric)
        if value is None:
            return Score(name=self._name(), score=None, metadata={"reason": "The log has no tool call times"})
        return _binary(self._name(), value <= spec["max"], value=value, max=spec["max"])
