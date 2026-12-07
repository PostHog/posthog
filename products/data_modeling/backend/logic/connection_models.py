import dataclasses
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import psycopg
import structlog
from psycopg import sql

from posthog.hogql import ast
from posthog.hogql.direct_connection import get_direct_connection_source_none_or_raise
from posthog.hogql.direct_sql.compile import DirectCompilation, compile_for_connection
from posthog.hogql.direct_sql.postgres_adapter import PostgresAdapter
from posthog.hogql.errors import ExposedHogQLError, ResolutionError
from posthog.hogql.parser import parse_select

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

from products.data_modeling.backend.facade.contracts import IncrementalConfig, WritePlan
from products.data_modeling.backend.facade.enums import DataModelingJobRunMode
from products.data_modeling.backend.logic.incremental import record_incremental_history, set_incremental_state
from products.data_modeling.backend.logic.incremental_filter import apply_incremental_filter
from products.data_modeling.backend.logic.incremental_plan import resolve_write_plan
from products.data_modeling.backend.logic.saved_query_dag_sync import link_table_if_materializing
from products.data_warehouse.backend.facade.api import DIRECT_POSTGRES_URL_PATTERN, upsert_direct_postgres_table
from products.data_warehouse.backend.facade.sources import DIRECT_POSTGRES_SCHEMA_OPTION, DIRECT_POSTGRES_TABLE_OPTION
from products.warehouse_sources.backend.facade.models import postgres_columns_to_dwh_columns

from products.warehouse_sources.backend.facade.types import ExternalDataSourceAccessMethod

if TYPE_CHECKING:
    from posthog.models.team import Team
    from posthog.models.user import User

    from products.data_modeling.backend.models.data_modeling_job import DataModelingJob
    from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
    from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

logger = structlog.get_logger(__name__)

MODELS_SCHEMA = "posthog_models"
INCREMENT_STAGE_TABLE = "posthog_increment"
POSTGRES_IDENTIFIER_MAX_BYTES = 63
BUILD_STATEMENT_TIMEOUT_MS = 15 * 60 * 1000
DROP_STATEMENT_TIMEOUT_MS = 30 * 1000
TABLE_MISSING_REASON = "table missing"
ONLY_POSTGRES_ERROR = "Views can only be saved on a direct Postgres connection for now."
NOT_BUILDABLE_ERROR = "This view cannot be built on its connection."
DUPLICATE_UNIQUE_KEY_ERROR = "The new rows hold more than one row per unique key ({keys})."
WRITE_GRANT_ERROR = (
    f"PostHog could not create tables in the {MODELS_SCHEMA} schema of this connection. "
    f"Grant CREATE and USAGE on schema {MODELS_SCHEMA} to the connection's user. "
    f"If the schema does not exist yet, grant CREATE on the database instead."
)


class ConnectionModelError(Exception):
    pass


@frozen
class ConnectionMaterialization:
    row_count: int
    table_name: str
    incremental: bool


def compile_connection_view(
    team: "Team", hogql: str, connection_id: str, *, user: "User | None" = None
) -> DirectCompilation:
    source = _postgres_connection(team, connection_id, user=user)
    return compile_for_connection(team, hogql, connection_id, user=user, connection_metadata=source.connection_metadata)


def materialize_on_connection(
    saved_query: "DataWarehouseSavedQuery", job: "DataModelingJob"
) -> ConnectionMaterialization:
    engine = saved_query.engine
    if not engine.is_connection_model or engine.connection_id is None:
        raise ConnectionModelError(engine.can_materialize.reason or NOT_BUILDABLE_ERROR)
    team = saved_query.team
    table_name = saved_query.normalized_name
    if len(table_name.encode()) > POSTGRES_IDENTIFIER_MAX_BYTES:
        raise ConnectionModelError(f"View names longer than {POSTGRES_IDENTIFIER_MAX_BYTES} bytes cannot be built.")
    plan = resolve_write_plan(team.pk, saved_query.id)
    if plan.config is not None:
        record_incremental_history(saved_query)

    try:
        source = _postgres_connection(team, engine.connection_id)
        with PostgresAdapter().open_connection(
            source, team, read_only=False, statement_timeout_ms=BUILD_STATEMENT_TIMEOUT_MS
        ) as connection:
            plan = _plan_for_existing_table(connection, table_name, plan)
            _record_run_mode(job, plan)
            compiled = compile_for_connection(
                team,
                _model_query(saved_query, plan),
                engine.connection_id,
                user=None,
                connection_metadata=source.connection_metadata,
            )
            written, watermark = _write(connection, compiled, table_name, f"posthog_build_{saved_query.id.hex}", plan)
            columns = _table_columns(connection, table_name)
    except (ExposedHogQLError, ResolutionError) as error:
        raise ConnectionModelError(str(error)) from error
    except psycopg.errors.InsufficientPrivilege as error:
        raise ConnectionModelError(WRITE_GRANT_ERROR) from error

    hogql_name = _register_table(saved_query, source, table_name, columns)
    if plan.config is not None:
        set_incremental_state(
            saved_query, watermark=_storable_watermark(watermark), fingerprint=plan.fingerprint, mode=_run_mode(plan)
        )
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


