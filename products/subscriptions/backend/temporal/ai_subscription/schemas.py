import re
import html
from dataclasses import dataclass
from typing import Literal, Optional
from urllib.parse import unquote

from markdown_it import MarkdownIt
from pydantic import BaseModel, Field

from posthog.schema import ChartDisplayType

from products.subscriptions.backend.logic.subscription_utils import MAX_INSIGHTS

# Hard cap on AI report query-plan steps — the contract the schema validator, planner prompt, and
# synthesis result budget all key off. Named once here so they can't silently drift apart.
MAX_QUERY_PLAN_STEPS = 25

# Bound to the dashboard subscription insight cap so the two kinds of subscription report
# show the same number of pictures.
MAX_CHARTS_PER_REPORT = MAX_INSIGHTS
MIN_CHART_IMPORTANCE = 1
MAX_CHART_IMPORTANCE = 5
MAX_CHART_SERIES = 4
MIN_CHART_ROWS = 3
MIN_CHART_CATEGORIES = 2
MAX_CHART_CATEGORIES = 25
MAX_CHART_TITLE_LENGTH = 80

CONTINUOUS_CHART_DISPLAYS = frozenset({ChartDisplayType.ACTIONS_LINE_GRAPH, ChartDisplayType.ACTIONS_AREA_GRAPH})
ALLOWED_CHART_DISPLAYS: frozenset[str] = CONTINUOUS_CHART_DISPLAYS | {ChartDisplayType.ACTIONS_BAR}


class StepChart(BaseModel):
    """A chart the planner asked for.

    Carries no bounds constraints on purpose. It is part of QueryPlan, so a bound here would fail
    the whole plan over one bad chart. `validate_chart` enforces the limits, where a violation
    costs only the picture.
    """

    display: str = Field(
        ...,
        description=f"How to draw the chart. One of: {', '.join(sorted(ALLOWED_CHART_DISPLAYS))}.",
    )
    title: Optional[str] = Field(
        None,
        description=f"Short label shown above the chart, at most {MAX_CHART_TITLE_LENGTH} characters.",
    )
    importance: int = Field(
        MIN_CHART_IMPORTANCE,
        description=(
            f"How much this chart matters to the reader, {MIN_CHART_IMPORTANCE} to "
            f"{MAX_CHART_IMPORTANCE}, with {MAX_CHART_IMPORTANCE} the most important. "
            f"A report shows every chart you ask for, up to {MAX_CHARTS_PER_REPORT}. Only when you "
            "ask for more than that are the lowest scores dropped, so score honestly."
        ),
    )
    x_column: str = Field(
        ...,
        description=(
            "The column to spread the chart along the bottom, named by its SELECT alias. "
            "Usually a day or a category name."
        ),
    )
    y_columns: list[str] = Field(
        ...,
        description=(
            "The columns to draw as lines or bars, named by their SELECT aliases. Each one must "
            f"hold numbers. At most {MAX_CHART_SERIES}."
        ),
    )


class QueryPlanStep(BaseModel):
    description: str = Field(..., max_length=500, description="One-sentence rationale for running this query.")
    query_type: Literal["hogql"] = Field("hogql", description="MVP: always 'hogql'.")
    hogql: str = Field(..., max_length=5000, description="A HogQL SELECT statement scoped to the team's events.")
    chart: Optional[StepChart] = Field(None, description="Set when this step's result is worth showing as a chart.")


class QueryPlan(BaseModel):
    overall_intent: str = Field(
        ...,
        max_length=500,
        description="Plain-English summary of what the report will tell the user.",
    )
    steps: list[QueryPlanStep] = Field(..., min_length=1, max_length=MAX_QUERY_PLAN_STEPS)


# `{{id}}`, or `{{id:N}}` for a number shown with exactly N decimal places.
TEMPLATE_SLOT_TOKEN = re.compile(r"\{\{(?P<id>[a-z][a-z0-9_]{0,59})(?::(?P<places>[0-6]))?\}\}")


def parse_slot_token(match: re.Match[str]) -> tuple[str, Optional[int]]:
    places = match.group("places")
    return match.group("id"), int(places) if places else None


@dataclass(frozen=True)
class SlotMarkdownContext:
    """Start offsets of the slot tokens that Markdown reads as code, or as part of a link destination."""

    in_code: frozenset[int]
    in_link_destination: frozenset[int]


