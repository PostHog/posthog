"""Which tables a user cannot read among a set of saved queries.

The compile core behind every save-time access gate: publishing a public link, editing an exposed
artifact, and saving a subscription all ask this one question about the acting person.
"""

from typing import Any

from django.db import DatabaseError

from posthog.hogql.context import HogQLContext
from posthog.hogql.direct_connection import get_direct_connection_source
from posthog.hogql.errors import ExposedHogQLError, TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_user
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.hogql_queries.query_runner import get_query_runner_or_none
from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.product_analytics.backend.facade.api import viewable_saved_queries


class UnverifiableQueryError(Exception):
    """A strict check could not tell which data a query reads."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def denied_query_resources(
    user: User,
    team: Team,
    queries: list[dict[str, Any]],
    *,
    check_table_access: bool = True,
    strict: bool = False,
) -> list[str]:
    """Tables (and runner-level resources) the user can't access among everything the given
    queries read. Each query is compiled (resolved, not executed) as the user, the same resolution
    the read path uses. Non-access compile errors don't gate. Set check_table_access=False
    to check runner access without compiling tables when table ACLs are unavailable.

    With strict=True, a query the check cannot evaluate raises UnverifiableQueryError instead of
    passing, for callers that gate a read about to run rather than a save."""
    if not queries:
        return []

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
                if strict:
                    raise UnverifiableQueryError(f"{query.get('kind')} queries can't be checked.")
                continue
            # Resource-level check first for product runners (logs, metrics, customer analytics, ...)
            runner.validate_query_runner_access(user)
            if not check_table_access:
                continue
            if strict and _reads_outside_the_project_schema(runner.query, user, team, denied_resources):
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
        except (DatabaseError, UnverifiableQueryError):
            raise
        except Exception as e:
            # Only access denials gate publishing; anything else is the query's own problem.
            if strict:
                reason = str(e) if isinstance(e, ExposedHogQLError) else "The query could not be compiled."
                raise UnverifiableQueryError(reason) from e
            continue
    return sorted(denied_resources)


def _reads_outside_the_project_schema(query: Any, user: User, team: Team, denied_resources: set[str]) -> bool:
    """True when the query runs on an external connection, so compiling it against the project schema proves
    nothing. The connection itself is the access boundary, so a user who can't use it is added as denied."""
    if getattr(query, "executionTarget", None) == "managed_trino":
        raise UnverifiableQueryError("Hosted Trino queries can't be checked.")
    connection_id = getattr(query, "connectionId", None)
    if not connection_id:
        return False
    source = get_direct_connection_source(team, connection_id, user=user)
    if source is not None and source.has_managed_warehouse_prefix:
        raise UnverifiableQueryError("Managed warehouse connection queries can't be checked.")
    if source is None:
        denied_resources.add(f"connection {connection_id}")
    return True


def viewable_insight_query(user: User, team: Team, short_id: str) -> dict[str, Any] | None:
    """The stored query of insight `short_id` in `team`, or None when it does not exist, has no query,
    or `user` cannot view it. Pass the query to `denied_query_resources` to check the tables it reads."""
    queries = viewable_saved_queries(team=team, user=user, short_ids=[short_id])
    return queries[0].query if queries else None
