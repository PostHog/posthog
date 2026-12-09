"""The read-access check a run or a cadence change makes on a saved query's sources."""

from rest_framework import exceptions

from posthog.hogql.database.database import Database
from posthog.hogql.errors import ExposedHogQLError, ResolutionError, TableAccessDeniedError

from posthog.models import User
from posthog.rbac.query_access import assert_user_can_read_sql

from ..facade.contracts import MaterializationForbiddenError, MaterializationRefusedError
from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery
from .connection_models import assert_user_can_build_on_connection, assert_user_can_read_connection_build


def assert_user_can_read_saved_query(
    saved_query: DataWarehouseSavedQuery,
    user: User,
    *,
    database: Database | None = None,
    missing_scopes: frozenset[str] = frozenset(),
) -> None:
    """Raise PermissionDenied unless `user` can read everything the saved query selects from.

    The check reads `saved_query.sql`, which binds the incremental window start to NULL. The stored
    text leaves it unbound, and an unbound placeholder fails resolution as an unknown column.
    """
    query = saved_query.query
    if not isinstance(query, dict) or not isinstance(query.get("query"), str):
        raise exceptions.ValidationError("Query is missing.")
    engine = saved_query.engine
    if engine.is_connection_model and engine.connection_id is not None:
        _assert_user_can_read_on_connection(saved_query, engine.connection_id, user, database)
        _assert_user_can_build_on_connection(saved_query, user, missing_scopes)
        return
    assert_user_can_read_sql(saved_query.sql, saved_query.team_id, user, database=database)


def _assert_user_can_read_on_connection(
    saved_query: DataWarehouseSavedQuery, connection_id: str, user: User, database: Database | None
) -> None:
    try:
        assert_user_can_read_connection_build(saved_query.team, saved_query.sql, connection_id, user, database=database)
    except (TableAccessDeniedError, MaterializationForbiddenError) as err:
        raise exceptions.PermissionDenied(str(err))
    except (ExposedHogQLError, ResolutionError) as err:
        raise exceptions.ValidationError(str(err))


def _assert_user_can_build_on_connection(
    saved_query: DataWarehouseSavedQuery, user: User, missing_scopes: frozenset[str]
) -> None:
    try:
        assert_user_can_build_on_connection(saved_query, user, missing_scopes=missing_scopes)
    except MaterializationForbiddenError as err:
        raise exceptions.PermissionDenied(str(err))
    except MaterializationRefusedError as err:
        raise exceptions.ValidationError(str(err))
