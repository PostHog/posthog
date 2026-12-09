import os
import math
import uuid
import socket
import threading
import contextlib
import dataclasses
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction

import psycopg
import structlog
from psycopg import sql

from posthog.hogql import ast
from posthog.hogql.direct_connection import get_direct_connection_source, get_direct_connection_source_none_or_raise
from posthog.hogql.direct_sql.compile import DirectCompilation, compile_for_connection
from posthog.hogql.direct_sql.pgwire import postgres_oid_to_clickhouse_type
from posthog.hogql.direct_sql.postgres_adapter import PostgresAdapter
from posthog.hogql.errors import ExposedHogQLError, ResolutionError
from posthog.hogql.parser import parse_select

from posthog.clickhouse.client.limit import RateLimit
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.psycopg_helpers import UserServerClientCursor

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Subject
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.resources import resource_for_object
from products.data_modeling.backend.facade.contracts import (
    CONNECTION_BUILD_SCOPE,
    CONNECTION_MODELS_SCHEMA,
    IncrementalConfig,
    MaterializationForbiddenError,
    MaterializationRefusedError,
    WritePlan,
)
from products.data_modeling.backend.facade.enums import DataModelingJobRunMode
from products.data_modeling.backend.logic.incremental import (
    clear_incremental_state,
    record_incremental_history,
    set_incremental_state,
)
from products.data_modeling.backend.logic.incremental_filter import apply_incremental_filter
from products.data_modeling.backend.logic.incremental_plan import write_plan_for_view
from products.data_modeling.backend.logic.saved_query_dag_sync import link_table_if_materializing, unlink_table
from products.data_modeling.backend.logic.saved_query_reads import downstream_saved_query_ids
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.tasks import refresh_downstream_view_columns
from products.data_warehouse.backend.facade.api import DIRECT_POSTGRES_URL_PATTERN, upsert_direct_postgres_table
from products.data_warehouse.backend.facade.sources import DIRECT_POSTGRES_SCHEMA_OPTION, DIRECT_POSTGRES_TABLE_OPTION
from products.warehouse_sources.backend.facade.api import discard_backing_table
from products.warehouse_sources.backend.facade.hogql import hogql_type_name_for_clickhouse_type
from products.warehouse_sources.backend.facade.models import postgres_columns_to_dwh_columns
from products.warehouse_sources.backend.facade.types import ExternalDataSourceAccessMethod

if TYPE_CHECKING:
    from uuid import UUID

    from posthog.hogql.database.database import Database

    from posthog.models.team import Team
    from posthog.models.user import User

    from products.data_modeling.backend.models.data_modeling_job import DataModelingJob
    from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

logger = structlog.get_logger(__name__)

