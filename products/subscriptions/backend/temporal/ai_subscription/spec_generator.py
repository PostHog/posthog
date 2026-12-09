import re
import uuid
import atexit
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Optional, Union

from django.db.models import BigIntegerField, F, IntegerField, Q
from django.db.models.functions import Coalesce

import structlog
import posthoganalytics
from langchain_core.runnables import RunnableConfig
from markdown_it import MarkdownIt
from pydantic import ValidationError

from posthog.schema import CachedTeamTaxonomyQueryResponse, SubscriptionAIPromptMaxLength, TeamTaxonomyQuery

from posthog.hogql import ast
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.functions import find_hogql_function
from posthog.hogql.parser import parse_select
from posthog.hogql.visitor import TraversingVisitor

from posthog import event_usage
from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.hogql_queries.ai.team_taxonomy_query_runner import TeamTaxonomyQueryRunner
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team, User
from posthog.models.group_type_mapping import get_group_types_for_project
from posthog.ph_client import get_client
from posthog.security.llm_prompt_sanitization import sanitize_core_memory_text, sanitize_user_text
from posthog.utils import get_instance_region

from products.event_definitions.backend.models import EventDefinition, EventProperty, PropertyDefinition
from products.posthog_ai.backend.models.assistant import CoreMemory
from products.subscriptions.backend.facade.contracts import PromptRejectedError
from products.subscriptions.backend.models.subscription import AIQueryPlanStatus, Subscription
from products.subscriptions.backend.temporal.ai_subscription.prompts import (
    COVERAGE_PROMPT,
    EVENT_SELECTION_PROMPT,
    EVENT_SELECTION_PROMPT_NAME,
    PLAN_COVERAGE_SUFFIX,
    PLAN_GENERATION_PROMPT,
    PLAN_REPAIR_SUFFIX,
    PLAN_TEMPLATE_SUFFIX,
    PLANNER_PROMPT_NAME,
    TEMPLATE_COMPILE_PROMPT,
    prepend_hogql_query_writing_rules,
    render_prompt,
    resolve_prompt,
)
from products.subscriptions.backend.temporal.ai_subscription.schemas import (
    COVERAGE_ITEM_ID_MAX_LENGTH,
    COVERAGE_NEED_MAX_LENGTH,
    MAX_CHART_CATEGORIES,
    MAX_CHARTS_PER_REPORT,
    MAX_QUERY_PLAN_STEPS,
    MAX_TEMPLATE_SLOTS,
    TEMPLATE_SLOT_TOKEN,
    CompiledTemplate,
    CoverageItem,
    CoveredQueryPlan,
    CoveredQueryPlanStep,
    EnrichedPromptSpec,
    QueryCoverage,
    QueryPlan,
    QueryPlanStep,
    RelevantEvents,
    ReportTemplate,
    parse_slot_token,
    slot_markdown_contexts,
)

from ee.hogai.core.ai_event_truncation import ai_event_truncator
from ee.hogai.llm import MaxCallbackHandler, MaxChatOpenAI
from ee.hogai.utils.feature_flags import is_core_memory_disabled, is_privacy_mode_enabled

logger = structlog.get_logger(__name__)


# Single source of truth lives in the generated schema (frontend/src/queries/schema/schema-general.ts),
# so the backend limit and the frontend's cannot drift. Read the field default rather than
# instantiating: the generated RootModel carries a Field() default, which the pydantic mypy plugin
# treats as a required __init__ arg.
PROMPT_MAX_LENGTH: int = int(SubscriptionAIPromptMaxLength.model_fields["root"].default)
EVENT_NAMES_SAMPLE_LIMIT = 20
# bounds the Postgres scan + context size for the dormant-events list
NO_DATA_EVENT_NAMES_LIMIT = 25
# "Dormant" is a fixed, long-horizon signal independent of the report window: an event not seen in this
# many days is worth flagging so the planner doesn't fabricate it, regardless of how short a given run's
# analysis window is.
NO_DATA_LOOKBACK_DAYS = 30
PERSON_PROPERTY_NAMES_LIMIT = 30
EVENT_NAME_MAX_LENGTH = 120
# The top-events list is volume-ranked, so a targeted request ("how are exports doing?") never surfaces
# the niche, low-volume events it needs. A first LLM pass picks the events relevant to the prompt from the
# project's vocabulary (capped); their property schema is then injected — the planner otherwise can't
# reference events, or their properties, it can't see.
CANDIDATE_EVENTS_LIMIT = 500
# Ceiling on events whose schema is injected into the planner. Scaled up alongside the 25-step query-plan
# cap: a metric-heavy prompt can legitimately span many distinct events, and starving the planner of an
# event the prompt names forces it to guess. Bounded by EVENT_PROPERTIES_PER_EVENT_LIMIT so the injected
# schema stays a few thousand property names at most.
RELEVANT_EVENTS_LIMIT = 100
EVENT_PROPERTIES_PER_EVENT_LIMIT = 15
# A user-named event is pinned even when it falls outside the LLM candidate cap, but both ends are
# bounded so neither a large taxonomy nor a degenerate prompt can blow up generation. The pin scan
# reads at most PINNED_EVENT_SCAN_LIMIT definitions (most-recently-seen first — far past
# CANDIDATE_EVENTS_LIMIT, so any realistically-recent named event still resolves), and at most
# MAX_PINNED_EVENTS pins survive (keeps the planner context / property lookup predictable).
PINNED_EVENT_SCAN_LIMIT = 2000
MAX_PINNED_EVENTS = 25
# Tokens the user quoted in the prompt to name a specific event: `event name`, "event name",
# or 'event name'. The capture groups are non-greedy so adjacent quotes don't merge into one token.
_QUOTED_TOKEN_RE = re.compile(r"`([^`]+)`|\"([^\"]+)\"|'([^']+)'")
_ESCAPED_NEWLINE_LINE_RE = re.compile(r"(?:\\n|\\r\\n)+")

# Placeholder tokens the planner writes instead of concrete dates, so frozen HogQL stays
# window-agnostic; ReportWindow.render_window_filter substitutes the run's fresh bounds.
DATE_RANGE_PLACEHOLDER = "{{date_range}}"
COMPARE_DATE_RANGE_PLACEHOLDER = "{{compare_date_range}}"
WINDOW_START_PLACEHOLDER = "{{window_start}}"
WINDOW_END_PLACEHOLDER = "{{window_end}}"
COMPARE_WINDOW_START_PLACEHOLDER = "{{compare_window_start}}"
WINDOW_FILTER_PLACEHOLDERS = (DATE_RANGE_PLACEHOLDER, COMPARE_DATE_RANGE_PLACEHOLDER)
WINDOW_BOUND_PLACEHOLDERS = (WINDOW_START_PLACEHOLDER, WINDOW_END_PLACEHOLDER, COMPARE_WINDOW_START_PLACEHOLDER)
WINDOW_PLACEHOLDERS = (*WINDOW_FILTER_PLACEHOLDERS, *WINDOW_BOUND_PLACEHOLDERS)
# A slot id is a column alias in the planner's HogQL. An alias named like a window placeholder or an
# events column would be read in its place, so `count() AS timestamp` breaks `WHERE {{date_range}}`.
_RESERVED_SLOT_IDS = frozenset([placeholder[2:-2] for placeholder in WINDOW_PLACEHOLDERS] + list(EventsTable().fields))
_RESERVED_SLOT_SUFFIX = "_value"
_SILENT_ON_FAILURE_SUFFIXES = ("OrNull", "OrZero")
_PLACEHOLDER_TOKEN = re.compile(r"\{\{[^{}]*\}\}|[{<][^{}<>A-Za-z_]*[A-Za-z_][^{}<>]*[}>]")
# The gap forms a user writes in a template line. `[N]` is not followed by `(`, which would make it a link.
_TEMPLATE_GAP = re.compile(
    rf"{_PLACEHOLDER_TOKEN.pattern}|\[(?:[^\w\[\]\n]|_)*[^\W_][^\[\]\n]*\](?!\()|_{{3,}}|\b(?:X{{2,}}|x{{2,}})\b"
)
_MARKDOWN_RULE = re.compile(r"_{3,}")
_BARE_URL = re.compile(r"(?:https?://|www\.)\S*", re.IGNORECASE)
# Bumping invalidates every frozen plan (they lazily re-plan on next delivery), so prompt/harness
# improvements reach existing subscriptions instead of only new ones.
AI_QUERY_PLAN_VERSION = 10