def slot_markdown_contexts(layout: str) -> SlotMarkdownContext:
    # A code span can run across lines, so only a parse of the whole layout knows where one is.
    starts = [match.start() for match in TEMPLATE_SLOT_TOKEN.finditer(layout)]
    counter = iter(range(len(starts)))
    # The delimiter must not occur in the layout, even as an entity or a percent escape, or the layout's own
    # text could pose as another slot's marker. A private-use character parses like a letter, so the marker
    # joins the word around it as the slot would.
    taken = set(layout) | set(html.unescape(layout)) | set(unquote(layout))
    delimiter = next(chr(code) for code in range(0xE000, 0xF900) if chr(code) not in taken)
    sentinel = re.compile(f"{delimiter}(\\d+){delimiter}")
    marked = TEMPLATE_SLOT_TOKEN.sub(lambda _: f"{delimiter}{next(counter)}{delimiter}", layout)
    env: dict = {}
    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(marked, env)
    code: list[str] = []
    destinations: list[str] = [str(reference.get("href", "")) for reference in env.get("references", {}).values()]
    for token in tokens:
        if token.type in ("fence", "code_block"):
            code.append(token.content)
        for child in token.children or ():
            if child.type == "code_inline":
                code.append(child.content)
            elif child.type in ("link_open", "image"):
                destinations.append(str(child.attrs.get("href") or child.attrs.get("src") or ""))

    def offsets(texts: list[str]) -> frozenset[int]:
        indexes = {int(index) for text in texts for index in sentinel.findall(text)}
        return frozenset(starts[index] for index in indexes if index < len(starts))

    # The parser percent-encodes a destination's non-ASCII characters, the delimiter among them.
    return SlotMarkdownContext(
        in_code=offsets(code), in_link_destination=offsets([unquote(destination) for destination in destinations])
    )


MAX_TEMPLATE_SLOTS = 40
TEMPLATE_LAYOUT_MAX_LENGTH = 4000


class SlotBinding(BaseModel):
    step_index: int = Field(..., ge=0)
    column: str


class ReportTemplate(BaseModel):
    layout: str = Field(
        ...,
        min_length=1,
        max_length=TEMPLATE_LAYOUT_MAX_LENGTH,
        description="The user's template lines, with each gap written as `{{slot_id}}`.",
    )
    # Frozen with the plan, so a slot keeps reading one step even if another returns a same-named column.
    bindings: dict[str, SlotBinding] = Field(default_factory=dict)

    def slot_ids(self) -> list[str]:
        return [match.group("id") for match in TEMPLATE_SLOT_TOKEN.finditer(self.layout)]


class CompiledTemplate(BaseModel):
    is_template: bool = Field(..., description="True only when the prompt gives a fixed output template.")
    layout: str = Field("", description="Empty when is_template is false.")


class EnrichedPromptSpec(BaseModel):
    cleaned_prompt: str
    context_blob: str
    plan: QueryPlan
    template: Optional[ReportTemplate] = None
    template_retry: bool = False
    # Raw event names whose per-event property schema is folded into context_blob. Persisted in the
    # frozen envelope so the reuse path can rebuild the same property-aware blob the fixer needs.
    relevant_events: list[str] = Field(default_factory=list)
    # False when a freshly generated plan still misses a coverage item after repair. Such a plan must
    # not be frozen, so the next delivery plans again.
    coverage_complete: bool = True


class HogQLFix(BaseModel):
    fixed_hogql: str = Field(
        ...,
        description="A HogQL SELECT statement (flat, or with a single FROM-subquery) that addresses the original step intent.",
    )


class RelevantEvents(BaseModel):
    events: list[str] = Field(
        default_factory=list,
        description="Event names — copied verbatim from the provided list — relevant to the user's prompt.",
    )


MAX_COVERAGE_ITEMS = 12
COVERAGE_ITEM_ID_MAX_LENGTH = 20
COVERAGE_NEED_MAX_LENGTH = 300


class CoverageItem(BaseModel):
    id: str = Field(..., max_length=COVERAGE_ITEM_ID_MAX_LENGTH, description="Short unique id, e.g. 'c1'.")
    need: str = Field(
        ...,
        max_length=COVERAGE_NEED_MAX_LENGTH,
        description="One thing the report must show to answer the prompt, phrased as a metric or question.",
    )
    needs_previous_period: bool = Field(
        ...,
        description=(
            "True when this item is about change: growth, drops, trends versus before, what is new, "
            "or what stopped happening. It then needs a comparison with the previous period."
        ),
    )


class QueryCoverage(BaseModel):
    items: list[CoverageItem] = Field(..., min_length=1, max_length=MAX_COVERAGE_ITEMS)


class CoveredQueryPlanStep(QueryPlanStep):
    covers: list[str] = Field(
        default_factory=list, description="Ids of the coverage items this step answers, e.g. ['c1']."
    )


class CoveredQueryPlan(BaseModel):
    overall_intent: str = Field(
        ...,
        max_length=500,
        description="Plain-English summary of what the report will tell the user.",
    )
    steps: list[CoveredQueryPlanStep] = Field(..., min_length=1, max_length=MAX_QUERY_PLAN_STEPS)