MODELS_SCHEMA = CONNECTION_MODELS_SCHEMA
INCREMENT_STAGE_TABLE = "posthog_increment"
POSTGRES_IDENTIFIER_MAX_BYTES = 63
BUILD_STATEMENT_TIMEOUT_MS = 15 * 60 * 1000
DROP_STATEMENT_TIMEOUT_MS = 30 * 1000
CANCEL_REQUEST_TIMEOUT_SECONDS = 10
COLUMN_PROBE_STATEMENT_TIMEOUT_MS = 30 * 1000
COLUMN_PROBE_DEADLINE_SECONDS = 60
COLUMN_PROBES_PER_TEAM = 2
SWAP_LOCK_TIMEOUT = "5s"
SWAP_ATTEMPTS = 3
MAX_WATERMARK_INTEGER_DIGITS = 38
TABLE_MISSING_REASON = "table missing"
SCHEMA_CHANGED_REASON = "schema changed"
ONLY_POSTGRES_ERROR = "Views can only be saved on a direct Postgres connection for now."
NOT_BUILDABLE_ERROR = "This view cannot be built on its connection."
DUPLICATE_UNIQUE_KEY_ERROR = "The new rows hold more than one row per unique key ({keys})."
NULL_UNIQUE_KEY_ERROR = "The new rows hold a null value in the unique key ({keys})."
UNTRACKABLE_WATERMARK_ERROR = (
    "The latest value of the incremental key ({key}) is not a number PostHog can track. "
    f"Use a key whose values are finite and have at most {MAX_WATERMARK_INTEGER_DIGITS} digits before the decimal point."
)
BUILD_CANCELLED_ERROR = "The build was cancelled."
NOT_MATERIALIZED_ERROR = "Materialize this view before you run it on its connection."
SOURCE_EDIT_ACCESS_REFUSAL = "You need edit access to the source this view runs on to materialize it."
JOIN_SOURCE_EDIT_ACCESS_REFUSAL = (
    "You need edit access to the source to change a join that PostHog uses to build views in it."
)
EXPRESSION_SOURCE_EDIT_ACCESS_REFUSAL = (
    "You need edit access to this source to change its expressions, because PostHog builds views in it."
)
BUILD_SCOPE_REFUSAL = (
    f"Your API key needs the {CONNECTION_BUILD_SCOPE} scope to change what PostHog builds in this source."
)
DENIED_COLUMNS_REFUSAL = (
    "This view would build columns you don't have access to. Select the columns you need by name instead of using *."
)
VIEW_MATERIALIZATION_DISABLED_ERROR = (
    "This connection does not let PostHog materialize views. "
    'Turn on "Let PostHog materialize views in this database" in the source\'s configuration.'
)
WRITE_GRANT_ERROR = (
    f"PostHog could not create tables in the {MODELS_SCHEMA} schema of this connection. "
    f"Grant CREATE and USAGE on schema {MODELS_SCHEMA} to the connection's user. "
    f"If the schema does not exist yet, grant CREATE on the database instead."
)


COLUMN_PROBE_LIMIT = RateLimit(
    max_concurrency=COLUMN_PROBES_PER_TEAM,
    limit_name="connection_view_column_probes_per_team",
    get_task_name=lambda *_, team_id, **__: f"data_modeling:connection_view_column_probe:{team_id}",
    get_task_id=lambda *_, **__: uuid.uuid4().hex,
    ttl=2 * COLUMN_PROBE_DEADLINE_SECONDS,
    apply_clickhouse_kill_switch=False,
    allow_team_bypass=False,
)


class ConnectionModelError(Exception):
    pass


class ConnectionBuildCancelledError(Exception):
    pass


@frozen
class ConnectionMaterialization:
    row_count: int
    table_name: str
    incremental: bool