DEFAULT_PLANNER_MODEL = "gpt-6-luna"
DEFAULT_SYNTHESIS_MODEL = "gpt-6-luna"
LLM_REASONING_EFFORT = "low"
_PLANNER_LLM_TIMEOUT_SECONDS = 90.0
_COVERAGE_LLM_TIMEOUT_SECONDS = 45.0
_TEMPLATE_COMPILE_LLM_TIMEOUT_SECONDS = 45.0
_TEMPLATE_COMPILE_ATTEMPTS = 2
_EVENT_SELECTION_LLM_TIMEOUT_SECONDS = 30.0
_COMPARISON_PLACEHOLDERS = (COMPARE_DATE_RANGE_PLACEHOLDER, COMPARE_WINDOW_START_PLACEHOLDER)
AI_SUBSCRIPTION_AI_PRODUCT = "subscriptions"

_regional_analytics_clients: dict[str, posthoganalytics.Client] = {}
_regional_analytics_clients_lock = threading.Lock()
_report_run_session_id: ContextVar[Optional[str]] = ContextVar("ai_subscription_report_run_session_id", default=None)


def _ai_subscription_analytics_client() -> Optional[posthoganalytics.Client]:
    # The default client always captures to the US project, but AI credit billing reads each region's own
    # internal project, so cloud generations must go to the deployment region's project to be billed.
    if not is_cloud():
        return posthoganalytics.default_client
    region = get_instance_region()
    if region is None:
        return None
    client = _regional_analytics_clients.get(region)
    if client is None:
        with _regional_analytics_clients_lock:
            client = _regional_analytics_clients.get(region)
            if client is None:
                client = get_client(region, before_send=ai_event_truncator)
                if client is None:
                    return None
                atexit.register(client.flush)
                _regional_analytics_clients[region] = client
    return client


@contextmanager
def ai_subscription_llm_trace() -> Iterator[None]:
    # Every LLM call made inside this block shares one $ai_session_id, so LLM analytics groups one report
    # run (event selection, planning, query fixes and synthesis). Each call keeps its own trace ID: AI credit
    # billing joins generations to $ai_trace rows by trace ID, and each call emits its own $ai_trace.
    token = _report_run_session_id.set(str(uuid.uuid4()))
    try:
        yield
    finally:
        _report_run_session_id.reset(token)


def ai_subscription_llm_tracing(
    *, team: Team, user: User, stage: str, trace_correlation_id: Optional[Union[int, str]]
) -> tuple[dict[str, Union[str, int]], RunnableConfig]:
    properties: dict[str, Union[str, int]] = {
        "ai_product": AI_SUBSCRIPTION_AI_PRODUCT,
        "feature": "ai_subscription",
        "stage": stage,
    }
    if trace_correlation_id is not None:
        properties["subscription_id"] = trace_correlation_id
    if (session_id := _report_run_session_id.get()) is not None:
        properties["$ai_session_id"] = session_id
    client = _ai_subscription_analytics_client()
    if client is None:
        return properties, {}
    # MaxChatOpenAI only puts these properties in langchain metadata. Without a PostHog callback
    # handler no $ai_generation event is captured, so the call is neither reported nor billed.
    handler = MaxCallbackHandler(
        client,
        distinct_id=str(user.distinct_id),
        trace_id=str(uuid.uuid4()),
        properties={**properties, "team_id": team.id},
        privacy_mode=is_privacy_mode_enabled(team),
        # AI credit billing only counts generations whose instance group matches the region URL.
        groups=event_usage.groups(team=team),
    )
    return properties, {"callbacks": [handler]}


class StoredPlanInvalidError(Exception):
    """A persisted query plan no longer validates (e.g. the `QueryPlan` schema changed since it was
    frozen). The caller should self-heal by re-planning live rather than failing the delivery — unlike
    `PromptRejectedError` (bad user input), this is recoverable and must not auto-disable the sub."""

    def __init__(
        self,
        message: str,
        *,
        status: AIQueryPlanStatus = AIQueryPlanStatus.NOT_FROZEN,
    ) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class StoredQueryPlanEnvelope:
    plan: QueryPlan
    relevant_events: tuple[str, ...]
    template: Optional[ReportTemplate] = None


def validate_stored_query_plan(ai_query_plan: object) -> StoredQueryPlanEnvelope:
    """Validate untrusted JSON from the subscription row and return its reusable inputs."""
    if not isinstance(ai_query_plan, dict):
        raise StoredPlanInvalidError("Stored query plan envelope is malformed.")

    version = ai_query_plan.get("version")
    # bool is an int subclass in Python, but never a meaningful compatibility version.
    if type(version) is not int:
        raise StoredPlanInvalidError("Stored query plan version is malformed.")
    if version != AI_QUERY_PLAN_VERSION:
        raise StoredPlanInvalidError(
            "Stored query plan version is stale.",
            status=AIQueryPlanStatus.PLANNER_UPDATED,
        )

    try:
        plan = QueryPlan.model_validate(ai_query_plan.get("plan"))
    except ValidationError as exc:
        raise StoredPlanInvalidError("Stored query plan is malformed.") from exc

    raw_relevant_events = ai_query_plan.get("relevant_events")
    if raw_relevant_events is None:
        relevant_events: tuple[str, ...] = ()
    elif isinstance(raw_relevant_events, list) and all(isinstance(event, str) for event in raw_relevant_events):
        relevant_events = tuple(raw_relevant_events)
    else:
        raise StoredPlanInvalidError("Stored query plan relevant events are malformed.")

    raw_template = ai_query_plan.get("template")
    try:
        template = ReportTemplate.model_validate(raw_template) if raw_template is not None else None
    except ValidationError as exc:
        raise StoredPlanInvalidError("Stored report template is malformed.") from exc
    if template is not None and (
        set(template.bindings) != set(template.slot_ids())
        or any(binding.step_index >= len(plan.steps) for binding in template.bindings.values())
    ):
        raise StoredPlanInvalidError("Stored report template bindings are malformed.")

    return StoredQueryPlanEnvelope(plan=plan, relevant_events=relevant_events, template=template)


def get_ai_query_plan_status(ai_query_plan: object | None) -> AIQueryPlanStatus:
    try:
        validate_stored_query_plan(ai_query_plan)
    except StoredPlanInvalidError as exc:
        return exc.status
    return AIQueryPlanStatus.FROZEN


