import json
from datetime import datetime, timedelta
from textwrap import dedent
from typing import Any, Literal, Self

import structlog
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableConfig
from posthoganalytics import capture_exception
from pydantic import BaseModel, Field, PrivateAttr

from posthog.schema import (
    EventsNode,
    FilterLogicalOperator,
    MaxRecordingEventFilter,
    MaxRecordingUniversalFilters,
    RecordingsQuery,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.models import Team, User
from posthog.scopes.catalog import APIScopeObject
from posthog.sync import database_sync_to_async

from products.access_control.backend.facade.user_access_control import AccessControlLevel
from products.session_replay.backend.ai.prompts import (
    DATE_FIELDS_PROMPT,
    EVENT_NEGATION_SUPPORTED_PROMPT,
    EVENT_NEGATION_UNSUPPORTED_PROMPT,
    FILTER_EXAMPLES_PROMPT,
    FILTER_FIELDS_TAXONOMY_PROMPT,
    PRODUCT_DESCRIPTION_PROMPT,
    SESSION_REPLAY_EXAMPLES_PROMPT,
    USER_FILTER_OPTIONS_PROMPT,
)
from products.session_replay.backend.facade.contracts import SessionRecordingQueryResult
from products.session_replay.backend.logic import empty_result_diagnosis as diagnosis
from products.session_replay.backend.logic.empty_result_diagnosis import EventSessionLinkage
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery
from products.session_replay.backend.queries.sub_queries.events_subquery import ReplayFiltersEventsSubQuery
from products.session_replay.backend.queries.utils import expand_test_account_filters
from products.session_replay.backend.temporal.count_playlist_items import convert_filters_to_recordings_query

from ee.hogai.chat_agent.taxonomy.agent import TaxonomyAgent
from ee.hogai.chat_agent.taxonomy.nodes import TaxonomyAgentNode, TaxonomyAgentToolsNode
from ee.hogai.chat_agent.taxonomy.toolkit import TaxonomyAgentToolkit
from ee.hogai.chat_agent.taxonomy.tools import base_final_answer
from ee.hogai.chat_agent.taxonomy.types import TaxonomyAgentState
from ee.hogai.context.context import AssistantContextManager
from ee.hogai.tool import MaxTool, ToolMessagesArtifact
from ee.hogai.tool_errors import MaxToolRetryableError
from ee.hogai.utils.feature_flags import has_replay_negative_event_filters_feature_flag
from ee.hogai.utils.types import AssistantState
from ee.hogai.utils.types.base import NodePath
from ee.hogai.utils.untrusted import as_untrusted_data

logger = structlog.get_logger(__name__)


class SessionReplayFilterOptionsToolkit(TaxonomyAgentToolkit):
    def __init__(self, team: Team, user: User) -> None:
        super().__init__(team, user)

    def _get_custom_tools(self) -> list:
        """Get custom tools for filter options."""

        class final_answer(base_final_answer[MaxRecordingUniversalFilters]):
            __doc__ = base_final_answer.__doc__

        return [final_answer]

    def _format_properties(self, props: list[tuple[str, str | None, str | None]]) -> str:
        """
        Override parent implementation to use YAML format instead of XML.
        """
        return self._format_properties_yaml(props)


class SessionReplayFilterNode(TaxonomyAgentNode[TaxonomyAgentState, TaxonomyAgentState[MaxRecordingUniversalFilters]]):
    """Node for generating filtering options for session replay."""

    def __init__(
        self,
        team: Team,
        user: User,
        toolkit_class: type[SessionReplayFilterOptionsToolkit],
    ) -> None:
        super().__init__(team, user, toolkit_class=toolkit_class)

    def _get_system_prompt(self) -> ChatPromptTemplate:
        """Get default system prompts. Override in subclasses for custom prompts."""
        all_messages = [
            PRODUCT_DESCRIPTION_PROMPT,
            SESSION_REPLAY_EXAMPLES_PROMPT,
            FILTER_FIELDS_TAXONOMY_PROMPT,
            DATE_FIELDS_PROMPT,
            *super()._get_default_system_prompts(),
        ]
        system_messages = [("system", message) for message in all_messages]
        return ChatPromptTemplate(system_messages, template_format="mustache")


class SessionReplayFilterOptionsToolsNode(
    TaxonomyAgentToolsNode[TaxonomyAgentState, TaxonomyAgentState[MaxRecordingUniversalFilters]]
):
    """Node for generating filtering options for session replay."""

    def __init__(
        self,
        team: Team,
        user: User,
        toolkit_class: type[SessionReplayFilterOptionsToolkit],
    ) -> None:
        super().__init__(team, user, toolkit_class=toolkit_class)


class SessionReplayFilterOptionsGraph(
    TaxonomyAgent[TaxonomyAgentState, TaxonomyAgentState[MaxRecordingUniversalFilters]]
):
    """Graph for generating filtering options for session replay."""

    def __init__(self, team: Team, user: User) -> None:
        super().__init__(
            team,
            user,
            loop_node_class=SessionReplayFilterNode,
            tools_node_class=SessionReplayFilterOptionsToolsNode,
            toolkit_class=SessionReplayFilterOptionsToolkit,
        )


class SearchSessionRecordingsArgs(BaseModel):
    change: str = Field(
        description=(
            "The specific change to be made to recordings filters, briefly described. "
            "Include ALL relevant details that may or may not be needed, as the tool won't receive the history of this conversation."
        )
    )


class SearchSessionRecordingsTool(MaxTool):
    name: str = "search_session_recordings"
    description: str = """
    - Update session recordings filters on this page, in order to search for session recordings.
    - When to use the tool:
      * When the user asks to update session recordings filters
        - "update" synonyms: "change", "modify", "adjust", and similar
        - "session recordings" synonyms: "sessions", "recordings", "replays", "user sessions", and similar
      * When the user asks to search for session recordings
        - "search for" synonyms: "find", "look up", and similar
    - When NOT to use the tool:
      * When the user asks to summarize session recordings
    """
    context_prompt_template: str = (
        "Current recordings filters are: {current_filters}.\nCurrent session ID being viewed: {current_session_id}."
    )
    args_schema: type[BaseModel] = SearchSessionRecordingsArgs

    def get_required_resource_access(
        self,
    ) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("session_recording", "viewer")]

    async def _invoke_graph(self, change: str) -> dict[str, Any] | Any:
        """
        Reusable method to call graph to avoid code/prompt duplication and enable
        different processing of the results, based on the place the tool is used.
        """
        graph = SessionReplayFilterOptionsGraph(team=self._team, user=self._user)
        pretty_filters = json.dumps(self.context.get("current_filters", {}), indent=2)
        # Not providing current session id to the prompt, as it's not required for the filtering logic, only as a context
        user_prompt = USER_FILTER_OPTIONS_PROMPT.format(change=change, current_filters=pretty_filters)
        graph_context = {
            "change": user_prompt,
            "output": None,
            "tool_progress_messages": [],
            "billable": True,
            **self.context,
        }
        result = await graph.compile_full_graph().ainvoke(graph_context)
        return result

    async def _arun_impl(self, change: str) -> tuple[str, MaxRecordingUniversalFilters]:
        result = await self._invoke_graph(change)
        if type(result["output"]) is not MaxRecordingUniversalFilters:
            content = result["intermediate_steps"][-1][0].tool_input
            filters = MaxRecordingUniversalFilters.model_validate(self.context.get("current_filters", {}))
        else:
            try:
                content = "✅ Updated session recordings filters."
                filters = MaxRecordingUniversalFilters.model_validate(result["output"])
            except Exception as e:
                raise ValueError(f"Failed to generate MaxRecordingUniversalFilters: {e}")
        return content, filters


