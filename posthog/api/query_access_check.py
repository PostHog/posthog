"""Which tables a user cannot read among a set of saved queries.

The compile core behind every save-time access gate: publishing a public link, editing an exposed
artifact, and saving a subscription all ask this one question about the acting person.
"""

from typing import Any, Optional

from django.db import DatabaseError

import structlog
import posthoganalytics

from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_user
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.api.services.query import query_runner_for_dict
from posthog.hogql_queries.query_runner import QueryRunner, get_query_runner_or_none
from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControlError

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
    for query in queries:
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