def resolve_ai_query_plan_status(
    *,
    initial_status: AIQueryPlanStatus,
    freshly_planned: bool,
    generated_plan_frozen: bool,
) -> AIQueryPlanStatus:
    """Resolve the immutable state recorded on a completed delivery."""
    if not freshly_planned:
        return AIQueryPlanStatus.FROZEN
    if not generated_plan_frozen:
        return AIQueryPlanStatus.NOT_FROZEN
    if initial_status == AIQueryPlanStatus.PLANNER_UPDATED:
        return AIQueryPlanStatus.PLANNER_UPDATED
    return AIQueryPlanStatus.FROZEN


@dataclass(frozen=True)
class ReportWindow:
    """Half-open `[start, end)` analysis bounds for a report run, tz-aware in the team timezone.

    The literals render as project-tz wall clock without an offset: HogQL resolves bare datetime
    literals against the project timezone, which keeps the LLM out of timezone math entirely.
    `compare_start` is the equal-length period immediately before the window, for
    period-over-period queries.
    """

    start: datetime
    end: datetime

    @property
    def start_literal(self) -> str:
        return self.start.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def end_literal(self) -> str:
        return self.end.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def compare_start(self) -> datetime:
        # The equal-length period immediately before the window, for period-over-period queries.
        return self.start - (self.end - self.start)

    @property
    def compare_start_literal(self) -> str:
        return self.compare_start.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def window_filter_sql(self) -> str:
        return f"timestamp >= toDateTime('{self.start_literal}') AND timestamp < toDateTime('{self.end_literal}')"

    @property
    def compare_filter_sql(self) -> str:
        return (
            f"timestamp >= toDateTime('{self.compare_start_literal}') AND timestamp < toDateTime('{self.end_literal}')"
        )

    def render_window_filter(self, hogql: str) -> str:
        # str.replace is non-recursive, and the substituted SQL contains no tokens, so nothing re-expands.
        return (
            hogql.replace(DATE_RANGE_PLACEHOLDER, self.window_filter_sql)
            .replace(COMPARE_DATE_RANGE_PLACEHOLDER, self.compare_filter_sql)
            .replace(WINDOW_START_PLACEHOLDER, f"toDateTime('{self.start_literal}')")
            .replace(WINDOW_END_PLACEHOLDER, f"toDateTime('{self.end_literal}')")
            .replace(COMPARE_WINDOW_START_PLACEHOLDER, f"toDateTime('{self.compare_start_literal}')")
        )


class _PlaceholderTokenFinder(TraversingVisitor):
    def __init__(self, hogql: str) -> None:
        self.hogql = hogql
        self.tokens: list[str] = []
        self.quoted_window_tokens: list[str] = []
        self.compared_filter_tokens: list[str] = []

    def _text(self, node: ast.Placeholder) -> str | None:
        if node.start is None or node.end is None:
            return None
        return self.hogql[node.start : node.end]

    def visit_placeholder(self, node: ast.Placeholder) -> None:
        if (text := self._text(node)) is not None:
            self.tokens.append(text)

    def visit_compare_operation(self, node: ast.CompareOperation) -> None:
        for side in (node.left, node.right):
            if isinstance(side, ast.Placeholder) and self._text(side) in WINDOW_FILTER_PLACEHOLDERS:
                self.compared_filter_tokens.append(self.hogql[side.start : side.end])
        super().visit_compare_operation(node)

    def visit_constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.quoted_window_tokens.extend(token for token in WINDOW_PLACEHOLDERS if token in node.value)
        super().visit_constant(node)

    def visit_call(self, node: ast.Call) -> None:
        literal = node.args[0] if node.args else None
        function = find_hogql_function(node.name)
        if (
            function is not None
            and function.clickhouse_name.endswith(_SILENT_ON_FAILURE_SUFFIXES)
            and isinstance(literal, ast.Constant)
            and isinstance(literal.value, str)
        ):
            self.tokens.extend(_PLACEHOLDER_TOKEN.findall(literal.value))
        super().visit_call(node)


def _backticked(tokens: Sequence[str]) -> str:
    return ", ".join(f"`{token}`" for token in dict.fromkeys(tokens))


def window_token_problems(hogql: str) -> list[str]:
    try:
        query = parse_select(hogql)
    except BaseHogQLError:
        return []
    finder = _PlaceholderTokenFinder(hogql)
    finder.visit(query)
    problems = []
    if unknown := [token for token in finder.tokens if token not in WINDOW_PLACEHOLDERS]:
        problems.append(f"The query uses {_backticked(unknown)}, which the report doesn't fill in.")
    if finder.quoted_window_tokens:
        problems.append(
            f"The query puts {_backticked(finder.quoted_window_tokens)} inside quotes, where the report "
            "can't fill it in."
        )
    if finder.compared_filter_tokens:
        problems.append(
            f"The query compares a value with {_backticked(finder.compared_filter_tokens)}, which is a whole "
            "time filter, not a timestamp."
        )
    return problems


def _in_tz(dt: datetime, tz: tzinfo) -> datetime:
    """Normalise to `tz`. Naive inputs are assumed UTC (Django stores tz-aware UTC datetimes, but
    management commands / tests may hand us a naive value)."""
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)).astimezone(tz)


def compute_report_window(
    team: Team,
    last_scheduled_cutoff: Optional[datetime],
    now: datetime,
    window_days: int,
    mode: str = Subscription.AIWindowMode.SINCE_LAST_SENT,
    start_days_ago: Optional[int] = None,
    end_days_ago: Optional[int] = None,
) -> ReportWindow:
    """Compute the `[start, end)` analysis window for a run. Pure — callers resolve the cutoff
    and `now` and pass them in.

    Mode shapes and defaults are documented on `AIPromptConfigSerializer` (the write-side schema);
    day values arrive pre-validated via `Subscription.normalize_ai_window`. SINCE_LAST_SENT starts
    where the previous scheduled report's coverage ended (gap-free "since last report"), falling
    back to `end - window_days`; a day-based mode missing its values degrades to that same
    fallback, with a warning so the ignored config is diagnosable.
    """
    tz = team.timezone_info
    run_now = _in_tz(now, tz)

    if mode == Subscription.AIWindowMode.LAST_N_DAYS and start_days_ago:
        return ReportWindow(start=run_now - timedelta(days=start_days_ago), end=run_now)

    if mode == Subscription.AIWindowMode.DAYS_AGO_RANGE and start_days_ago:
        return ReportWindow(
            start=run_now - timedelta(days=start_days_ago),
            end=run_now - timedelta(days=end_days_ago or 0),
        )

    if mode != Subscription.AIWindowMode.SINCE_LAST_SENT:
        logger.warning(
            "ai_report.window_config_invalid_fallback",
            team_id=team.pk,
            mode=mode,
            start_days_ago=start_days_ago,
            end_days_ago=end_days_ago,
        )

    end = run_now
    start = _in_tz(last_scheduled_cutoff, tz) if last_scheduled_cutoff is not None else None
    if start is None or start >= end:
        start = end - timedelta(days=window_days)

    return ReportWindow(start=start, end=end)


