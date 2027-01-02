"""Which tables a user cannot read among a set of saved queries.

The compile core behind every save-time access gate: publishing a public link, editing an exposed
artifact, and saving a subscription all ask this one question about the acting person.
"""

import copy
from typing import Any, Optional

from django.db import DatabaseError

import structlog
import posthoganalytics

from posthog.schema import QuerySchemaRoot

from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_user
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.api.services.query import query_runner_for_dict
from posthog.hogql_queries.apply_dashboard_filters import (
    apply_dashboard_filters_to_dict,
    apply_dashboard_variables_to_dict,
    resolve_effective_dashboard_filters,
)
from posthog.hogql_queries.query_runner import QueryRunner, get_query_runner_or_none
from posthog.models import Team, User
from posthog.schema_migrations.upgrade import upgrade

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.product_analytics.backend.facade.api import insight_variables_for_team, map_stale_to_latest

logger = structlog.get_logger(__name__)

QUERY_GATE_METRIC = "access_control.query_gate.queries"


def _query_runner(query: dict[str, Any], team: Team, user: User) -> tuple[Optional[QueryRunner], str]:
    try:
        return query_runner_for_dict(team, query, user=user), "validated"
    except (UserAccessControlError, TableAccessDeniedError, DatabaseError):
        raise
    except Exception:
        # Execution does not run a query that fails to copy, upgrade or validate. The raw lookup still checks
        # what it can resolve, so the gate never refuses less than it did before the validated lookup.
        return get_query_runner_or_none(query, team, user=user), "raw_fallback"


def _record_gate_query(lookup: str, outcome: str) -> None:
    client = posthoganalytics.default_client
    if client is None:
        return
    try:
        client.metrics.count(QUERY_GATE_METRIC, 1, attributes={"lookup": lookup, "outcome": outcome})
    except Exception:
        logger.warning("query_gate_metric_failed", exc_info=True)


def denied_query_resources(
    user: User, team: Team, queries: list[dict[str, Any]], *, check_table_access: bool = True
) -> list[str]:
    """Tables (and runner-level resources) the user can't access among everything the given
    queries read. Each query is compiled (resolved, not executed) as the user, the same resolution
    the read path uses. Non-access compile errors don't gate. Set check_table_access=False
    to check runner access without compiling tables when table ACLs are unavailable."""
    if not queries:
        return []

    # One context per distinct modifier set: the schema is built on first prepare and reused. The
    # query's own modifiers must shape it, because a warehouse events mapping can put an expression
    # into the schema, and the run would compile that expression against the same modifiers.
    contexts: dict[str, HogQLContext] = {}
    denied_resources: set[str] = set()
    for query in _with_remapped_variables(team, queries):
        lookup, outcome = "unresolved", "allowed"
        try:
            # Find the runner the way execution does. Kinds that execution answers without a runner
            # (DatabaseSchemaQuery, HogQLMetadata, HogQLAutocomplete) resolve to None and are not checked here.
            runner, lookup = _query_runner(query, team, user)
            if runner is None:
                outcome = "no_runner"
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
            outcome = "denied"
            denied_resources.add(e.resource)
        except TableAccessDeniedError as e:
            outcome = "denied"
            denied_resources.add(e.table_name)
        except DatabaseError:
            outcome = "error"
            raise
        except Exception:
            # Only access denials gate publishing; anything else is the query's own problem.
            outcome = "error"
            continue
        finally:
            _record_gate_query(lookup, outcome)
    return sorted(denied_resources)


def _in_stored_order(variables: dict[str, Any]) -> dict[str, Any]:
    """The bindings in the key order Postgres jsonb stores them in (shorter keys first, then bytewise), so when two
    stale ids map to one variable the check keeps the same binding a later render of the saved query keeps."""
    return dict(sorted(variables.items(), key=lambda item: (len(item[0].encode()), item[0].encode())))


def _with_remapped_variables(team: Team, queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each query, plus a copy with stale variable ids mapped to the team's variables by code name.
    Insight rendering compiles the mapped copy and a notebook's inline query compiles the original,
    so a check must cover both."""
    team_variables = None
    result: list[dict[str, Any]] = []
    for query in queries:
        result.append(query)
        source = query.get("source") if isinstance(query, dict) else None
        if (
            isinstance(source, dict)
            and query.get("kind") in ("DataVisualizationNode", "BIVisualizationNode")
            and isinstance(source.get("variables"), dict)
            and source["variables"]
        ):
            if team_variables is None:
                team_variables = insight_variables_for_team(team.pk)
            remapped = {
                **query,
                "source": {
                    **source,
                    "variables": map_stale_to_latest(_in_stored_order(source["variables"]), team_variables),
                },
            }
            if remapped != query:
                result.append(remapped)
    return result


def dashboard_tile_query(
    team: Team, query: dict[str, Any], dashboard_filters: Any, tile_overrides: Any, dashboard_variables: Any
) -> dict[str, Any]:
    """The query a dashboard tile runs: the insight's query with the dashboard's filters, the tile's
    overrides and the dashboard's variables applied as rendering applies them. A filter can change
    what a query reads, such as a HogQL `{filters}` placeholder that binds to a subquery, so an
    access check must compile this query rather than the insight's own."""
    try:
        # Copied, because applying variables writes into the query, and callers pass the insight's own.
        query = upgrade(copy.deepcopy(query))
        effective = resolve_effective_dashboard_filters(
            query,
            dashboard_filters if isinstance(dashboard_filters, dict) else None,
            tile_overrides if isinstance(tile_overrides, dict) else None,
        )
        # Rendering drops the properties the filters override, then validates, which fills defaults such as an
        # omitted `source.kind`; filters skip a source without one.
        validated = QuerySchemaRoot.model_validate(effective.query).root.model_dump(exclude_none=True)
        tile_query = apply_dashboard_filters_to_dict(validated, effective.filters, team)
        if isinstance(dashboard_variables, dict) and dashboard_variables:
            tile_query = apply_dashboard_variables_to_dict(tile_query, dashboard_variables, team)
    except Exception:
        # Filters that don't apply fail the render too; the filter-leaf check still covers them.
        return query
    return tile_query


def dashboard_tile_queries(
    team: Team, query: dict[str, Any], dashboard_filters: Any, tile_overrides: Any, dashboard_variables: Any
) -> list[dict[str, Any]]:
    """The tile's query as rendered, plus the insight's own query. A render that can't apply an
    override, and a subscription snapshot, both run the insight's own query, so a check must cover it too."""
    tile_query = dashboard_tile_query(team, query, dashboard_filters, tile_overrides, dashboard_variables)
    return [tile_query] if tile_query == query else [tile_query, query]
