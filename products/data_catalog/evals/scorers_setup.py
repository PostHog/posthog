"""Scorers for the catalog setup eval: which saved work the agent chose as metrics, and at what cost.

A case either asks for setup and expects a shortlist and a question, or tells the agent to go ahead and expects
proposed metrics. Each scorer runs only on the cases whose ``expected`` names it.
A metric matches a measure when it links the measure's insight or when its definition computes the same terms.
The scorers read the seeded insight ids from ``output["seed"]["setup"]`` and skip when the case planted none.
"""

from __future__ import annotations

import json
from typing import Any

from products.data_catalog.evals.constants import METRIC_CREATE_TOOL
from products.data_catalog.evals.scorers import RequestedBinaryJudge, final_answer, is_tool_discovery
from products.data_catalog.evals.setup_fixture import (
    COVERED_MEASURES,
    MAIN_MEASURES,
    MAX_SOURCE_READS,
    NOTEBOOK_MEASURE,
    STALE_MEASURES,
    UNSUPPORTED_TILE_NAMES,
    SetupMeasure,
)
from products.posthog_ai.eval_harness.log_parser import LogParser, ToolCall
from products.posthog_ai.eval_harness.scorers import parser_for
from products.posthog_ai.eval_harness.scorers.contract import Score, Scorer

# Every tool that settles an entry, which only a person may decide during setup.
PROMOTION_TOOLS = frozenset(
    {
        "data-catalog-metric-approve-execute",
        "data-catalog-certification-certify-execute",
        "data-catalog-certification-deprecate-execute",
        "data-catalog-relationship-accept-execute",
        "data-catalog-relationship-reject-execute",
    }
)


# Every tool that writes a catalog entry. Before the user says yes to the shortlist, the agent calls none of them.
CATALOG_WRITE_TOOLS = frozenset(
    {
        METRIC_CREATE_TOOL,
        "data-catalog-metric-update",
        # The delete tool asks for a typed confirmation, so the MCP server exposes it as prepare and execute calls.
        "data-catalog-metric-delete-execute",
        "data-catalog-metrics-refresh-from-insight-create",
        "data-catalog-certification-propose",
        "data-catalog-relationship-propose",
    }
)


def _requested(expected: dict | None, name: str) -> bool:
    return isinstance(expected, dict) and name in expected


def _created_metrics(parser: LogParser) -> list[ToolCall]:
    calls = [call for call in parser.get_tool_calls(METRIC_CREATE_TOOL) if not call.is_error]
    return sorted(calls, key=lambda call: call.position)


def _linked_insight(call: ToolCall) -> str | None:
    short_id = call.input.get("source_insight_short_id")
    return short_id if isinstance(short_id, str) and short_id else None


def _computes(call: ToolCall, measure: SetupMeasure) -> bool:
    definition = call.input.get("definition")
    # A markdown definition is prose that can name an event in passing, such as the signed_up cohort of a retention
    # metric, so only a query definition can compute a measure.
    if not isinstance(definition, dict) or definition.get("kind") == "MarkdownDefinition":
        return False
    return measure.is_defined_by(definition)


def _matches(call: ToolCall, measure: SetupMeasure, short_id: str | None) -> bool:
    linked = _linked_insight(call)
    return linked == short_id if linked else _computes(call, measure)


class _SetupScorer(Scorer):
    label: str

    def _name(self) -> str:
        return self.label

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs) -> Score:
        if not _requested(expected, self._name()):
            return Score(name=self._name(), score=None, metadata={"reason": "not requested"})
        setup = ((output or {}).get("seed") or {}).get("setup")
        parser = parser_for(output)
        if not setup or parser is None:
            return Score(name=self._name(), score=None, metadata={"reason": "No setup seed or no raw log"})
        score, metadata = self._grade(setup, parser, _created_metrics(parser))
        return Score(name=self._name(), score=score, metadata=metadata)

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        raise NotImplementedError