def sanitize_prompt(raw: str | None) -> str:
    if not raw or not raw.strip():
        raise PromptRejectedError("Prompt is empty.")
    if len(raw.strip()) > PROMPT_MAX_LENGTH:
        raise PromptRejectedError(f"Prompt exceeds {PROMPT_MAX_LENGTH} characters.")

    cleaned = sanitize_user_text(raw, max_len=PROMPT_MAX_LENGTH, preserve_newlines=True, strip_tags=False)
    cleaned = "\n".join(
        "" if _ESCAPED_NEWLINE_LINE_RE.fullmatch(line) else line for line in cleaned.split("\n")
    ).strip()
    if not cleaned:
        raise PromptRejectedError("Prompt is empty.")

    return cleaned


def _top_event_names(team: Team, limit: int) -> list[str]:
    # Unlimited on purpose: the limit bounds output rows, not the 30-day GROUP BY behind them, so it
    # saves ClickHouse nothing and only forks our cache key away from the other AI callers'.
    response = TeamTaxonomyQueryRunner(TeamTaxonomyQuery(), team).run(
        ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS,
    )
    if not isinstance(response, CachedTeamTaxonomyQueryResponse):
        return []
    # Event names are user-controlled (project tokens are public — anyone can fire
    # events with arbitrary names). Sanitize so an attacker can't seed the LLM
    # context with prompt-injection payloads via crafted event names.
    # `count > 0` drops the runner's count=0 WELL_KNOWN_EVENT_NAMES padding: under a "Top events"
    # heading it would claim events fired that never did. Dormant ones are `_no_data_event_names`.
    sanitized = (sanitize_user_text(item.event, EVENT_NAME_MAX_LENGTH) for item in response.results if item.count > 0)
    return [name for name in sanitized if name][:limit]


def _no_data_event_names(team: Team, limit: int) -> list[str]:
    # Ground truth for "events with no data" lives in the event-definitions taxonomy, not the events
    # table (which only contains events that fired). An event whose `last_seen_at` predates the dormancy
    # cutoff — or was never seen — is treated as dormant. `last_seen_at` is maintained on ingestion so it
    # can lag slightly, but it's the authoritative taxonomy signal and stops the LLM fabricating a
    # plausible list of dormant events from its general knowledge of PostHog event names. The cutoff is a
    # fixed lookback, decoupled from the report window: dormancy is a property of the event, not the run.
    cutoff = datetime.now(tz=UTC) - timedelta(days=NO_DATA_LOOKBACK_DAYS)
    names = (
        EventDefinition.objects.filter(team_id=team.pk)
        .filter(Q(last_seen_at__isnull=True) | Q(last_seen_at__lt=cutoff))
        .order_by(F("last_seen_at").desc(nulls_last=True), "name")
        .values_list("name", flat=True)[:limit]
    )
    sanitized = (sanitize_user_text(name, EVENT_NAME_MAX_LENGTH) for name in names)
    return [name for name in sanitized if name]


def _person_property_names(team: Team, limit: int) -> list[str]:
    names = (
        PropertyDefinition.objects.alias(
            effective_project_id=Coalesce("project_id", "team_id", output_field=BigIntegerField()),
            group_type_index_key=Coalesce("group_type_index", -1, output_field=IntegerField()),
        )
        .filter(effective_project_id=team.project_id, type=PropertyDefinition.Type.PERSON, group_type_index_key=-1)
        # The filter and the order are the key of index_property_def_query_proj, so Postgres reads `limit` entries
        # and stops. Do not order by name alone: that plan uses posthog_propdef_proj_uniq, where `type` comes after
        # `name`, so in a project with many event properties and few person properties it walks the whole project.
        .order_by(F("query_usage_30_day").desc(nulls_last=True), "name")
        .values_list("name", flat=True)[:limit]
    )
    sanitized = (sanitize_user_text(name, EVENT_NAME_MAX_LENGTH) for name in names)
    return [name for name in sanitized if name]


def _group_type_labels(team: Team) -> list[str]:
    # Map each configured group type to its HogQL virtual-join path (group_0..group_4) so the planner
    # knows what `group_<index>` means for this project (e.g. group_0 = organization). These are joined
    # by the engine automatically when referenced — the planner never writes a JOIN.
    labels: list[str] = []
    for gt in get_group_types_for_project(team.project_id or team.pk):
        name = sanitize_user_text(gt.get("group_type", ""), EVENT_NAME_MAX_LENGTH)
        index = gt.get("group_type_index")
        if name and index is not None:
            labels.append(f"group_{index} = {name}")
    return labels


def _candidate_event_names(raw_names: Sequence[str]) -> dict[str, str]:
    # {sanitized_name: raw_name}. Sanitized keys are what the selection LLM sees (event names are
    # user-controlled); raw values feed the EventProperty lookup, which is keyed on the stored name.
    # First raw wins if two names sanitize to the same string.
    candidates: dict[str, str] = {}
    for raw in raw_names:
        clean = sanitize_user_text(raw, EVENT_NAME_MAX_LENGTH)
        if clean and clean not in candidates:
            candidates[clean] = raw
    return candidates


def _normalize_event_token(value: str) -> str:
    # Sanitize (event names are user-controlled) then case-fold + collapse whitespace so a quoted
    # `Export Created` matches a stored `export created`. Empty if nothing survives sanitization.
    return sanitize_user_text(value, EVENT_NAME_MAX_LENGTH).casefold()


def _extract_quoted_event_tokens(prompt: str) -> set[str]:
    tokens: set[str] = set()
    for match in _QUOTED_TOKEN_RE.finditer(prompt):
        raw = next(group for group in match.groups() if group is not None)
        normalized = _normalize_event_token(raw)
        if normalized:
            tokens.add(normalized)
    return tokens


def _appears_as_standalone_token(needle: str, haystack: str) -> bool:
    # Match `needle` only when flanked by string edges or non-identifier chars, so a bare `pageview`
    # reference is pinned but `my_pageview_handler` is not. `$`/`.` are treated as part of the token
    # (event names like `$pageview` and `app.opened` are common), so they don't form a false boundary.
    if not needle:
        return False
    return re.search(rf"(?<![\w$.]){re.escape(needle)}(?![\w$.])", haystack) is not None


def _pinned_event_names(prompt: str, event_names: Sequence[str]) -> list[str]:
    """The events the user explicitly named in the prompt, resolved to their raw taxonomy names.

    Why: naming an event is a statement of intent, not a relevance judgment — routing it through the
    probabilistic LLM selection means a report can silently ignore the one event the user asked about.
    Pins are matched deterministically (quoted/backticked, or a standalone token of the prompt) so an
    explicit mention always reaches the planner, and capped at `MAX_PINNED_EVENTS` so a degenerate
    prompt can't flood the context.
    """
    quoted = _extract_quoted_event_tokens(prompt)
    haystack = _normalize_event_token(prompt)
    if not quoted and not haystack:
        return []

    pinned: list[str] = []
    seen: set[str] = set()
    for raw in event_names:
        normalized = _normalize_event_token(raw)
        if not normalized or normalized in seen:
            continue
        if normalized in quoted or _appears_as_standalone_token(normalized, haystack):
            seen.add(normalized)
            pinned.append(raw)
            if len(pinned) >= MAX_PINNED_EVENTS:
                break
    return pinned


def _recent_event_names(team: Team, limit: int) -> list[str]:
    return list(
        EventDefinition.objects.filter(team_id=team.pk)
        .order_by(F("last_seen_at").desc(nulls_last=True), "name")
        .values_list("name", flat=True)[:limit]
    )