class ConnectionBuildControl:
    """Lets the activity stop a build that runs in a worker thread."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.connection: psycopg.Connection | None = None

    def attach(self, connection: psycopg.Connection) -> None:
        self.connection = connection
        self.checkpoint()

    def checkpoint(self) -> None:
        if self.cancelled.is_set():
            raise ConnectionBuildCancelledError(BUILD_CANCELLED_ERROR)

    def cancel(self) -> None:
        self.cancelled.set()
        if self.connection is not None:
            with contextlib.suppress(psycopg.Error):
                self.connection.cancel_safe(timeout=CANCEL_REQUEST_TIMEOUT_SECONDS)

    def stop(self) -> None:
        self.cancelled.set()
        self.shut_down()

    def shut_down(self) -> None:
        if self.connection is None:
            return
        with (
            contextlib.suppress(OSError, psycopg.Error),
            socket.socket(fileno=os.dup(self.connection.fileno())) as duplicate,
        ):
            duplicate.shutdown(socket.SHUT_RDWR)


def compile_connection_view(
    team: "Team", hogql: str, connection_id: str, *, user: "User | None" = None, database: "Database | None" = None
) -> DirectCompilation:
    source = _postgres_connection(team, connection_id, user=user)
    return compile_for_connection(
        team, hogql, connection_id, user=user, connection_metadata=source.connection_metadata, database=database
    )


def connection_view_columns(
    saved_query: DataWarehouseSavedQuery, connection_id: str, *, user: "User | None", database: "Database"
) -> dict[str, dict[str, Any]]:
    """The stored columns of a view on a connection, read from the connection without reading any row."""
    team = saved_query.team
    source = _postgres_connection(team, connection_id, user=user)
    compiled = compile_for_connection(
        team,
        saved_query.sql,
        connection_id,
        user=user,
        connection_metadata=source.connection_metadata,
        database=database,
    )
    with (
        COLUMN_PROBE_LIMIT.run(team_id=team.pk),
        _stopped_at_deadline(COLUMN_PROBE_DEADLINE_SECONDS) as control,
        PostgresAdapter().open_connection(
            source,
            team,
            read_only=True,
            statement_timeout_ms=COLUMN_PROBE_STATEMENT_TIMEOUT_MS,
            on_connected=control.attach,
        ) as connection,
    ):
        query_columns = _query_columns(connection, compiled)
    return {column.name: _stored_column(postgres_oid_to_clickhouse_type(column.type_code)) for column in query_columns}


@contextlib.contextmanager
def _stopped_at_deadline(seconds: float) -> Iterator[ConnectionBuildControl]:
    control = ConnectionBuildControl()
    deadline = threading.Timer(seconds, control.stop)
    deadline.daemon = True
    deadline.start()
    try:
        yield control
    finally:
        deadline.cancel()


def _stored_column(clickhouse_type: str) -> dict[str, Any]:
    return {"hogql": hogql_type_name_for_clickhouse_type(clickhouse_type), "clickhouse": clickhouse_type, "valid": True}


def assert_user_can_build_on_connection(
    saved_query: DataWarehouseSavedQuery, user: "User", *, missing_scopes: frozenset[str] = frozenset()
) -> None:
    source = _connection_source_the_user_can_edit(saved_query, user, missing_scopes)
    if source is not None and not source.view_materialization_enabled:
        raise MaterializationRefusedError(VIEW_MATERIALIZATION_DISABLED_ERROR)


def assert_user_can_read_connection_build(
    team: "Team", hogql: str, connection_id: str, user: "User", *, database: "Database | None" = None
) -> None:
    readable = compile_connection_view(team, hogql, connection_id, user=user, database=database)
    if compile_connection_view(team, hogql, connection_id) != readable:
        raise MaterializationForbiddenError(DENIED_COLUMNS_REFUSAL)


def assert_user_can_change_connection_build(
    team_id: int,
    saved_query_id: "UUID",
    user: "User",
    *,
    hogql: str | None = None,
    connection_id: str | None = None,
    missing_scopes: frozenset[str] = frozenset(),
) -> None:
    saved_query = DataWarehouseSavedQuery.objects.select_related("team").get(team_id=team_id, id=saved_query_id)
    if not _feeds_a_connection_build(saved_query):
        return
    _connection_source_the_user_can_edit(saved_query, user, missing_scopes)
    if hogql is not None and connection_id is not None:
        assert_user_can_read_connection_build(saved_query.team, hogql, connection_id, user)


def run_checked_against_connection_builds(
    team: "Team", user: "User", change: Callable[[], None], *, missing_scopes: frozenset[str] = frozenset()
) -> None:
    with transaction.atomic():
        built_views = _built_connection_views(team)
        compiled_before = {view.pk: _compiled_build(team, view) for view in built_views}
        change()
        for view in built_views:
            compiled_after = _compiled_build(team, view)
            if compiled_after != compiled_before[view.pk]:
                _assert_user_can_change_build(team, view, user, missing_scopes, compiles=compiled_after is not None)


def _built_connection_views(team: "Team") -> list[DataWarehouseSavedQuery]:
    views = (
        DataWarehouseSavedQuery.objects.filter(team_id=team.pk, is_materialized=True, query__has_key="connectionId")
        .exclude(deleted=True)
        .select_related("team")
    )
    return [view for view in views if view.engine.is_connection_model and view.engine.connection_id is not None]


def _compiled_build(team: "Team", view: DataWarehouseSavedQuery) -> DirectCompilation | None:
    try:
        return compile_connection_view(team, view.sql, str(view.engine.connection_id))
    except (ExposedHogQLError, ResolutionError):
        return None


def _assert_user_can_change_build(
    team: "Team", view: DataWarehouseSavedQuery, user: "User", missing_scopes: frozenset[str], *, compiles: bool
) -> None:
    connection_id = str(view.engine.connection_id)
    source = _postgres_connection(team, connection_id)
    if not source.view_materialization_enabled:
        return
    _assert_user_can_edit_source(source, user, missing_scopes, JOIN_SOURCE_EDIT_ACCESS_REFUSAL)
    if compiles:
        assert_user_can_read_connection_build(team, view.sql, connection_id, user)


def _feeds_a_connection_build(saved_query: DataWarehouseSavedQuery) -> bool:
    if not saved_query.engine.is_connection_model:
        return False
    if saved_query.is_materialized:
        return True
    downstream_ids = downstream_saved_query_ids(saved_query.team_id, saved_query.id)
    return (
        DataWarehouseSavedQuery.objects.filter(team_id=saved_query.team_id, id__in=downstream_ids, is_materialized=True)
        .exclude(deleted=True)
        .exists()
    )


def assert_user_can_change_connection_expressions(
    team: "Team", connection_id: "UUID", user: "User", *, missing_scopes: frozenset[str] = frozenset()
) -> None:
    source = get_direct_connection_source(team, str(connection_id))
    if source is not None and source.view_materialization_enabled:
        _assert_user_can_edit_source(source, user, missing_scopes, EXPRESSION_SOURCE_EDIT_ACCESS_REFUSAL)


def _connection_source_the_user_can_edit(
    saved_query: DataWarehouseSavedQuery, user: "User", missing_scopes: frozenset[str]
) -> "ExternalDataSource | None":
    engine = saved_query.engine
    if not engine.is_connection_model or engine.connection_id is None:
        return None
    source = _postgres_connection(saved_query.team, engine.connection_id)
    _assert_user_can_edit_source(source, user, missing_scopes, SOURCE_EDIT_ACCESS_REFUSAL)
    return source


def _assert_user_can_edit_source(
    source: "ExternalDataSource", user: "User", missing_scopes: frozenset[str], refusal: str
) -> None:
    if CONNECTION_BUILD_SCOPE in missing_scopes:
        raise MaterializationForbiddenError(BUILD_SCOPE_REFUSAL)
    if not authorization.check(
        resource=resource_for_object(source), action=Action.EDIT, subject=Subject(user_id=user.pk)
    ):
        raise MaterializationForbiddenError(refusal)


def materialize_on_connection(
    saved_query: DataWarehouseSavedQuery, job: "DataModelingJob", control: ConnectionBuildControl | None = None
) -> ConnectionMaterialization:
    control = control or ConnectionBuildControl()
    engine = saved_query.engine
    if not engine.is_connection_model or engine.connection_id is None:
        raise ConnectionModelError(engine.can_materialize.reason or NOT_BUILDABLE_ERROR)
    if not saved_query.is_materialized:
        raise ConnectionModelError(NOT_MATERIALIZED_ERROR)
    team = saved_query.team
    table_name = _physical_table_name(saved_query)
    plan = write_plan_for_view(saved_query)
    if plan.config is not None:
        record_incremental_history(saved_query)

    try:
        source = _postgres_connection(team, engine.connection_id)
        if not source.view_materialization_enabled:
            raise ExposedHogQLError(VIEW_MATERIALIZATION_DISABLED_ERROR)
        with PostgresAdapter().open_connection(
            source, team, read_only=False, statement_timeout_ms=BUILD_STATEMENT_TIMEOUT_MS, on_connected=control.attach
        ) as connection:
            connection.commit()
            connection.autocommit = True
            plan, compiled = _plan_and_compile(connection, saved_query, source, table_name, plan)
            _record_run_mode(job, plan)
            written, watermark = _write(connection, control, compiled, table_name, saved_query.id, plan)
            columns = _table_columns(connection, table_name)
    except (ExposedHogQLError, ResolutionError) as error:
        raise ConnectionModelError(str(error)) from error
    except psycopg.errors.InsufficientPrivilege as error:
        raise ConnectionModelError(WRITE_GRANT_ERROR) from error

    hogql_name = f"{MODELS_SCHEMA}.{table_name}"
    if _publish_table(saved_query, source, hogql_name, table_name, columns) and plan.config is not None:
        if not plan.incremental:
            clear_incremental_state(saved_query)
        set_incremental_state(saved_query, watermark=watermark, fingerprint=plan.fingerprint, mode=_run_mode(plan))
    return ConnectionMaterialization(row_count=written, table_name=hogql_name, incremental=plan.incremental)


def drop_connection_model_table(table: "DataWarehouseTable") -> None:
    built_table_name = _built_table_name(table)
    if built_table_name is None or table.external_data_source_id is None:
        return
    try:
        source = _postgres_connection(table.team, str(table.external_data_source_id))
        with (
            PostgresAdapter().open_connection(
                source, table.team, read_only=False, statement_timeout_ms=DROP_STATEMENT_TIMEOUT_MS
            ) as connection,
            connection.transaction(),
        ):
            connection.execute(
                sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(MODELS_SCHEMA, built_table_name))
            )
    except Exception as error:
        capture_exception(error, {"table_id": str(table.id), "team_id": table.team_id})
        logger.exception("failed_to_drop_connection_model_table", table_id=str(table.id), team_id=table.team_id)


def _built_table_name(table: "DataWarehouseTable") -> str | None:
    options = table.options if isinstance(table.options, dict) else {}
    if table.url_pattern != DIRECT_POSTGRES_URL_PATTERN or options.get(DIRECT_POSTGRES_SCHEMA_OPTION) != MODELS_SCHEMA:
        return None
    return options.get(DIRECT_POSTGRES_TABLE_OPTION)


def _physical_table_name(saved_query: DataWarehouseSavedQuery) -> str:
    suffix = f"_{saved_query.id.hex}"
    stored = _built_table_name(saved_query.table) if saved_query.table is not None else None
    if stored is not None and stored.endswith(suffix):
        return stored
    name_bytes = POSTGRES_IDENTIFIER_MAX_BYTES - len(suffix)
    return saved_query.normalized_name.encode()[:name_bytes].decode(errors="ignore") + suffix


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


def _plan_and_compile(
    connection: psycopg.Connection,
    saved_query: DataWarehouseSavedQuery,
    source: "ExternalDataSource",
    table_name: str,
    plan: WritePlan,
) -> tuple[WritePlan, DirectCompilation]:
    if plan.incremental and not _table_exists(connection, table_name):
        plan = dataclasses.replace(plan, incremental=False, reason=TABLE_MISSING_REASON)
    compiled = _compile(saved_query, source, plan)
    if plan.incremental and _shape(_query_columns(connection, compiled)) != _shape(
        _table_description(connection, table_name)
    ):
        plan = dataclasses.replace(plan, incremental=False, reason=SCHEMA_CHANGED_REASON)
        compiled = _compile(saved_query, source, plan)
    return plan, compiled


def _compile(saved_query: DataWarehouseSavedQuery, source: "ExternalDataSource", plan: WritePlan) -> DirectCompilation:
    return compile_for_connection(
        saved_query.team,
        _model_query(saved_query, plan),
        str(source.pk),
        user=None,
        connection_metadata=source.connection_metadata,
    )


def _run_mode(plan: WritePlan) -> DataModelingJobRunMode:
    return DataModelingJobRunMode.INCREMENTAL if plan.incremental else DataModelingJobRunMode.FULL_REFRESH


def _record_run_mode(job: "DataModelingJob", plan: WritePlan) -> None:
    job.run_mode = _run_mode(plan)
    job.full_refresh_reason = None if plan.incremental else plan.reason
    job.save(update_fields=["run_mode", "full_refresh_reason"])


def _model_query(saved_query: DataWarehouseSavedQuery, plan: WritePlan) -> str | ast.SelectQuery | ast.SelectSetQuery:
    if not plan.incremental or plan.config is None:
        return saved_query.sql
    return apply_incremental_filter(
        parse_select(saved_query.sql), incremental_key=plan.config.incremental_key, since=plan.since
    )


def _write(
    connection: psycopg.Connection,
    control: ConnectionBuildControl,
    compiled: DirectCompilation,
    table_name: str,
    view_id: "UUID",
    plan: WritePlan,
) -> tuple[int, Any]:
    control.checkpoint()
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", [view_id.int >> 65])
        if plan.incremental and plan.config is not None:
            return _merge_into_table(connection, compiled, table_name, plan.config)
        build_table_name = f"posthog_build_{view_id.hex}"
        written, watermark = _build_table(connection, compiled, build_table_name, plan.config)
        control.checkpoint()
        _swap_table(connection, build_table_name, table_name)
    return written, watermark


def _build_table(
    connection: psycopg.Connection, compiled: DirectCompilation, build_table_name: str, config: IncrementalConfig | None
) -> tuple[int, Any]:
    build_table = sql.Identifier(MODELS_SCHEMA, build_table_name)
    with UserServerClientCursor(connection) as cursor:
        cursor.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", [MODELS_SCHEMA])
        if cursor.fetchone() is None:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(MODELS_SCHEMA)))
        cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(build_table))
        cursor.execute(
            sql.SQL("CREATE TABLE {} AS ").format(build_table) + sql.SQL(compiled.sql), compiled.values or None
        )
        written = cursor.rowcount
        if config is None:
            return written, None
        _check_unique_keys(cursor, build_table, config)
        cursor.execute(sql.SQL("CREATE INDEX ON {} ({})").format(build_table, _key_list(config)))
        return written, _max_key(connection, build_table, config.incremental_key)


def _swap_table(connection: psycopg.Connection, build_table_name: str, table_name: str) -> None:
    for attempt in range(1, SWAP_ATTEMPTS + 1):
        try:
            with connection.transaction():
                connection.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(SWAP_LOCK_TIMEOUT)))
                connection.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(MODELS_SCHEMA, table_name)))
                connection.execute(
                    sql.SQL("ALTER TABLE {} RENAME TO {}").format(
                        sql.Identifier(MODELS_SCHEMA, build_table_name), sql.Identifier(table_name)
                    )
                )
            return
        except psycopg.errors.LockNotAvailable:
            if attempt == SWAP_ATTEMPTS:
                raise


def _merge_into_table(
    connection: psycopg.Connection, compiled: DirectCompilation, table_name: str, config: IncrementalConfig
) -> tuple[int, Any]:
    target = sql.Identifier(MODELS_SCHEMA, table_name)
    stage = sql.Identifier(INCREMENT_STAGE_TABLE)
    with UserServerClientCursor(connection) as cursor:
        cursor.execute(
            sql.SQL("CREATE TEMP TABLE {} ON COMMIT DROP AS ").format(stage) + sql.SQL(compiled.sql),
            compiled.values or None,
        )
        written = cursor.rowcount
        if written == 0:
            return 0, None
        _check_unique_keys(cursor, stage, config)
        cursor.execute(sql.SQL("ANALYZE {}").format(stage))
        matches = sql.SQL(" AND ").join(
            sql.SQL("t.{key} = s.{key}").format(key=sql.Identifier(key)) for key in config.unique_key
        )
        cursor.execute(sql.SQL("DELETE FROM {} t USING {} s WHERE {}").format(target, stage, matches))
        cursor.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(stage))
        columns = sql.SQL(", ").join(sql.Identifier(column.name) for column in cursor.description or [])
        cursor.execute(
            sql.SQL("INSERT INTO {target} ({columns}) SELECT {columns} FROM {stage}").format(
                target=target, columns=columns, stage=stage
            )
        )
        watermark = _max_key(connection, stage, config.incremental_key)
    return written, watermark


def _check_unique_keys(cursor: UserServerClientCursor, relation: sql.Identifier, config: IncrementalConfig) -> None:
    keys = ", ".join(config.unique_key)
    any_null = sql.SQL(" OR ").join(sql.SQL("{} IS NULL").format(sql.Identifier(key)) for key in config.unique_key)
    cursor.execute(sql.SQL("SELECT 1 FROM {} WHERE {} LIMIT 1").format(relation, any_null))
    if cursor.fetchone() is not None:
        raise ConnectionModelError(NULL_UNIQUE_KEY_ERROR.format(keys=keys))
    cursor.execute(
        sql.SQL("SELECT 1 FROM {} GROUP BY {} HAVING count(*) > 1 LIMIT 1").format(relation, _key_list(config))
    )
    if cursor.fetchone() is not None:
        raise ConnectionModelError(DUPLICATE_UNIQUE_KEY_ERROR.format(keys=keys))


def _key_list(config: IncrementalConfig) -> sql.Composed:
    return sql.SQL(", ").join(sql.Identifier(key) for key in config.unique_key)


def _max_key(connection: psycopg.Connection, relation: sql.Identifier, key: str) -> Any:
    row = connection.execute(sql.SQL("SELECT max({}) FROM {}").format(sql.Identifier(key), relation)).fetchone()
    latest = row[0] if row else None
    if not _trackable_watermark(latest):
        raise ConnectionModelError(UNTRACKABLE_WATERMARK_ERROR.format(key=key))
    return _storable_watermark(latest)


def _trackable_watermark(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Decimal):
        return value.is_finite() and value.adjusted() < MAX_WATERMARK_INTEGER_DIGITS
    return True


def _storable_watermark(value: Any) -> Any:
    if not isinstance(value, Decimal):
        return value
    if value == value.to_integral_value():
        return int(value)
    lower_bound = float(value)
    while Decimal(repr(lower_bound)) > value:
        lower_bound = math.nextafter(lower_bound, -math.inf)
    return lower_bound


def _query_columns(connection: psycopg.Connection, compiled: DirectCompilation) -> list[psycopg.Column]:
    with UserServerClientCursor(connection) as cursor:
        cursor.execute(
            sql.SQL("SELECT * FROM ({}) AS query LIMIT 0").format(sql.SQL(compiled.sql)), compiled.values or None
        )
        return list(cursor.description or [])


def _table_description(connection: psycopg.Connection, table_name: str) -> list[psycopg.Column]:
    cursor = connection.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(sql.Identifier(MODELS_SCHEMA, table_name)))
    return list(cursor.description or [])


@frozen
class _ColumnShape:
    name: str
    type_code: int
    type_display: str


def _shape(columns: list[psycopg.Column]) -> list[_ColumnShape]:
    return [
        _ColumnShape(name=column.name, type_code=column.type_code, type_display=column.type_display)
        for column in columns
    ]


def _table_exists(connection: psycopg.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s", [MODELS_SCHEMA, table_name]
    ).fetchone()
    return row is not None


def _table_columns(connection: psycopg.Connection, table_name: str) -> dict[str, dict[str, Any]]:
    rows = connection.execute(
        "SELECT column_name, data_type, is_nullable = 'YES' FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        [MODELS_SCHEMA, table_name],
    ).fetchall()
    return postgres_columns_to_dwh_columns(
        [(str(name), str(data_type), bool(nullable)) for name, data_type, nullable in rows]
    )


def _publish_table(
    saved_query: DataWarehouseSavedQuery,
    source: "ExternalDataSource",
    hogql_name: str,
    table_name: str,
    columns: dict[str, dict[str, Any]],
) -> bool:
    previous_columns = saved_query.table.columns if saved_query.table is not None else None
    table = upsert_direct_postgres_table(
        saved_query.table,
        schema_name=hogql_name,
        source=source,
        columns=columns,
        source_schema=MODELS_SCHEMA,
        source_table_name=table_name,
    )
    with transaction.atomic():
        if link_table_if_materializing(saved_query.team_id, saved_query.id, table.id):
            if previous_columns != columns:
                refresh_downstream_view_columns.schedule_downstream_view_column_refresh(
                    saved_query.team_id, saved_query.id, None
                )
            return True
        unlink_table(saved_query.team_id, saved_query.id, table.id)
        discard_backing_table(saved_query.team_id, table.id)
    drop_connection_model_table(table)
    return False
