"""Which tables a user cannot read among a set of saved queries.

The compile core behind every save-time access gate: publishing a public link, editing an exposed
artifact, and saving a subscription all ask this one question about the acting person.
"""

import copy
from typing import Any

from django.db import DatabaseError

from posthog.hogql.cohort_access import reads_hidden_cohort
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_user
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.hogql_queries.query_runner import get_query_runner_or_none
from posthog.models import Team, User
from posthog.schema_migrations.upgrade import upgrade

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.product_analytics.backend.facade.api import insight_variables_for_team, map_stale_to_latest
from products.product_analytics.backend.facade.contracts import InsightVariableDefinition


def with_current_variable_ids(query: dict[str, Any], team_variables: list[InsightVariableDefinition]) -> dict[str, Any]:
    """The insight's saved variables keyed by the team's current variable ids, as the insight serializer maps them
    before it renders."""
    source = query.get("source")
    if (
        query.get("kind") in ("DataVisualizationNode", "BIVisualizationNode")
        and isinstance(source, dict)
        and isinstance(source.get("variables"), dict)
        and source["variables"]
    ):
        return {**query, "source": {**source, "variables": map_stale_to_latest(source["variables"], team_variables)}}
    return query


def _with_rendered_variable_ids(team: Team, queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The queries, plus each one whose saved variable ids the render remaps. A stale id fails to compile here, but
    the render maps it to the current id by code name and then reads what the value names."""
    team_variables: list[InsightVariableDefinition] | None = None
    expanded: list[dict[str, Any]] = []
    for query in queries:
        if query not in expanded:
            expanded.append(query)
        source = query.get("source") if isinstance(query, dict) else None
        if not (isinstance(source, dict) and isinstance(source.get("variables"), dict) and source["variables"]):
            continue
        if team_variables is None:
            team_variables = insight_variables_for_team(team.pk)
        try:
            mapped = with_current_variable_ids(upgrade(copy.deepcopy(query)), team_variables)
        except (AttributeError, KeyError, TypeError, ValueError):
            # The insight serializer fails on the same variables, so the render can't read what they name.
            continue
        mapped_source = mapped.get("source")
        if (
            isinstance(mapped_source, dict)
            and mapped_source.get("variables") != source["variables"]
            and mapped not in expanded
        ):
            expanded.append(mapped)
    return expanded


def denied_query_resources(
    user: User, team: Team, queries: list[dict[str, Any]], *, check_table_access: bool = True
) -> list[str]:
    """Tables (and runner-level resources) the user can't access among everything the given
    queries read. Each query is compiled (resolved, not executed) as the user, the same resolution
    the read path uses. Non-access compile errors don't gate. Set check_table_access=False
    to check runner access without compiling tables when table ACLs are unavailable.

    "cohort" is denied when a query reads the members of a cohort the user can't read. The membership
    guard only drops those rows for the user, and a shared link reads every cohort."""
    if not queries:
        return []
    queries = _with_rendered_variable_ids(team, queries)

    # One context per distinct modifier set: the schema is built on first prepare and reused. The
    # query's own modifiers must shape it, because a warehouse events mapping can put an expression
    # into the schema, and the run would compile that expression against the same modifiers.
    contexts: dict[str, HogQLContext] = {}
    denied_resources: set[str] = set()
    for query in queries:
        try:
            # get_query_runner unwraps container nodes (DataTableNode, InsightVizNode, ...) itself.
            runner = get_query_runner_or_none(query, team, user=user)
            if runner is None:
                continue
            # Resource-level check first for product runners (logs, metrics, customer analytics, ...)
            runner.validate_query_runner_access(user)
            if not check_table_access:
                continue
            modifiers = create_default_modifiers_for_user(user, team, runner.modifiers)
            context_key = modifiers.model_dump_json()
            context = contexts.get(context_key)
            if context is None:
                context = contexts[context_key] = HogQLContext(
                    team_id=team.pk, team=team, user=user, enable_select_queries=True, modifiers=modifiers
                )
            prepare_ast_for_printing(runner.to_query(), context=context, dialect="clickhouse")
        except UserAccessControlError as e:
            denied_resources.add(e.resource)
        except TableAccessDeniedError as e:
            denied_resources.add(e.table_name)
        except DatabaseError:
            raise
        except Exception:
            # Only access denials gate publishing; anything else is the query's own problem.
            continue
    # Queries share a context, so the check runs once per context. A query that recorded a hidden cohort and then
    # failed to compile still counts.
    if any(reads_hidden_cohort(context) for context in contexts.values()):
        denied_resources.add("cohort")
    return sorted(denied_resources)