def _llm_selected_events(
    team: Team, user: User, prompt: str, candidates: dict[str, str], trace_correlation_id: Optional[Union[int, str]]
) -> list[str]:
    # The model picks relevant events from the project's vocabulary (vs lexical matching). Any failure
    # degrades to no picks rather than breaking generation — deterministic pins still survive.
    posthog_properties, llm_config = ai_subscription_llm_tracing(
        team=team, user=user, stage="event_selection", trace_correlation_id=trace_correlation_id
    )
    llm = MaxChatOpenAI(
        model=DEFAULT_PLANNER_MODEL,
        reasoning_effort=LLM_REASONING_EFFORT,
        timeout=_EVENT_SELECTION_LLM_TIMEOUT_SECONDS,
        user=user,
        team=team,
        billable=True,
        posthog_properties=posthog_properties,
    ).with_structured_output(RelevantEvents, method="json_schema", include_raw=False)

    rendered_prompt = render_prompt(
        resolve_prompt(team, EVENT_SELECTION_PROMPT_NAME, EVENT_SELECTION_PROMPT),
        {"event_names": "\n".join(candidates), "cleaned_prompt": prompt},
    )

    try:
        result = llm.invoke([("system", rendered_prompt)], config=llm_config)
    except Exception:
        logger.warning("ai_subscription.event_selection_failed", team_id=team.id, exc_info=True)
        return []
    if not isinstance(result, RelevantEvents):
        logger.warning("ai_subscription.event_selection_malformed", team_id=team.id)
        return []

    # candidates.get maps the model's sanitized picks back to raw names and drops hallucinations in one step.
    selected: list[str] = []
    seen: set[str] = set()
    for name in result.events:
        raw = candidates.get(name)
        if raw is not None and raw not in seen:
            seen.add(raw)
            selected.append(raw)
    return selected


def _select_relevant_events(
    team: Team, user: User, prompt: str, trace_correlation_id: Optional[Union[int, str]] = None
) -> list[str]:
    # Returns RAW event names (the EventProperty lookup is keyed on them).
    recent_names = _recent_event_names(team, PINNED_EVENT_SCAN_LIMIT)
    candidates = _candidate_event_names(recent_names[:CANDIDATE_EVENTS_LIMIT])
    pinned = _pinned_event_names(prompt, recent_names)
    if not candidates:
        # No candidate vocabulary for the LLM pass, but explicit pins still count — the pin scan
        # covers the full recent-names window, not just the candidate slice.
        return pinned

    llm_selected = _llm_selected_events(team, user, prompt, candidates, trace_correlation_id)

    # Pins lead so the cap can only ever drop LLM picks — an explicitly named event is never truncated.
    union_pinned_first = list(dict.fromkeys((*pinned, *llm_selected)))
    return union_pinned_first[: max(RELEVANT_EVENTS_LIMIT, len(pinned))]


def _event_property_names(team: Team, events: list[str], per_event_limit: int) -> dict[str, list[str]]:
    # One indexed (project, event) query. Without it the planner gets no event-property schema and guesses
    # property names — the top cause of InternalHogQLError.
    if not events:
        return {}
    by_event: dict[str, list[str]] = {}
    rows = (
        EventProperty.objects.alias(
            effective_project_id=Coalesce("project_id", "team_id", output_field=BigIntegerField())
        )
        .filter(effective_project_id=team.project_id, event__in=events)
        .order_by("event", "property")
        # DB-tier backstop: a property-heavy event can otherwise pull its entire row set into Python
        # before the per-event cap below applies. Caps total rows read; rows are ordered by event name,
        # so when the budget is hit it favours alphabetically-earlier events (not relevance order).
        .values_list("event", "property")[: len(events) * per_event_limit]
    )
    for event, prop in rows:
        props = by_event.setdefault(event, [])
        if len(props) < per_event_limit:
            props.append(prop)
    return by_event


def _load_core_memory_text(team: Team, user: User) -> str:
    if is_core_memory_disabled(team, user):
        return ""
    try:
        memory = CoreMemory.objects.filter(team=team).only("text").first()
    except Exception:
        logger.warning("ai_subscription.core_memory_load_failed", team_id=team.pk, exc_info=True)
        return ""
    return sanitize_core_memory_text(memory.formatted_text) if memory else ""


def build_context_blob(
    team: Team,
    window: ReportWindow,
    relevant_events: Sequence[str] = (),
    core_memory_text: str = "",
) -> str:
    # Only a hint — the planner's actual event names arrive via `relevant_events` from the Postgres
    # taxonomy — so a ClickHouse timeout on the 30-day scan behind it degrades rather than costing the
    # whole report, as `_llm_selected_events` already does. None means "unknown", never "none".
    event_names: list[str] | None
    try:
        event_names = _top_event_names(team, EVENT_NAMES_SAMPLE_LIMIT)
    except Exception:
        logger.warning("ai_subscription.top_event_names_failed", team_id=team.pk, exc_info=True)
        event_names = None

    # Team / org names are also user-controlled and end up in the LLM context, so
    # apply the same sanitization as event names.
    team_name = sanitize_user_text(team.name, EVENT_NAME_MAX_LENGTH) or "(unnamed)"
    org_name = sanitize_user_text(team.organization.name, EVENT_NAME_MAX_LENGTH) or "(unnamed)"

    # The planner must NOT write its own date bounds — it emits the `{{date_range}}` placeholder and the
    # executor substitutes the run's code-computed window. That keeps a frozen plan window-agnostic (the
    # window advances every run) and keeps timezone math out of HogQL. The concrete bounds are still
    # shown for context (so the planner understands the period the prompt refers to), but as
    # informational lines the planner copies the PLACEHOLDER, not the literals, into its filter.
    lines = [
        f"- Project: {team_name}",
        f"- Organization: {org_name}",
        f"- Project timezone: {team.timezone}",
        f"- Analysis window start (inclusive, project timezone): {window.start_literal}",
        f"- Analysis window end (exclusive, project timezone): {window.end_literal}",
        f"- Filter timestamps with the placeholder token (verbatim, do NOT substitute the dates yourself): "
        f"{DATE_RANGE_PLACEHOLDER}",
        f"- Previous-period start (for period-over-period comparisons only, project timezone): "
        f"{window.compare_start_literal}",
    ]
    if event_names is None:
        # State, not an instruction to the model: this blob is also quoted verbatim into the synthesis
        # prompt, so an imperative here can end up paraphrased at the reader. Distinct from the empty
        # case because the projects whose scan times out are the ones with the most data.
        lines.append("- Top events: (unavailable this run)")
    elif event_names:
        lines.append("- Top events: " + ", ".join(event_names))
    else:
        lines.append("- Top events: (none recorded yet)")

    if relevant_events:
        props_by_event = _event_property_names(team, list(relevant_events), EVENT_PROPERTIES_PER_EVENT_LIMIT)
        top_set = set(event_names or ())
        seen: set[str] = set()
        matched: list[tuple[str, str]] = []  # (raw, clean), deduped on the sanitized name
        for raw in relevant_events:
            clean = sanitize_user_text(raw, EVENT_NAME_MAX_LENGTH)
            if clean and clean not in seen:
                seen.add(clean)
                matched.append((raw, clean))
        # Name only the matches not already shown under "Top events" (avoid repeating them)...
        new_names = [clean for _, clean in matched if clean not in top_set]
        if new_names:
            lines.append("- Events matching your request: " + ", ".join(new_names))
        # ...but inject the property schema for EVERY match, including high-volume events already in
        # "Top events" — that line lists names only, so without this the planner still can't see their
        # properties (e.g. $browser on a matched $pageview).
        for raw, clean in matched:
            clean_props = [
                p for p in (sanitize_user_text(pr, EVENT_NAME_MAX_LENGTH) for pr in props_by_event.get(raw, [])) if p
            ]
            if clean_props:
                lines.append(f"  - `{clean}` properties (use properties.<name>): " + ", ".join(clean_props))

    no_data_events = _no_data_event_names(team, NO_DATA_EVENT_NAMES_LIMIT)
    if no_data_events:
        lines.append(
            f"- Events defined but with no data in the last {NO_DATA_LOOKBACK_DAYS} day(s): "
            + ", ".join(no_data_events)
        )

    person_properties = _person_property_names(team, PERSON_PROPERTY_NAMES_LIMIT)
    if person_properties:
        lines.append(
            "- Person properties (reference as person.properties.<name>, no JOIN needed): "
            + ", ".join(person_properties)
        )

    group_labels = _group_type_labels(team)
    if group_labels:
        lines.append(
            "- Group/account types (properties via group_<index>.properties.<name>; count/aggregate "
            "the account itself via the raw key $group_<index>, e.g. uniq($group_2), never bare "
            "group_<index>; no JOIN needed): " + ", ".join(group_labels)
        )
    safe_core_memory = sanitize_core_memory_text(core_memory_text)
    if safe_core_memory:
        lines.extend(("", "<core_memory>", safe_core_memory, "</core_memory>"))
    return "\n".join(lines)