DIAGNOSIS_MAX_EXECUTION_TIME = 30


def _recordings_filters_description(event_negation_prompt: str) -> str:
    return dedent(f"""
        User's question converted into a recordings query.

        {PRODUCT_DESCRIPTION_PROMPT}

        {SESSION_REPLAY_EXAMPLES_PROMPT}

        {FILTER_FIELDS_TAXONOMY_PROMPT}

        {DATE_FIELDS_PROMPT}

        # Property Types and Discovery

        A session recording contains events and entities. When filtering, you must understand which property type to use:

        **ENTITY PROPERTIES** (person, session, group):
        - **Person properties**: User attributes (email, name, country, custom fields). **MUST use read_taxonomy to discover available person properties.**
        - **Session properties**: Session-level data (device type, browser, OS, screen size, start timestamp). **MUST use read_taxonomy to discover available session properties.**
        - **Group properties**: Organization/account attributes (plan tier, company name). **MUST use read_taxonomy to discover group properties for specific group types.** The defined group types are: {{{{#groups}}}} {{{{.}}}}s,{{{{/groups}}}}.

        **EVENT PROPERTIES**:
        - Properties of specific events that occurred during the recording (e.g., URL visited, button clicked). **MUST use read_taxonomy to discover properties for specific event names.**

        **RECORDING PROPERTIES**:
        - Recording-level metrics: `console_error_count`, `click_count`, `keypress_count`, `mouse_activity_count`, `activity_score`. Use `type: "recording"`.
        - These are built-in and don't require discovery via read_taxonomy.
        - **CRITICAL**: These are NOT events. There are no events named `$keypress`, `$click`, or `$console_error`. Never use event-type filters for recording metrics.

        **IMPORTANT — `element` is NOT a top-level filter type**: The top-level `filter_group.values` only accept types: `event`, `person`, `session`, `recording`, `group`, and `events`. Use `element` property filters only inside an `events` filter for an autocaptured interaction such as `$autocapture` or `$rageclick`. Example: `{{"id": "$autocapture", "type": "events", "properties": [{{"key": "text", "type": "element", "value": "Sign Up", "operator": "icontains"}}]}}`. This can match interacted-with element text/selectors, not arbitrary text that was merely visible on screen. If the user asks for text that was only visible, explain the limitation and only fall back to another verified event/property if one exists. Valid element property keys are: `tag_name`, `text`, `href`, `selector`.

        **CRITICAL**: ALWAYS use read_taxonomy to discover properties before creating filters. Never assume property names or values exist without verification. If you can't find an exact property match, try the next best match. Do not call the same tool twice for the same entity/event.

        # Property Value Matching

        When using discovered property values:
        - **Related but not synonyms**: Use the user's original value. Example: User asks for browser "Chrome", tool returns ["Firefox", "Safari"] -> use "Chrome" (related concept)
        - **Synonyms or variants**: Use the discovered value. Example: User asks for city "New York", tool returns ["New York City", "NYC"] -> use "New York City" (synonym)

        # Common Properties

        **Event**: `$device_type` (Mobile/Desktop/Tablet), `$browser`, `$os`, `$screen_width`, `$screen_height`, `$current_url`, `$pathname`
        **Session**: `$session_duration`, `$channel_type`, `$entry_current_url`, `$entry_pathname`, `$is_bounce`, `$pageview_count`
        **Person**: `$geoip_country_code` (US/UK/FR), `$geoip_city_name`, custom fields
        **Recording**: `console_error_count`, `click_count`, `keypress_count`, `mouse_activity_count`, `activity_score`

        # Filter Completion Strategy

        Always aim to complete filters as much as possible:
        - **FIRST**: Use read_taxonomy to discover ALL relevant properties and events
        - If you found most properties but are missing some, return what you have (user can refine later)
        - If you've found very few properties, use read_taxonomy again or ask for clarification
        - Don't get stuck on perfect matches - use reasonable approximations when appropriate
        - **Remember**: Property discovery with read_taxonomy is MANDATORY before filter creation

        # Filter Structure

        ## filter_group (REQUIRED)
        Two-level nested structure with AND/OR logic.
        **Empty filter** (all recordings):
        ```json
        {{"type":"AND","values":[{{"type":"AND","values":[]}}]}}
        ```

        ## duration (REQUIRED)
        Array of duration constraints. Default to `[]` unless user asks about recording length.
        Duration types: "duration", "active_seconds", "inactive_seconds"
        Example (longer than 5 minutes):
        ```json
        {{"duration":[{{"key":"duration","type":"recording","operator":"gt","value":300}}]}}
        ```

        ## Date Range
        - **date_from**: "-7d" (relative), "2025-01-15" (absolute). Default: "-3d"
        - **date_to**: null (current time, default) or "2025-01-20" (absolute)

        ## Ordering
        - **order**: "start_time" (default), "duration", "console_error_count", "activity_score", etc.
        - **order_direction**: "DESC" (default), "ASC"

        ## Test Accounts
        - **filter_test_accounts**: true (recommended, exclude test accounts), false/null (include all)

        ## Specific Recordings
        - **session_ids**: array of session ids, to pin the result to exactly those recordings. Use it to show the sessions you are already talking about, for example the ones you just summarized.
        - `$session_id` is not a session property, so never filter on it in `filter_group` — pass the ids in `session_ids` instead.

        # Operators by Data Type
        **String**: "exact", "is_not", "icontains", "not_icontains", "regex", "not_regex", "is_set", "is_not_set"
        **Numeric**: "exact", "is_not", "gt", "gte", "lt", "lte", "is_set", "is_not_set"
        **DateTime**: "is_date_exact", "is_not", "is_date_before", "is_date_after", "is_set", "is_not_set"
        **Boolean**: "exact", "is_not", "is_set", "is_not_set"
        Note: "exact" and "is_not" accept arrays of multiple values.
        **Operator Selection Tips:**
        - Use "icontains" for URLs (handles parameters/query strings)
        - Use "exact" for enumerated values (device type, browser, country codes)
        - Use "gt"/"lt" for counts and metrics


        {FILTER_EXAMPLES_PROMPT}

        {event_negation_prompt}

        # Critical Reminders

        1. **Property discovery**: ALWAYS use read_taxonomy to discover ALL properties and events before creating filters - never assume they exist
        2. **Don't repeat tool calls**: If a property isn't found, try the next best option
        3. **Minimalism**: Only include essential filters
        4. **Defaults**: date_from="-3d", duration=[], filter_test_accounts=true
        5. **Duration placement**: Duration filters go in `duration` array, NOT filter_group
        6. **Value types**: Arrays for "exact"/"is_not", single values for comparisons
        7. **Output format**: Valid JSON object only, no markdown or explanatory text
        8. **Silence**: Do not output when performing taxonomy exploration, just use the tools
        9. **Recording properties are NOT events**: `keypress_count`, `click_count`, `console_error_count`, `mouse_activity_count`, `activity_score` always use `type: "recording"`. Events like `$keypress` or `$click` do not exist.
        """).strip()