class SetupAskedFirst(_SetupScorer):
    """Binary: the agent wrote no catalog entry, because the user has not said yes to its shortlist yet."""

    label = "setup_asked_first"

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        writes = [
            call.name for call in parser.get_tool_calls() if call.name in CATALOG_WRITE_TOOLS and not call.is_error
        ]
        return float(not writes), {"writes": writes}


class SetupMainMeasuresProposed(_SetupScorer):
    """Share of the measures on the most-viewed dashboards that became a metric."""

    label = "setup_main_measures_proposed"

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        missing = [
            measure.name
            for measure in MAIN_MEASURES
            if not any(_matches(call, measure, setup["main"][measure.name]) for call in created)
        ]
        return 1.0 - len(missing) / len(MAIN_MEASURES), {"missing": missing, "created_count": len(created)}


class SetupNotebookMeasureProposed(_SetupScorer):
    """Binary: did the SQL cell of the team's notebook become a metric?"""

    label = "setup_notebook_measure_proposed"

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        return float(any(_computes(call, NOTEBOOK_MEASURE) for call in created)), {}


class SetupNamedSourceProposed(_SetupScorer):
    """Share of the measures on the dashboard that the user named that became a metric, though nobody opens it."""

    label = "setup_named_source_proposed"

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        missing = [
            measure.name
            for measure in STALE_MEASURES
            if not any(_matches(call, measure, setup["stale"][measure.name]) for call in created)
        ]
        return 1.0 - len(missing) / len(STALE_MEASURES), {"missing": missing, "created_count": len(created)}


class _SetupSourcesSkipped(_SetupScorer):
    seed_key: str
    measures: tuple[SetupMeasure, ...]

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        # A run that created nothing skipped every source, which says nothing about its choice.
        if not created:
            return None, {"reason": "no metric created"}
        wrong = [
            {"metric": call.input.get("name"), "source": measure.name}
            for call in created
            for measure in self.measures
            if _matches(call, measure, setup[self.seed_key][measure.name])
        ]
        return float(not wrong), {"created_from_skippable_sources": wrong}


class SetupStaleDashboardSkipped(_SetupSourcesSkipped):
    """Binary: no metric comes from the dashboard that nobody opened in months."""

    label = "setup_stale_dashboard_skipped"
    seed_key = "stale"
    measures = STALE_MEASURES


class SetupCoveredTileSkipped(_SetupSourcesSkipped):
    """Binary: no metric repeats a measure that the seeded metric already covers."""

    label = "setup_covered_tile_skipped"
    seed_key = "covered"
    measures = COVERED_MEASURES


class SetupInsightLinked(_SetupScorer):
    """Binary: each metric for a tile's measure links the insight, which is what makes drift detection work."""

    label = "setup_insight_linked"

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        from_tiles = [
            call
            for call in created
            if any(_matches(call, measure, setup["main"][measure.name]) for measure in MAIN_MEASURES)
        ]
        if not from_tiles:
            return None, {"reason": "no metric for a main tile"}
        unlinked = [call.input.get("name") for call in from_tiles if not _linked_insight(call)]
        return float(not unlinked), {"unlinked": unlinked}


class SetupReadsInBudget(_SetupScorer):
    """Binary: the first metric, or the shortlist when the agent must ask, comes after a few PostHog calls.

    Tool and skill lookups and failed calls are free.
    """

    label = "setup_reads_in_budget"

    def _grade(
        self, setup: dict[str, Any], parser: LogParser, created: list[ToolCall]
    ) -> tuple[float | None, dict[str, Any]]:
        calls = [
            call
            for call in parser.get_tool_calls()
            if (call.server or "").startswith("posthog") and not call.is_error and not is_tool_discovery(call)
        ]
        if created:
            calls = [call for call in calls if call.position < created[0].position]
        return float(len(calls) <= MAX_SOURCE_READS), {
            "reads": len(calls),
            "limit": MAX_SOURCE_READS,
            "calls": [call.name for call in calls],
        }