class _TableReadFinder(TraversingVisitor):
    def __init__(self) -> None:
        self.reads_table = False

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        if isinstance(node.table, ast.Field):
            self.reads_table = True
        super().visit_join_expr(node)


def step_reads_table(hogql: str) -> bool:
    try:
        query = parse_select(hogql)
    except BaseHogQLError:
        # Unparseable steps go to the query fixer at run time; the plan check only looks for
        # queries that parse but answer from a constant.
        return True
    finder = _TableReadFinder()
    finder.visit(query)
    return finder.reads_table


def _step_compares_periods(hogql: str) -> bool:
    # A previous-period range alone can return one combined total. The step must also split at
    # `{{window_start}}`, so the report gets separate current and previous values.
    return WINDOW_START_PLACEHOLDER in hogql and any(token in hogql for token in _COMPARISON_PLACEHOLDERS)


@dataclass(frozen=True)
class CoverageFailure:
    item: CoverageItem
    reason: str


def check_plan_coverage(coverage: QueryCoverage, plan: CoveredQueryPlan) -> list[CoverageFailure]:
    failures: list[CoverageFailure] = []
    for item in coverage.items:
        steps = [step for step in plan.steps if item.id in step.covers]
        valid = [step for step in steps if step_reads_table(step.hogql)]
        if not steps:
            failures.append(CoverageFailure(item, "No step answers this item."))
        elif not valid:
            failures.append(
                CoverageFailure(item, "Its step returns a constant instead of reading a table. Query the data.")
            )
        elif item.needs_previous_period and not any(_step_compares_periods(step.hogql) for step in valid):
            failures.append(
                CoverageFailure(
                    item,
                    "It asks about change, but no step compares with the previous period. Use "
                    "`{{compare_date_range}}` and split at `{{window_start}}`.",
                )
            )
    return failures


def _planning_llm(
    *, team: Team, user: User, stage: str, timeout: float, trace_correlation_id: Optional[Union[int, str]]
) -> tuple[MaxChatOpenAI, RunnableConfig]:
    posthog_properties, llm_config = ai_subscription_llm_tracing(
        team=team, user=user, stage=stage, trace_correlation_id=trace_correlation_id
    )
    llm = MaxChatOpenAI(
        model=DEFAULT_PLANNER_MODEL,
        reasoning_effort=LLM_REASONING_EFFORT,
        timeout=timeout,
        user=user,
        team=team,
        billable=True,
        posthog_properties=posthog_properties,
    )
    return llm, llm_config


def _render_coverage_item(item: CoverageItem) -> str:
    # The coverage pass can copy prompt text into an item, so strip tags that would close the
    # <coverage> or <items_to_fix> envelope.
    item_id = sanitize_user_text(item.id, COVERAGE_ITEM_ID_MAX_LENGTH)
    need = sanitize_user_text(item.need, COVERAGE_NEED_MAX_LENGTH)
    return f"- {item_id}: {need}" + (" (previous period)" if item.needs_previous_period else "")


def _render_coverage(items: Sequence[CoverageItem]) -> str:
    return "\n".join(_render_coverage_item(item) for item in items)


def _planner_base_prompt(team: Team, context_blob: str, cleaned_prompt: str) -> str:
    planner_prompt = prepend_hogql_query_writing_rules(
        resolve_prompt(team, PLANNER_PROMPT_NAME, PLAN_GENERATION_PROMPT)
    )
    return render_prompt(
        planner_prompt,
        {
            "context_blob": context_blob,
            "cleaned_prompt": cleaned_prompt,
            "max_charts": str(MAX_CHARTS_PER_REPORT),
            "max_categories": str(MAX_CHART_CATEGORIES),
        },
    )


def _format_coverage_failures(failures: Sequence[CoverageFailure]) -> str:
    return "\n".join(f"{_render_coverage_item(failure.item)}. {failure.reason}" for failure in failures)


class PlanGenerationError(Exception):
    """The planner returned no usable plan for a valid prompt. Model output varies between calls, so
    the delivery retries instead of disabling the subscription the way `PromptRejectedError` does."""


@frozen
class GeneratedQueryPlan:
    plan: QueryPlan
    # Coverage items that no step in `plan` answers. The report still runs, but the plan must not be
    # frozen, or every later delivery replays the same gap.
    uncovered_item_ids: tuple[str, ...]


def _merge_repair_steps(
    original: Sequence[CoveredQueryPlanStep],
    repair: Sequence[CoveredQueryPlanStep],
    failed_ids: set[str],
) -> list[CoveredQueryPlanStep]:
    repaired_ids = {item_id for step in repair for item_id in step.covers}
    # An original step that answers only items the repair now covers is the deficient version.
    superseded = [step for step in original if step.covers and set(step.covers) <= failed_ids & repaired_ids]
    remaining = [step for step in original if step not in superseded]
    # Repair steps exist because the original plan left a gap, so they get room under the step cap first.
    return remaining[: max(0, MAX_QUERY_PLAN_STEPS - len(repair))] + list(repair[:MAX_QUERY_PLAN_STEPS])


