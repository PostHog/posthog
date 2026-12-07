from typing import TYPE_CHECKING, Any

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.query import HogQLQueryExecutor

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from posthog.models.team import Team
    from posthog.models.user import User

NOT_ON_CONNECTION_ERROR = "This query does not run on its connection."
INTROSPECTED_FUNCTION_KEYS = frozenset({"available_functions", "available_table_functions"})


@frozen
class DirectCompilation:
    sql: str
    values: dict[str, Any]


def compile_for_connection(
    team: "Team",
    hogql: str | ast.SelectQuery | ast.SelectSetQuery,
    connection_id: str,
    *,
    user: "User | None",
    connection_metadata: dict[str, Any] | None,
) -> DirectCompilation:
    context = HogQLContext(
        team_id=team.pk,
        user=user,
        bypass_warehouse_access_control=user is None,
        direct_postgres_connection_metadata=_without_introspected_functions(connection_metadata),
    )
    executor = HogQLQueryExecutor(
        query=hogql,
        team=team,
        connection_id=connection_id,
        user=user,
        context=context,
        limit_context=LimitContext.SAVED_QUERY,
        pretty=False,
    )
    executor.generate_clickhouse_sql()
    if executor.direct_sql is None:
        raise ExposedHogQLError(NOT_ON_CONNECTION_ERROR)
    return DirectCompilation(sql=executor.direct_sql, values=dict(executor.direct_values or {}))


def _without_introspected_functions(connection_metadata: dict[str, Any] | None) -> dict[str, Any]:
    return {key: value for key, value in (connection_metadata or {}).items() if key not in INTROSPECTED_FUNCTION_KEYS}
