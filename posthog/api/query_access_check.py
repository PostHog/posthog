"""Which tables a user cannot read among a set of saved queries.

The compile core behind every save-time access gate: publishing a public link, editing an exposed
artifact, and saving a subscription all ask this one question about the acting person.
"""

from typing import Any

from django.db import DatabaseError

from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_user
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.hogql_queries.query_runner import get_query_runner_or_none
from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControlError


def denied_query_resources(
    user: User, team: Team, queries: list[dict[str, Any]], *, check_table_access: bool = True
) -> list[str]:
    """Tables (and runner-level resources) the user can't access among everything the given
    queries read. Each query is compiled (resolved, not executed) as the user, the same resolution
    the read path uses. Non-access compile errors don't gate. Set check_table_access=False
    to check runner access without compiling tables when table ACLs are unavailable."""
    return sorted(
        {
            resource
            for resource in denied_resource_per_query(user, team, queries, check_table_access=check_table_access)
            if resource
        }
    )


def denied_resource_per_query(
    user: User, team: Team, queries: list[dict[str, Any]], *, check_table_access: bool = True
) -> list[str | None]:
    """For each query, in order, the first resource the user is denied when the query compiles, or
    None. The compile is the one `denied_query_resources` describes."""
    # One context per distinct modifier set: the schema is built on first prepare and reused. The
    # query's own modifiers must shape it, because a warehouse events mapping can put an expression
    # into the schema, and the run would compile that expression against the same modifiers.
    contexts: dict[str, HogQLContext] = {}
    denied_resources: list[str | None] = []
    for query in queries:
        denied_resources.append(None)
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
            denied_resources[-1] = e.resource
        except TableAccessDeniedError as e:
            denied_resources[-1] = e.table_name
        except DatabaseError:
            raise
        except Exception:
            # Only access denials gate publishing; anything else is the query's own problem.
            continue
    return denied_resources
