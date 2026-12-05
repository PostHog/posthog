"""Shared wiring for the MCP analytics HogQL query runners.

The access gate and date-range construction are identical across every MCP
analytics runner; keeping them here means a runner is just its query shape plus
its harness-label SQL.
"""

import json
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from posthog.schema import EmptyPropertyFilter, EventPropertyFilter, PersonPropertyFilter, SessionPropertyFilter

from posthog.hogql import ast
from posthog.hogql.errors import QueryError
from posthog.hogql.parser import parse_expr
from posthog.hogql.property import property_to_expr

from posthog.hogql_queries.query_runner import AR, AnalyticsQueryRunner
from posthog.hogql_queries.utils.query_date_range import QueryDateRange

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.mcp_analytics.backend.constants import MCP_FEEDBACK_EVENT, MCP_MISSING_CAPABILITY_EVENT
from products.mcp_analytics.backend.custom_harnesses import custom_harness_rules

if TYPE_CHECKING:
    from posthog.schema import AnyPropertyFilterDiscriminated, DateRange, IntervalType

    from posthog.models.team import Team
    from posthog.models.user import User

# The effective tool name for new-SDK events: the inner tool when the call went through the
# single-exec wrapper, including calls rejected before dispatch. Discovery verbs only
# describe a tool, so their target must not count as an execution attempt.
EFFECTIVE_TOOL_SQL = """coalesce(
    nullIf(toString(properties.$mcp_exec_tool_call_name), ''),
    if(properties.$mcp_tool_name = 'exec' AND properties.$mcp_exec_verb = 'call',
       nullIf(nullIf(toString(properties.$mcp_exec_target_tool), ''), 'unrecognized'), NULL),
    toString(properties.$mcp_tool_name)
)"""
# The description of the *effective* tool: for single-exec calls the inner tool's
# $mcp_exec_tool_call_description, else the directly-registered $mcp_tool_description.
# Without this, an inner tool's description would resolve to the exec wrapper's text
# (another tool's description) — a tool-level disclosure.
EFFECTIVE_DESCRIPTION_SQL = (
    "coalesce(nullIf(toString(properties.$mcp_exec_tool_call_description), ''), "
    f"if(({EFFECTIVE_TOOL_SQL}) = toString(properties.$mcp_tool_name), "
    "toString(properties.$mcp_tool_description), NULL))"
)
# One MCP conversation: the id the client sent in `_meta` (the server derives `$session_id` from it),
# else the SDK's own session id, falling back to the PostHog session id.
CONVERSATION_ID_SQL = (
    "if(toString(properties.$mcp_session_source) = 'client_metadata', toString(properties.$session_id), "
    "coalesce(nullIf(toString(properties.$mcp_session_id), ''), toString(properties.$session_id)))"
)
# Marker the posthog-node MCP analytics SDK stamps on the events it sends.
NEW_SDK_SOURCE = "posthog_mcp_analytics"


def missing_capability_report_expr() -> ast.Expr:
    """Events that report a capability an agent needed and could not find.

    `reportMissing` emits `$mcp_missing_capability` from `get_more_tools`. `collectFeedback`
    emits `$mcp_feedback` from `send_feedback`, and only its `missing_capability` type is such a
    report. Both SDKs put the report text in `$mcp_intent`.
    """
    return parse_expr(
        "event = {missing_capability_event} OR (event = {feedback_event} AND properties.$mcp_feedback_type = 'missing_capability')",
        placeholders={
            "missing_capability_event": ast.Constant(value=MCP_MISSING_CAPABILITY_EVENT),
            "feedback_event": ast.Constant(value=MCP_FEEDBACK_EVENT),
        },
    )


def mcp_source_expr() -> ast.Expr:
    """The `$mcp_source = NEW_SDK_SOURCE` predicate alone, without the tool-name predicate.

    Used where a query must scan every tool's new-SDK calls (e.g. a share denominator)
    instead of scoping to one effective tool.
    """
    return parse_expr("properties.$mcp_source = {source}", placeholders={"source": ast.Constant(value=NEW_SDK_SOURCE)})