def validated_report_template(compiled: CompiledTemplate, cleaned_prompt: str) -> Optional[ReportTemplate]:
    """Accept a compiled template only when each layout line is a prompt line with its gaps renamed."""
    if not compiled.is_template:
        return None
    layout = TEMPLATE_SLOT_TOKEN.sub(_unreserved_slot_token, compiled.layout.strip("\n"))
    try:
        template = ReportTemplate(layout=layout)
    except ValidationError:
        return None
    slot_ids = template.slot_ids()
    # A reused id would show one value in two gaps the user may have meant as different values.
    if not slot_ids or len(slot_ids) > MAX_TEMPLATE_SLOTS or len(set(slot_ids)) != len(slot_ids):
        return None
    if _table_cell_bound(template.layout) > _MAX_TEMPLATE_TABLE_CELLS:
        return None
    # Event values fill slots, so a slot in a URL would let anyone who can send events choose where a link goes.
    if slot_markdown_contexts(template.layout).in_link_destination or any(
        TEMPLATE_SLOT_TOKEN.search(url) for url in _BARE_URL.findall(template.layout)
    ):
        return None
    if _has_stray_backtick(template.layout) or not _slot_code_spans_hold(template.layout):
        return None
    prompt_lines = [line.strip() for line in cleaned_prompt.splitlines()]
    matched = _matched_prompt_lines(template.layout, prompt_lines)
    if matched is None or _drops_a_template_line(prompt_lines, matched, slot_ids):
        return None
    return template


# The parser pads every table row to the header's width, so a short layout can still expand into
# millions of tokens.
_MAX_TEMPLATE_TABLE_CELLS = 2000


def _table_cell_bound(layout: str) -> int:
    """An upper bound on the cells a parse of the layout's tables could produce."""
    # A table row needs no pipe of its own, so every line counts toward the widest row.
    lines = layout.splitlines()
    widest = max(line.count("|") for line in lines) if lines else 0
    return len(lines) * (widest + 1) if widest else 0


def _slot_code_spans_hold(layout: str) -> bool:
    """Whether every slot stays inside a code span when the slots outside one arrive backticked."""
    in_code = slot_markdown_contexts(layout).in_code
    wrapped = TEMPLATE_SLOT_TOKEN.sub(
        lambda match: match.group(0) if match.start() in in_code else f"`{match.group(0)}`", layout
    )
    return len(slot_markdown_contexts(wrapped).in_code) == len(TEMPLATE_SLOT_TOKEN.findall(layout))


def _has_stray_backtick(layout: str) -> bool:
    """Whether the layout has a backtick outside a code span, which a filled value's backticks could pair with."""
    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(layout)
    return any(child.type == "text" and "`" in child.content for token in tokens for child in token.children or ())


def _matched_prompt_lines(layout: str, prompt_lines: Sequence[str]) -> Optional[list[int]]:
    """The prompt line index of each non-blank layout line, in order, or None when one has no match."""
    position = 0
    matched: list[int] = []
    for line in layout.splitlines():
        literals = TEMPLATE_SLOT_TOKEN.split(line.strip())[::3]
        if literals == [""]:
            continue
        # A gap the compile pass left in the user's own syntax would be delivered as literal text.
        if not _is_markdown_rule(line) and any(_TEMPLATE_GAP.search(literal) for literal in literals):
            return None
        # A line with no text of its own would match any prompt line, such as an instruction.
        if not any(literal.strip() for literal in literals):
            return None
        found = _find_line_with_gaps(prompt_lines, literals, start=position)
        if found is None:
            return None
        matched.append(found)
        position = found + 1
    return matched


def _find_line_with_gaps(prompt_lines: Sequence[str], literals: Sequence[str], *, start: int) -> Optional[int]:
    return next(
        (index for index in range(start, len(prompt_lines)) if _is_line_with_gaps(prompt_lines[index], literals)),
        None,
    )


def _drops_a_template_line(prompt_lines: Sequence[str], matched: Sequence[int], slot_ids: Sequence[str]) -> bool:
    # A dropped line would be frozen and miss its value on every delivery. Inside the template's block
    # no line may be skipped; further away, only a line that names one of its gaps counts, because
    # `<event name>` in an instruction is not a gap.
    paragraph = _paragraph(prompt_lines, matched[0], matched[-1])
    gap_names = _gap_names(slot_ids)
    kept = set(matched)
    for index, prompt_line in enumerate(prompt_lines):
        if index in kept or not prompt_line:
            continue
        if matched[0] < index < matched[-1]:
            return True
        if (index in paragraph and _has_gap(prompt_line)) or _names_a_gap(prompt_line, gap_names):
            return True
    return False


def _is_markdown_rule(line: str) -> bool:
    return _MARKDOWN_RULE.fullmatch(line.strip()) is not None


def _has_gap(line: str) -> bool:
    return not _is_markdown_rule(line) and _TEMPLATE_GAP.search(line) is not None


def _paragraph(lines: Sequence[str], first: int, last: int) -> range:
    while first > 0 and lines[first - 1]:
        first -= 1
    while last < len(lines) - 1 and lines[last + 1]:
        last += 1
    return range(first, last + 1)


def _gap_names(slot_ids: Sequence[str]) -> set[str]:
    stems = (slot_id.removesuffix(_RESERVED_SLOT_SUFFIX) for slot_id in slot_ids)
    return set(slot_ids) | {stem for stem in stems if stem in _RESERVED_SLOT_IDS}


def _names_a_gap(line: str, gap_names: set[str]) -> bool:
    return any(_placeholder_name(token.group()) in gap_names for token in _TEMPLATE_GAP.finditer(line))


def _placeholder_name(token: str) -> str:
    """`{Total signups:2}` → `total_signups`, the form a compiled slot id takes."""
    name = token.strip("{}<>[]").split(":", 1)[0]
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _unreserved_slot_token(match: re.Match[str]) -> str:
    slot_id, decimal_places = parse_slot_token(match)
    if slot_id not in _RESERVED_SLOT_IDS:
        return match.group()
    suffix = f":{decimal_places}" if decimal_places is not None else ""
    return f"{{{{{slot_id}{_RESERVED_SLOT_SUFFIX}{suffix}}}}}"


def _is_line_with_gaps(line: str, literals: Sequence[str]) -> bool:
    """Whether `line` is the literals in order with at least one character in each gap between them."""
    # Not a `.+?`-joined regex: that backtracks exponentially on a long user-written near-match.
    if len(literals) == 1:
        return line == literals[0]
    first, *middle, last = literals
    if not line.startswith(first):
        return False
    position = len(first)
    for literal in middle:
        found = line.find(literal, position + 1)
        if found == -1:
            return False
        position = found + len(literal)
    return line.endswith(last) and len(line) - len(last) > position


@frozen
class TemplateCompilation:
    template: Optional[ReportTemplate]
    # Only a model failure may pass next time. A prompt whose layout failed validation twice fails the
    # same way again, so the plan freezes without a template and later deliveries skip this pass.
    retry: bool = False


def compile_report_template(
    *,
    cleaned_prompt: str,
    team: Team,
    user: User,
    trace_correlation_id: Optional[Union[int, str]] = None,
) -> TemplateCompilation:
    llm, config = _planning_llm(
        team=team,
        user=user,
        stage="template_compile",
        timeout=_TEMPLATE_COMPILE_LLM_TIMEOUT_SECONDS,
        trace_correlation_id=trace_correlation_id,
    )
    structured_llm = llm.with_structured_output(CompiledTemplate, method="json_schema", include_raw=False)
    messages = [("system", render_prompt(TEMPLATE_COMPILE_PROMPT, {"cleaned_prompt": cleaned_prompt}))]
    for attempt in range(_TEMPLATE_COMPILE_ATTEMPTS):
        # Synthesis still writes a report without a template, so a failure here must not fail delivery.
        try:
            compiled = structured_llm.invoke(messages, config=config)
        except Exception:
            logger.warning("ai_subscription.template_compile_failed", team_id=team.id)
            return TemplateCompilation(template=None, retry=True)
        if not isinstance(compiled, CompiledTemplate):
            logger.warning("ai_subscription.template_compile_malformed", team_id=team.id)
            return TemplateCompilation(template=None, retry=True)
        if not compiled.is_template:
            return TemplateCompilation(template=None)
        template = validated_report_template(compiled, cleaned_prompt)
        logger.info("ai_subscription.template_compile", team_id=team.id, attempt=attempt, accepted=template is not None)
        if template is not None:
            return TemplateCompilation(template=template)
    return TemplateCompilation(template=None)


