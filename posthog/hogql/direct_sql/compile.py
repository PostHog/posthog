from typing import TYPE_CHECKING, Any

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.query import HogQLQueryExecutor

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from posthog.models.team import Team
    from posthog.models.user import User

NOT_ON_CONNECTION_ERROR = "This query does not run on its connection."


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
) -> DirectCompilation:
    executor = HogQLQueryExecutor(
        query=hogql,
        team=team,
        connection_id=connection_id,
        user=user,
        bypass_warehouse_access_control=user is None,
        limit_context=LimitContext.SAVED_QUERY,
        pretty=False,
    )
    executor.generate_clickhouse_sql()
    if executor.direct_sql is None:
        raise ExposedHogQLError(NOT_ON_CONNECTION_ERROR)
    return DirectCompilation(sql=executor.direct_sql, values=dict(executor.direct_values or {}))