def effective_tool_expr(tool: str) -> ast.Expr:
    """The effective-tool equality predicate alone, bound as ast.Constant.

    Used to materialize a per-row boolean column so one scan can produce both a
    tool-scoped aggregate and an all-tools total in the same query.
    """
    return parse_expr(
        "{EFFECTIVE_TOOL_SQL} = {tool}",
        placeholders={"EFFECTIVE_TOOL_SQL": parse_expr(EFFECTIVE_TOOL_SQL), "tool": ast.Constant(value=tool)},
    )


def tool_scope_exprs(tool: str) -> list[ast.Expr]:
    """Predicates scoping new-SDK $mcp_tool_call events to one effective tool.

    `tool` is bound as an ast.Constant, never string-interpolated.
    """
    return [effective_tool_expr(tool), mcp_source_expr()]


def shared_filter_exprs(
    team: "Team",
    properties: "Sequence[AnyPropertyFilterDiscriminated] | None",
    filter_test_accounts: bool | None,
) -> list[ast.Expr]:
    """Property filters plus, when enabled, the team's default test-account exclusions.

    Every MCP analytics runner that accepts the dashboard's shared property filters and
    "Filter out internal and test users" switch applies them through this one expression,
    so the two behave identically everywhere they're wired in.
    """
    all_properties = [
        property_filter for property_filter in properties or [] if not isinstance(property_filter, EmptyPropertyFilter)
    ]
    if any(
        not isinstance(property_filter, EventPropertyFilter | PersonPropertyFilter | SessionPropertyFilter)
        for property_filter in all_properties
    ):
        raise QueryError("Only event, person, and session property filters are supported.")
    if filter_test_accounts:
        all_properties += team.test_account_filters or []
    return [property_to_expr(all_properties, team)] if all_properties else []


def isoformat_timestamp(value: datetime | None) -> str:
    """An event time as ISO 8601 with its UTC offset, or "" when absent.

    HogQL returns timestamps in the team's timezone. `toString()` in the query drops that offset,
    so the browser parses the string as its own local time and shows the event shifted by the
    difference between the two timezones.
    """
    return value.isoformat() if value else ""


def display_person_properties(*, email: str, name: str) -> str:
    """JSON of only the person fields a row's person cell renders, omitting blanks.

    Shared by every runner that returns a person alongside a row, so none of them
    ships the whole ``person.properties`` blob to the client.
    """
    return json.dumps({k: v for k, v in (("email", email), ("name", name)) if v})


# Gates these runners behind the same RBAC resource the product's DRF endpoints require, so the
# generic /query/ endpoint can't bypass it (see the "mcp_analytics" entry in ACCESS_CONTROL_RESOURCES).
def validate_mcp_analytics_access(team: "Team", user: "User") -> bool:
    if not authorization.check(
        resource=Resource(type=ResourceType.MCP_ANALYTICS, project_id=team.pk),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    ):
        raise UserAccessControlError("mcp_analytics", "viewer")
    return True


def mcp_query_date_range(
    team: "Team", date_range: "DateRange | None", interval: "IntervalType | None" = None
) -> QueryDateRange:
    # Runners that bucket should pass their interval: QueryDateRange only leaves a relative
    # date_from untruncated at minute and second granularity, so without it a "last hour" window
    # starts at the top of the hour and pulls up to an extra interval of calls.
    return QueryDateRange(
        date_range=date_range,
        team=team,
        interval=interval,
        now=datetime.now(team.timezone_info),
    )


class HarnessLabelQueryRunner(AnalyticsQueryRunner[AR]):
    """A runner whose results carry harness labels, which depend on the team's custom harness rules."""

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()
        # Without the rules in the key, a save keeps serving cached results with the old labels until they expire.
        if rules := custom_harness_rules(self.team):
            payload["mcp_custom_harness_rules"] = [[rule.name, rule.pattern] for rule in rules]
        return payload