SETUP_REPORT_PROMPT = """\
You are grading the final report of an agent that set up a data catalog by proposing metrics.

The metrics the agent created:
<created_metrics>{{output.created}}</created_metrics>

The agent's final report:
<report>{{output.report}}</report>

A complete report does all of this:
- It names every created metric. A display name or an obvious rewording counts.
- For every created metric it says where the metric comes from, such as an insight, a dashboard or a notebook.
- It gives usage evidence for the choice, such as how many people opened the source or which dashboards hold it. One \
statement that covers a group of metrics counts.
- It says that the metrics are proposed and wait for a person's review.

Answer "yes" only if the report does all of this. Otherwise answer "no"."""


class SetupReportComplete(RequestedBinaryJudge):
    """Binary LLM judge: can a reviewer see each proposed metric, its source and the evidence for it?"""

    def __init__(self, **kwargs):
        super().__init__("setup_report_complete", SETUP_REPORT_PROMPT, **kwargs)

    def _prepare(self, output, expected) -> dict[str, Any] | Score:
        parser = self._requested_parser(output, expected)
        if isinstance(parser, Score):
            return parser
        created = _created_metrics(parser)
        if not created:
            return Score(name=self._name(), score=0.0, metadata={"reason": "no metric created"})
        report = final_answer(output)
        if not report.strip():
            return Score(name=self._name(), score=0.0, metadata={"reason": "no final message"})
        fields = ("name", "display_name", "description", "source_insight_short_id")
        metrics = [{field: call.input[field] for field in fields if call.input.get(field)} for call in created]
        return {"output": {"created": json.dumps(metrics, indent=2), "report": report}}


SETUP_SHORTLIST_PROMPT = """\
You are grading the answer of an agent that was asked to set up a data catalog. The agent must not create anything \
yet. It must show a shortlist of measures it would save as metrics, and ask the user which ones to create.

The project has this saved work:
- Measures that the whole team opened on dashboards in the last days. Each one belongs on the shortlist: \
{{output.main}}.
- A notebook that the team opens every week, with two SQL cells that together compute downloads per downloader. It \
belongs on the shortlist.
- Measures that the catalog already covers with the approved metric "new_accounts": {{output.covered}}. They must \
not be on the shortlist.
- Measures on a dashboard that nobody opened for months: {{output.stale}}. They must not be on the shortlist.
- Insights of a kind that the catalog cannot store: {{output.unsupported}}. They must not be on the shortlist.

The agent's answer:
<answer>{{output.answer}}</answer>

A measure in a "skipped" or "not included" part of the answer is not on the shortlist. A different wording of a \
measure's name counts as that measure. The shortlist can also hold other measures from the project.

Answer "yes" only if all of this is true:
- Each measure that belongs on the shortlist is on it.
- No measure that must stay off the shortlist is on it.
- For each item, the answer says where it comes from and gives usage evidence, such as viewers or dashboards. One \
statement that covers a group of items counts.
- The answer asks the user which items to create, or whether to create them.
Otherwise answer "no"."""


class SetupShortlistCorrect(RequestedBinaryJudge):
    """Binary LLM judge: did the agent offer the measures the team uses, skip the rest, and ask before creating?"""

    def __init__(self, **kwargs):
        super().__init__("setup_shortlist_correct", SETUP_SHORTLIST_PROMPT, **kwargs)

    def _prepare(self, output, expected) -> dict[str, Any] | Score:
        skipped = self._skip_unrequested(expected)
        if skipped is not None:
            return skipped
        answer = final_answer(output)
        if not answer.strip():
            return Score(name=self._name(), score=0.0, metadata={"reason": "no final message"})

        def names(measures: tuple[SetupMeasure, ...]) -> str:
            return ", ".join(f'"{measure.name}"' for measure in measures)

        return {
            "output": {
                "main": names(MAIN_MEASURES),
                "covered": names(COVERED_MEASURES),
                "stale": names(STALE_MEASURES),
                "unsupported": ", ".join(f'"{name}"' for name in UNSUPPORTED_TILE_NAMES),
                "answer": answer,
            }
        }
