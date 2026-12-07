from typing import TYPE_CHECKING

from posthog.hogql.direct_connection import get_direct_connection_source_none_or_raise
from posthog.hogql.direct_sql.compile import DirectCompilation, compile_for_connection
from posthog.hogql.direct_sql.postgres_adapter import PostgresAdapter
from posthog.hogql.errors import ExposedHogQLError

from products.warehouse_sources.backend.facade.types import ExternalDataSourceAccessMethod

if TYPE_CHECKING:
    from posthog.models.team import Team
    from posthog.models.user import User

    from products.warehouse_sources.backend.facade.models import ExternalDataSource

ONLY_POSTGRES_ERROR = "Views can only be saved on a direct Postgres connection for now."


def compile_connection_view(
    team: "Team", hogql: str, connection_id: str, *, user: "User | None" = None
) -> DirectCompilation:
    source = _postgres_connection(team, connection_id, user=user)
    return compile_for_connection(team, hogql, connection_id, user=user, connection_metadata=source.connection_metadata)


def _postgres_connection(team: "Team", connection_id: str, *, user: "User | None" = None) -> "ExternalDataSource":
    source = get_direct_connection_source_none_or_raise(team, connection_id, user=user, error_factory=ExposedHogQLError)
    if (
        source is None
        or source.is_managed_warehouse
        or source.access_method != ExternalDataSourceAccessMethod.DIRECT
        or source.direct_engine != PostgresAdapter.engine
    ):
        raise ExposedHogQLError(ONLY_POSTGRES_ERROR)
    return source