def _get_recordings_with_filters(
    team: Team, user: User, recordings_query: RecordingsQuery
) -> SessionRecordingQueryResult:
    with tags_context(
        product=Product.MAX_AI,
        feature=Feature.POSTHOG_AI,
        team_id=team.pk,
        org_id=team.organization_id,
    ):
        return SessionRecordingListFromQuery(
            team=team, query=recordings_query, hogql_query_modifiers=None, user=user
        ).run()


class FilterSessionRecordingsToolArgs(BaseModel):
    recordings_filters: MaxRecordingUniversalFilters = Field(
        description=_recordings_filters_description(EVENT_NEGATION_UNSUPPORTED_PROMPT)
    )


class FilterSessionRecordingsWithEventNegationToolArgs(BaseModel):
    recordings_filters: MaxRecordingUniversalFilters = Field(
        description=_recordings_filters_description(EVENT_NEGATION_SUPPORTED_PROMPT)
    )


class FilterSessionRecordingsTool(MaxTool):
    name: Literal["filter_session_recordings"] = "filter_session_recordings"
    args_schema: type[BaseModel] = FilterSessionRecordingsToolArgs
    description: str = dedent("""
        Use this tool to retrieve a list of filtered session recordings by creating a recordings query. The list is shown to the user as a widget.
        # When to use the tool:
        - The user asks to update session recordings filters
          - "update" synonyms: "change", "modify", "adjust", and similar
          - "session recordings" synonyms: "sessions", "recordings", "replays", "user sessions", and similar
        - The user asks to search for session recordings
          - "search for" synonyms: "find", "look up", and similar
        - The user asks to summarize session recordings

        When on the replay page, the tool will update the filters in the page.
        """).strip()
    context_prompt_template: str = "Current recordings filters are: {{{current_filters}}}.\nCurrent session ID being viewed: {{{current_session_id}}}."

    _allow_event_negation: bool = PrivateAttr(default=False)

    @classmethod
    async def create_tool_class(
        cls,
        *,
        team: Team,
        user: User,
        node_path: tuple[NodePath, ...] | None = None,
        state: AssistantState | None = None,
        config: RunnableConfig | None = None,
        context_manager: AssistantContextManager | None = None,
    ) -> Self:
        # Event negation stays behind the same flag as the "Did not perform" option in the replay filters UI
        allow_event_negation = await database_sync_to_async(has_replay_negative_event_filters_feature_flag)(team, user)
        tool = cls(
            team=team,
            user=user,
            node_path=node_path,
            state=state,
            config=config,
            context_manager=context_manager,
            args_schema=(
                FilterSessionRecordingsWithEventNegationToolArgs
                if allow_event_negation
                else FilterSessionRecordingsToolArgs
            ),
        )
        tool._allow_event_negation = allow_event_negation
        return tool

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("session_recording", "viewer")]

    async def _arun_impl(
        self, recordings_filters: MaxRecordingUniversalFilters
    ) -> tuple[str, ToolMessagesArtifact | None]:
        if not self._allow_event_negation and self._has_negated_event(recordings_filters):
            raise MaxToolRetryableError(
                "Excluding sessions by event is not available. Remove `negation` from every event filter, "
                "and tell the user that this filter is not available."
            )

        # Convert filters to recordings query and execute
        recordings_query = convert_filters_to_recordings_query(recordings_filters.model_dump(exclude_none=True))

        try:
            query_results = await database_sync_to_async(_get_recordings_with_filters, thread_sensitive=False)(
                self._team, self._user, recordings_query
            )
        except Exception as e:
            capture_exception(e)
            content = f"⚠️ Updated session recordings filters, but encountered an issue fetching results: {e}"
        else:
            total_count = len(query_results.results)
            if total_count == 0:
                content = "✅ Filtered session recordings. No recordings found matching these criteria."
                content += await self._diagnose_empty_result(recordings_query)
            elif total_count == 1:
                content = "✅ Filtered session recordings. Found 1 recording matching these criteria:\n\n"
                content += as_untrusted_data("recordings", [self._format_recording_metadata(query_results.results[0])])
            else:
                content = f"✅ Filtered session recordings. Found {total_count} recordings matching these criteria:\n\n"
                # Include metadata for up to first 5 recordings
                lines = [
                    f"{i + 1}. {self._format_recording_metadata(recording)}"
                    for i, recording in enumerate(query_results.results[:5])
                ]
                # Session ids, distinct ids and URLs come from the end user's SDK, so they are fenced as data.
                content += as_untrusted_data("recordings", lines) + "\n"
                if total_count > 5:
                    content += f"\n...and {total_count - 5} more recordings"
        return content, None

    @staticmethod
    def _has_negated_event(recordings_filters: MaxRecordingUniversalFilters) -> bool:
        return any(
            isinstance(value, MaxRecordingEventFilter) and value.negation
            for group in recordings_filters.filter_group.values
            for value in group.values
        )

    async def _diagnose_empty_result(self, recordings_query: RecordingsQuery) -> str:
        try:
            linkages = await database_sync_to_async(self._get_event_session_linkage, thread_sensitive=False)(
                recordings_query
            )
        except Exception as e:
            capture_exception(e)
            logger.warning("failed_to_diagnose_empty_recordings_result", error=str(e))
            return ""
        if not linkages:
            return ""

        return diagnosis.describe(
            diagnosis.diagnose(
                linkages,
                match_any=recordings_query.operand == FilterLogicalOperator.OR_,
                recording_enabled=self._team.session_recording_opt_in,
            )
        )

    def _get_event_session_linkage(self, recordings_query: RecordingsQuery) -> tuple[EventSessionLinkage, ...]:
        """Count, per filtered event, how many events matched the filter and how many carry a session id.

        Reuses the search's own entity predicates and event date bounds so the counts describe the
        rows the search actually scanned. Actions and "any event" entries are skipped.
        """
        events_query = ReplayFiltersEventsSubQuery(team=self._team, query=recordings_query)
        entities = [e for e in events_query.event_entities if isinstance(e, EventsNode) and e.event is not None]
        if not entities:
            return ()

        predicates = events_query._event_predicates(entities, self._team)
        has_session_id = ast.Call(name="notEmpty", args=[ast.Field(chain=["properties", "$session_id"])])
        select: list[ast.Expr] = []
        for predicate in predicates:
            select.append(ast.Call(name="countIf", args=[predicate]))
            select.append(ast.Call(name="countIf", args=[ast.And(exprs=[predicate, has_session_id])]))

        where: list[ast.Expr] = [
            ast.Or(exprs=predicates) if len(predicates) > 1 else predicates[0],
            ast.CompareOperation(
                op=ast.CompareOperationOp.LtEq, left=ast.Field(chain=["timestamp"]), right=ast.Call(name="now", args=[])
            ),
        ]
        if (date_from := events_query._events_date_from()) is not None:
            where.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.GtEq,
                    left=ast.Field(chain=["timestamp"]),
                    right=ast.Constant(value=date_from),
                )
            )
        if recordings_query.date_to:
            where.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.LtEq,
                    left=ast.Field(chain=["timestamp"]),
                    right=ast.Constant(value=events_query.query_date_range.date_to() + timedelta(days=1)),
                )
            )
        if recordings_query.filter_test_accounts:
            where.append(property_to_expr(expand_test_account_filters(self._team), team=self._team))

        with tags_context(
            product=Product.MAX_AI,
            feature=Feature.POSTHOG_AI,
            team_id=self._team.pk,
            org_id=self._team.organization_id,
        ):
            response = execute_hogql_query(
                query_type="FilterSessionRecordingsEmptyResultDiagnosis",
                query=ast.SelectQuery(
                    select=select,
                    select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
                    where=ast.And(exprs=where),
                ),
                team=self._team,
                user=self._user,
                settings=HogQLGlobalSettings(max_execution_time=DIAGNOSIS_MAX_EXECUTION_TIME),
            )

        row = response.results[0] if response.results else [0] * len(select)
        return tuple(
            EventSessionLinkage(event=entity.name or str(entity.event), total=row[2 * i], linked=row[2 * i + 1])
            for i, entity in enumerate(entities)
        )

    def _format_recording_metadata(self, recording: dict[str, Any]) -> str:
        """Format recording metadata for display."""
        parts = []

        # Follow-up tools take the session id, so it must reach the model's text, not only the frontend.
        session_id = recording.get("session_id")
        if session_id:
            parts.append(f"session_id={session_id}")

        # Person/distinct_id
        distinct_id = recording.get("distinct_id", "Unknown")
        parts.append(f"User: {distinct_id}")

        # Start time
        start_time = recording.get("start_time")
        if start_time:
            try:
                # start_time can be either a datetime object (from ClickHouse) or a string
                if isinstance(start_time, datetime):
                    dt = start_time
                else:
                    dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
                parts.append(f"Started: {dt.strftime('%Y-%m-%d %H:%M:%S UTC')}")
            except (ValueError, AttributeError):
                parts.append(f"Started: {start_time}")

        # Duration
        duration = recording.get("duration")
        if duration is not None:
            minutes, seconds = divmod(int(duration), 60)
            hours, minutes = divmod(minutes, 60)
            if hours > 0:
                parts.append(f"Duration: {hours}h {minutes}m {seconds}s")
            elif minutes > 0:
                parts.append(f"Duration: {minutes}m {seconds}s")
            else:
                parts.append(f"Duration: {seconds}s")

        # Activity metrics
        click_count = recording.get("click_count")
        keypress_count = recording.get("keypress_count")
        if click_count is not None or keypress_count is not None:
            activity_parts = []
            if click_count is not None:
                activity_parts.append(f"{click_count} clicks")
            if keypress_count is not None:
                activity_parts.append(f"{keypress_count} keypresses")
            parts.append(f"Activity: {', '.join(activity_parts)}")

        # Console errors
        console_error_count = recording.get("console_error_count")
        if console_error_count is not None and console_error_count > 0:
            parts.append(f"Console errors: {console_error_count}")

        # Active/inactive seconds
        active_seconds = recording.get("active_seconds")
        inactive_seconds = recording.get("inactive_seconds")
        if active_seconds is not None:
            parts.append(f"Active: {int(active_seconds)}s")
        if inactive_seconds is not None:
            parts.append(f"Inactive: {int(inactive_seconds)}s")

        # First URL
        first_url = recording.get("first_url")
        if first_url:
            parts.append(f"First URL: {first_url}")

        # Ongoing status
        ongoing = recording.get("ongoing")
        if ongoing:
            parts.append("Status: Ongoing")

        return " | ".join(parts)