def generate_query_plan(
    *,
    cleaned_prompt: str,
    context_blob: str,
    team: Team,
    user: User,
    trace_correlation_id: Optional[Union[int, str]] = None,
    template: Optional[ReportTemplate] = None,
) -> GeneratedQueryPlan:
    # One planner call at low reasoning effort drops items the prompt asks for, most often the
    # previous-period comparison. A separate coverage pass lists those items first, and a
    # deterministic check sends only the uncovered items to one repair call.
    coverage_llm, coverage_config = _planning_llm(
        team=team,
        user=user,
        stage="coverage",
        timeout=_COVERAGE_LLM_TIMEOUT_SECONDS,
        trace_correlation_id=trace_correlation_id,
    )
    coverage = coverage_llm.with_structured_output(QueryCoverage, method="json_schema", include_raw=False).invoke(
        [("system", render_prompt(COVERAGE_PROMPT, {"context_blob": context_blob, "cleaned_prompt": cleaned_prompt}))],
        config=coverage_config,
    )
    if not isinstance(coverage, QueryCoverage):
        raise PromptRejectedError("Coverage pass returned a malformed checklist.")

    base_prompt = _planner_base_prompt(team, context_blob, cleaned_prompt)
    if template is not None:
        base_prompt += render_prompt(PLAN_TEMPLATE_SUFFIX, {"layout": template.layout})
    planner_llm, planner_config = _planning_llm(
        team=team,
        user=user,
        stage="plan",
        timeout=_PLANNER_LLM_TIMEOUT_SECONDS,
        trace_correlation_id=trace_correlation_id,
    )
    plan = planner_llm.with_structured_output(CoveredQueryPlan, method="json_schema", include_raw=False).invoke(
        [("system", base_prompt + render_prompt(PLAN_COVERAGE_SUFFIX, {"coverage": _render_coverage(coverage.items)}))],
        config=planner_config,
    )
    if not isinstance(plan, CoveredQueryPlan):
        raise PromptRejectedError("Planner returned a malformed plan.")

    failures = check_plan_coverage(coverage, plan)
    kept = [step for step in plan.steps if step_reads_table(step.hogql)]
    logger.info(
        "ai_subscription.plan_coverage",
        team_id=team.id,
        coverage_items=len(coverage.items),
        steps=len(plan.steps),
        constant_steps=len(plan.steps) - len(kept),
        failures=len(failures),
    )
    if failures:
        repair_llm, repair_config = _planning_llm(
            team=team,
            user=user,
            stage="plan_repair",
            timeout=_PLANNER_LLM_TIMEOUT_SECONDS,
            trace_correlation_id=trace_correlation_id,
        )
        repair_prompt = base_prompt + render_prompt(
            PLAN_REPAIR_SUFFIX, {"failures": _format_coverage_failures(failures)}
        )
        # A failed repair still leaves the first plan's valid steps, which is better than no report.
        try:
            repair = repair_llm.with_structured_output(
                CoveredQueryPlan, method="json_schema", include_raw=False
            ).invoke([("system", repair_prompt)], config=repair_config)
        except Exception:
            logger.warning("ai_subscription.plan_repair_failed", team_id=team.id, exc_info=True)
            repair = None
        if isinstance(repair, CoveredQueryPlan):
            repair_steps = [step for step in repair.steps if step_reads_table(step.hogql)]
            kept = _merge_repair_steps(kept, repair_steps, {failure.item.id for failure in failures})
    kept = kept[:MAX_QUERY_PLAN_STEPS]
    if not kept:
        raise PlanGenerationError("Planner returned no step that reads data.")
    remaining = check_plan_coverage(coverage, CoveredQueryPlan(overall_intent=plan.overall_intent, steps=kept))
    if remaining:
        logger.warning(
            "ai_subscription.plan_coverage_incomplete",
            team_id=team.id,
            uncovered_items=[failure.item.id for failure in remaining],
        )
    return GeneratedQueryPlan(
        plan=QueryPlan(
            overall_intent=plan.overall_intent,
            steps=[QueryPlanStep.model_validate(step.model_dump(exclude={"covers"})) for step in kept],
        ),
        uncovered_item_ids=tuple(failure.item.id for failure in remaining),
    )


def build_enriched_prompt(
    *,
    team: Team,
    user: User,
    prompt: Optional[str],
    window: ReportWindow,
    trace_correlation_id: Optional[Union[int, str]] = None,
) -> EnrichedPromptSpec:
    cleaned = sanitize_prompt(prompt)
    relevant_events = _select_relevant_events(team, user, cleaned, trace_correlation_id)
    context_blob = build_context_blob(
        team,
        window,
        relevant_events=relevant_events,
        core_memory_text=_load_core_memory_text(team, user),
    )
    compilation = compile_report_template(
        cleaned_prompt=cleaned, team=team, user=user, trace_correlation_id=trace_correlation_id
    )
    template = compilation.template
    generated = generate_query_plan(
        cleaned_prompt=cleaned,
        context_blob=context_blob,
        team=team,
        user=user,
        trace_correlation_id=trace_correlation_id,
        template=template,
    )
    return EnrichedPromptSpec(
        cleaned_prompt=cleaned,
        context_blob=context_blob,
        plan=generated.plan,
        template=template,
        template_retry=compilation.retry,
        relevant_events=relevant_events,
        coverage_complete=not generated.uncovered_item_ids,
    )


def build_frozen_prompt(
    *,
    team: Team,
    user: User,
    prompt: Optional[str],
    window: ReportWindow,
    ai_query_plan: object,
) -> EnrichedPromptSpec:
    """Rebuild the spec from a persisted plan without either LLM pass — the deterministic reuse path.

    Any invalid stored plan (stale version or bad shape) raises `StoredPlanInvalidError` so the caller
    re-plans live: a plan-schema or prompt-harness change must invalidate frozen plans, never brick
    the subscription.
    """
    cleaned = sanitize_prompt(prompt)
    stored_plan = validate_stored_query_plan(ai_query_plan)
    # Rebuild the property-aware blob from the events the plan was built against — without them the
    # frozen fixer would only see event names, not the per-event properties it needs to repair a
    # wrong field. The version bump guarantees pre-relevant_events envelopes re-plan rather than
    # silently running with an empty list.
    context_blob = build_context_blob(
        team,
        window,
        relevant_events=list(stored_plan.relevant_events),
        core_memory_text=_load_core_memory_text(team, user),
    )
    return EnrichedPromptSpec(
        cleaned_prompt=cleaned,
        context_blob=context_blob,
        plan=stored_plan.plan,
        template=stored_plan.template,
        relevant_events=list(stored_plan.relevant_events),
    )