def _plan_for_existing_table(connection: psycopg.Connection, table_name: str, plan: WritePlan) -> WritePlan:
    if not plan.incremental or _table_exists(connection, table_name):
        return plan
    return dataclasses.replace(plan, incremental=False, reason=TABLE_MISSING_REASON)


def _run_mode(plan: WritePlan) -> DataModelingJobRunMode:
    return DataModelingJobRunMode.INCREMENTAL if plan.incremental else DataModelingJobRunMode.FULL_REFRESH


def _record_run_mode(job: "DataModelingJob", plan: WritePlan) -> None:
    job.run_mode = _run_mode(plan)
    job.full_refresh_reason = None if plan.incremental else plan.reason
    job.save(update_fields=["run_mode", "full_refresh_reason"])


def _model_query(saved_query: "DataWarehouseSavedQuery", plan: WritePlan) -> str | ast.SelectQuery | ast.SelectSetQuery:
    if not plan.incremental or plan.config is None:
        return saved_query.sql
    return apply_incremental_filter(
        parse_select(saved_query.sql), incremental_key=plan.config.incremental_key, since=plan.since
    )


def _write(
    connection: psycopg.Connection,
    compiled: DirectCompilation,
    table_name: str,
    build_table_name: str,
    plan: WritePlan,
) -> tuple[int, Any]:
    if plan.incremental and plan.config is not None:
        return _merge_into_table(connection, compiled, table_name, plan.config)
    written = _replace_table(connection, compiled, table_name, build_table_name)
    if plan.config is None:
        return written, None
    return written, _max_key(connection, sql.Identifier(MODELS_SCHEMA, table_name), plan.config.incremental_key)


def _replace_table(
    connection: psycopg.Connection, compiled: DirectCompilation, table_name: str, build_table_name: str
) -> int:
    schema = sql.Identifier(MODELS_SCHEMA)
    build_table = sql.Identifier(MODELS_SCHEMA, build_table_name)
    with connection.transaction(), psycopg.ClientCursor(connection) as cursor:
        cursor.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", [MODELS_SCHEMA])
        if cursor.fetchone() is None:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(build_table))
        cursor.execute(
            sql.SQL("CREATE TABLE {} AS ").format(build_table) + sql.SQL(compiled.sql), compiled.values or None
        )
        row_count = cursor.rowcount
        cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(MODELS_SCHEMA, table_name)))
        cursor.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(build_table, sql.Identifier(table_name)))
    return row_count


def _merge_into_table(
    connection: psycopg.Connection, compiled: DirectCompilation, table_name: str, config: IncrementalConfig
) -> tuple[int, Any]:
    target = sql.Identifier(MODELS_SCHEMA, table_name)
    stage = sql.Identifier(INCREMENT_STAGE_TABLE)
    keys = [sql.Identifier(key) for key in config.unique_key]
    with connection.transaction(), psycopg.ClientCursor(connection) as cursor:
        cursor.execute(
            sql.SQL("CREATE TEMP TABLE {} ON COMMIT DROP AS ").format(stage) + sql.SQL(compiled.sql),
            compiled.values or None,
        )
        written = cursor.rowcount
        if written == 0:
            return 0, None
        cursor.execute(
            sql.SQL("SELECT 1 FROM {} GROUP BY {} HAVING count(*) > 1 LIMIT 1").format(stage, sql.SQL(", ").join(keys))
        )
        if cursor.fetchone() is not None:
            raise ConnectionModelError(DUPLICATE_UNIQUE_KEY_ERROR.format(keys=", ".join(config.unique_key)))
        matches = sql.SQL(" AND ").join(sql.SQL("t.{key} = s.{key}").format(key=key) for key in keys)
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


def _max_key(connection: psycopg.Connection, relation: sql.Identifier, key: str) -> Any:
    row = connection.execute(sql.SQL("SELECT max({}) FROM {}").format(sql.Identifier(key), relation)).fetchone()
    return row[0] if row else None


def _storable_watermark(value: Any) -> Any:
    if not isinstance(value, Decimal):
        return value
    return int(value) if value == value.to_integral_value() else float(value)


def _table_exists(connection: psycopg.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s", [MODELS_SCHEMA, table_name]
    ).fetchone()
    return row is not None


def _table_columns(connection: psycopg.Connection, table_name: str) -> list[tuple[str, str, bool]]:
    rows = connection.execute(
        "SELECT column_name, data_type, is_nullable = 'YES' FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        [MODELS_SCHEMA, table_name],
    ).fetchall()
    return [(str(name), str(data_type), bool(nullable)) for name, data_type, nullable in rows]


def _register_table(
    saved_query: "DataWarehouseSavedQuery",
    source: "ExternalDataSource",
    table_name: str,
    columns: list[tuple[str, str, bool]],
) -> str:
    hogql_name = f"{MODELS_SCHEMA}.{table_name}"
    table = upsert_direct_postgres_table(
        saved_query.table,
        schema_name=hogql_name,
        source=source,
        columns=postgres_columns_to_dwh_columns(columns),
        source_schema=MODELS_SCHEMA,
        source_table_name=table_name,
    )
    link_table_if_materializing(saved_query.team_id, saved_query.id, table.id)
    return hogql_name
