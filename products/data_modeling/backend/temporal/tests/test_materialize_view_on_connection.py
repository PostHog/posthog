import math
import uuid
import asyncio
from collections.abc import Iterator
from datetime import timedelta

import pytest
from unittest.mock import patch

from django.db import connection as django_connection

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.sync import database_sync_to_async
from posthog.test.waiting import wait_until

from products.data_modeling.backend.facade.flags import CONNECTION_MODELS_FEATURE_FLAG
from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery, Edge, Node, NodeType
from products.data_modeling.backend.logic.connection_models import (
    COLUMN_PROBE_LIMIT,
    COLUMN_PROBES_PER_TEAM,
    ConnectionBuildCancelledError,
    ConnectionBuildControl,
    ConnectionModelError,
    materialize_on_connection,
)
from products.data_modeling.backend.logic.saved_query_deletion import delete_saved_query
from products.data_modeling.backend.logic.view_column_refresh import refresh_view_columns
from products.data_modeling.backend.temporal.activities import MaterializeViewInputs, materialize_view_activity
from products.data_modeling.backend.temporal.workflows.materialize_view import NON_RETRYABLE_ERRORS
from products.data_warehouse.backend.facade.api import upsert_direct_postgres_table
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseTable,
    ExternalDataSource,
    postgres_columns_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.source_management import SSL_REQUIRED_AFTER_DATE

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]

READER_ROLE = "posthog_models_test_reader"
READER_PASSWORD = "posthog_models_test_reader"
REVENUE_QUERY = "SELECT customer_id, sum(amount) AS revenue FROM orders GROUP BY customer_id"
ORDERS_QUERY = "SELECT id, position, amount FROM orders"
ID_INCREMENTAL_CONFIG = {"enabled": True, "incremental_key": "id", "unique_key": ["id"], "lookback_seconds": 0}


def _warehouse_dsn() -> dict[str, str]:
    settings_dict = django_connection.settings_dict
    return {
        "host": settings_dict["HOST"],
        "port": str(settings_dict["PORT"]),
        "dbname": settings_dict["NAME"],
        "user": settings_dict["USER"],
        "password": settings_dict["PASSWORD"],
    }


def _run_in_warehouse(statement: sql.Composed) -> list[tuple]:
    with psycopg.connect(make_conninfo(**_warehouse_dsn()), autocommit=True) as warehouse:
        cursor = warehouse.execute(statement)
        return cursor.fetchall() if cursor.description else []


@pytest.fixture
def shop_schema() -> Iterator[str]:
    schema = f"shop_{uuid.uuid4().hex[:8]}"
    orders = sql.Identifier(schema, "orders")
    _run_in_warehouse(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    _run_in_warehouse(
        sql.SQL("CREATE TABLE {} (id integer, customer_id integer, amount integer, position numeric(10, 1))").format(
            orders
        )
    )
    _run_in_warehouse(sql.SQL("INSERT INTO {} VALUES (1, 1, 10, 1.5), (2, 1, 20, 2.5), (3, 2, 5, 3.5)").format(orders))
    yield schema


async def _connection_view(
    ateam,
    adag,
    schema: str,
    user: str,
    password: str,
    *,
    query: str = REVENUE_QUERY,
    incremental_config: dict | None = None,
    view_materialization_enabled: bool = True,
    is_materialized: bool = True,
) -> tuple[Node, ExternalDataSource]:
    def create() -> tuple[Node, ExternalDataSource]:
        dsn = _warehouse_dsn()
        source = ExternalDataSource.objects.create(
            team=ateam,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.COMPLETED,
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            view_materialization_enabled=view_materialization_enabled,
            job_inputs={
                "host": dsn["host"],
                "port": int(dsn["port"]),
                "database": dsn["dbname"],
                "user": user,
                "password": password,
                "schema": schema,
            },
        )
        ExternalDataSource.objects.filter(pk=source.pk).update(created_at=SSL_REQUIRED_AFTER_DATE - timedelta(days=1))
        source.refresh_from_db()
        upsert_direct_postgres_table(
            None,
            schema_name="orders",
            source=source,
            columns=postgres_columns_to_dwh_columns(
                [
                    ("id", "integer", True),
                    ("customer_id", "integer", True),
                    ("amount", "integer", True),
                    ("position", "numeric", True),
                ]
            ),
            source_schema=schema,
            source_table_name="orders",
        )
        view = DataWarehouseSavedQuery.objects.create(
            team=ateam,
            name=f"customer_revenue_{uuid.uuid4().hex[:8]}",
            query={"kind": "HogQLQuery", "query": query, "connectionId": str(source.pk)},
            incremental_config=incremental_config,
            is_materialized=is_materialized,
        )
        node = Node.objects.create(team=ateam, dag=adag, saved_query=view, name=view.name, type=NodeType.MAT_VIEW)
        return node, source

    return await database_sync_to_async(create)()


async def _materialize(activity_environment, ateam, adag, ajob, node: Node):
    inputs = MaterializeViewInputs(team_id=ateam.pk, dag_id=str(adag.id), node_id=str(node.id), job_id=str(ajob.id))
    with patch(
        "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
    ):
        return await activity_environment.run(materialize_view_activity, inputs)


def _view_id(node: Node) -> uuid.UUID:
    assert node.saved_query is not None
    return node.saved_query.id


def _built_table_name(node: Node) -> str:
    return f"{node.name}_{_view_id(node).hex}"


def _built_rows(node: Node, key: str, value: str) -> list[tuple]:
    return _run_in_warehouse(
        sql.SQL("SELECT {key}, {value} FROM {table} ORDER BY {key}").format(
            key=sql.Identifier(key),
            value=sql.Identifier(value),
            table=sql.Identifier("posthog_models", _built_table_name(node)),
        )
    )


def _models_table_exists(table_name: str) -> bool:
    return bool(
        _run_in_warehouse(
            sql.SQL("SELECT 1 FROM pg_tables WHERE schemaname = {} AND tablename = {}").format(
                sql.Literal("posthog_models"), sql.Literal(table_name)
            )
        )
    )


def _built_table_exists(node: Node) -> bool:
    return _models_table_exists(_built_table_name(node))


def _load_view(node: Node) -> DataWarehouseSavedQuery:
    return DataWarehouseSavedQuery.objects.select_related("team", "table").get(pk=_view_id(node))


def _build_directly(
    saved_query: DataWarehouseSavedQuery, ajob: DataModelingJob, control: ConnectionBuildControl | None = None
) -> None:
    with patch(
        "posthoganalytics.feature_enabled", side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG
    ):
        materialize_on_connection(saved_query, ajob, control)


async def test_builds_the_view_inside_its_connection_and_rebuilds_it_on_the_next_run(
    activity_environment, ateam, adag, ajob, shop_schema
):
    settings_dict = django_connection.settings_dict
    node, source = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])

    first = await _materialize(activity_environment, ateam, adag, ajob, node)
    _run_in_warehouse(sql.SQL("INSERT INTO {} VALUES (4, 3, 7, 4.5)").format(sql.Identifier(shop_schema, "orders")))
    second = await _materialize(activity_environment, ateam, adag, ajob, node)

    assert (first.row_count, second.row_count, first.file_uris) == (2, 3, [])
    assert _built_rows(node, "customer_id", "revenue") == [(1, 30), (2, 5), (3, 7)]
    registered = await database_sync_to_async(
        lambda: list(
            DataWarehouseTable.objects.filter(team_id=ateam.pk, external_data_source_id=source.pk)
            .exclude(deleted=True)
            .values_list("name", "url_pattern")
        )
    )()
    assert sorted(registered) == sorted(
        [("orders", "direct://postgres"), (f"posthog_models.{_built_table_name(node)}", "direct://postgres")]
    )
    view = await database_sync_to_async(DataWarehouseSavedQuery.objects.select_related("table").get)(
        team_id=ateam.pk, name=node.name
    )
    assert view.table is not None
    assert view.table.name == f"posthog_models.{_built_table_name(node)}"


async def test_a_build_runs_the_built_in_function_and_not_one_planted_in_the_source_schema(
    activity_environment, ateam, adag, ajob, shop_schema
):
    _run_in_warehouse(
        sql.SQL(
            "CREATE FUNCTION {}(integer) RETURNS double precision LANGUAGE sql AS 'SELECT 0::double precision'"
        ).format(sql.Identifier(shop_schema, "sqrt"))
    )
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query="SELECT id, sqrt(amount) AS root FROM orders",
    )

    await _materialize(activity_environment, ateam, adag, ajob, node)

    assert _built_rows(node, "id", "root") == [(1, math.sqrt(10)), (2, math.sqrt(20)), (3, math.sqrt(5))]


async def test_deleting_the_view_drops_its_built_table_from_the_connection(
    activity_environment, ateam, adag, ajob, shop_schema, django_capture_on_commit_callbacks
):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])
    await _materialize(activity_environment, ateam, adag, ajob, node)

    def delete() -> None:
        with django_capture_on_commit_callbacks(execute=True):
            delete_saved_query(DataWarehouseSavedQuery.objects.select_related("table").get(pk=_view_id(node)))

    await database_sync_to_async(delete)()

    assert not _built_table_exists(node)


@pytest.mark.parametrize("incremental_key", ["id", "position"])
async def test_an_incremental_view_merges_only_the_new_rows_into_the_built_table(
    activity_environment, ateam, adag, ajob, shop_schema, incremental_key
):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query=ORDERS_QUERY,
        incremental_config={**ID_INCREMENTAL_CONFIG, "incremental_key": incremental_key},
    )

    first = await _materialize(activity_environment, ateam, adag, ajob, node)
    _run_in_warehouse(
        sql.SQL("UPDATE {} SET amount = 999 WHERE id = 1").format(
            sql.Identifier("posthog_models", _built_table_name(node))
        )
    )
    _run_in_warehouse(sql.SQL("INSERT INTO {} VALUES (4, 3, 7, 4.5)").format(sql.Identifier(shop_schema, "orders")))
    second = await _materialize(activity_environment, ateam, adag, ajob, node)

    assert (first.incremental, first.row_count, second.incremental, second.row_count) == (False, 3, True, 2)
    assert _built_rows(node, "id", "amount") == [(1, 999), (2, 20), (3, 5), (4, 7)]
    job = await database_sync_to_async(DataModelingJob.objects.get)(pk=ajob.pk)
    assert job.run_mode == DataModelingJob.RunMode.INCREMENTAL
    assert _run_in_warehouse(
        sql.SQL("SELECT indexdef FROM pg_indexes WHERE schemaname = {} AND tablename = {}").format(
            sql.Literal("posthog_models"), sql.Literal(_built_table_name(node))
        )
    )


@pytest.mark.parametrize(
    "bad_id, error", [(1, "more than one row per unique key"), (None, "null value in the unique key")]
)
async def test_a_build_with_a_broken_unique_key_publishes_nothing(
    activity_environment, ateam, adag, ajob, shop_schema, bad_id, error
):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query=ORDERS_QUERY,
        incremental_config=ID_INCREMENTAL_CONFIG,
    )
    _run_in_warehouse(
        sql.SQL("INSERT INTO {} VALUES ({}, 9, 9, 9.5)").format(
            sql.Identifier(shop_schema, "orders"), sql.Literal(bad_id)
        )
    )

    with pytest.raises(ConnectionModelError, match=error):
        await _materialize(activity_environment, ateam, adag, ajob, node)

    assert not _built_table_exists(node)


async def test_a_full_rebuild_that_returns_no_rows_clears_the_watermark(
    activity_environment, ateam, adag, ajob, shop_schema
):
    settings_dict = django_connection.settings_dict
    node, source = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query=ORDERS_QUERY,
        incremental_config=ID_INCREMENTAL_CONFIG,
    )
    await _materialize(activity_environment, ateam, adag, ajob, node)
    await database_sync_to_async(
        lambda: DataWarehouseSavedQuery.objects.filter(pk=_view_id(node)).update(
            query={"kind": "HogQLQuery", "query": f"{ORDERS_QUERY} WHERE id > 100", "connectionId": str(source.pk)}
        )
    )()

    rebuilt = await _materialize(activity_environment, ateam, adag, ajob, node)

    view = await database_sync_to_async(DataWarehouseSavedQuery.objects.get)(pk=_view_id(node))
    assert (rebuilt.incremental, rebuilt.row_count) == (False, 0)
    assert "watermark" not in (view.incremental_state or {})


@pytest.mark.parametrize("column_change", ["amount TYPE bigint", "position TYPE numeric(10, 2)"])
async def test_an_incremental_run_rebuilds_the_table_when_the_columns_change(
    activity_environment, ateam, adag, ajob, shop_schema, column_change
):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query="SELECT * FROM orders",
        incremental_config=ID_INCREMENTAL_CONFIG,
    )
    await _materialize(activity_environment, ateam, adag, ajob, node)
    orders = sql.Identifier(shop_schema, "orders")
    _run_in_warehouse(sql.SQL("ALTER TABLE {} ALTER COLUMN ").format(orders) + sql.SQL(column_change))
    _run_in_warehouse(sql.SQL("INSERT INTO {} VALUES (4, 3, 7, 4.5)").format(orders))

    second = await _materialize(activity_environment, ateam, adag, ajob, node)

    assert (second.incremental, second.row_count) == (False, 4)
    assert _built_rows(node, "id", "amount") == [(1, 10), (2, 20), (3, 5), (4, 7)]


async def test_a_build_that_finishes_after_materialization_is_turned_off_leaves_nothing(ateam, adag, ajob, shop_schema):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])

    def build_after_turning_off() -> None:
        saved_query = _load_view(node)
        DataWarehouseSavedQuery.objects.filter(pk=_view_id(node)).update(is_materialized=False)
        _build_directly(saved_query, ajob)

    await database_sync_to_async(build_after_turning_off)()

    view = await database_sync_to_async(DataWarehouseSavedQuery.objects.get)(pk=_view_id(node))
    live_built_tables = await database_sync_to_async(
        lambda: (
            DataWarehouseTable.objects.filter(team_id=ateam.pk, name__startswith="posthog_models.")
            .exclude(deleted=True)
            .count()
        )
    )()
    assert (view.table_id, live_built_tables, _built_table_exists(node)) == (None, 0, False)


async def test_an_incremental_run_keeps_a_row_just_above_a_high_precision_decimal_watermark(
    activity_environment, ateam, adag, ajob, shop_schema
):
    orders = sql.Identifier(shop_schema, "orders")
    _run_in_warehouse(sql.SQL("ALTER TABLE {} ALTER COLUMN position TYPE numeric(30, 20)").format(orders))
    _run_in_warehouse(sql.SQL("UPDATE {} SET position = 1.00000000000000011 + id * 0.00000000000000001").format(orders))
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query=ORDERS_QUERY,
        incremental_config={**ID_INCREMENTAL_CONFIG, "incremental_key": "position"},
    )

    await _materialize(activity_environment, ateam, adag, ajob, node)
    _run_in_warehouse(sql.SQL("INSERT INTO {} VALUES (4, 3, 7, 1.00000000000000015)").format(orders))
    second = await _materialize(activity_environment, ateam, adag, ajob, node)

    assert second.incremental
    assert _built_rows(node, "id", "amount") == [(1, 10), (2, 20), (3, 5), (4, 7)]


@pytest.mark.parametrize("latest_position", ["NaN", "1e40"])
async def test_a_build_whose_incremental_key_ends_on_a_number_it_cannot_track_publishes_nothing(
    activity_environment, ateam, adag, ajob, shop_schema, latest_position
):
    orders = sql.Identifier(shop_schema, "orders")
    _run_in_warehouse(sql.SQL("ALTER TABLE {} ALTER COLUMN position TYPE numeric").format(orders))
    _run_in_warehouse(
        sql.SQL("INSERT INTO {} VALUES (4, 3, 7, {}::numeric)").format(orders, sql.Literal(latest_position))
    )
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query=ORDERS_QUERY,
        incremental_config={**ID_INCREMENTAL_CONFIG, "incremental_key": "position"},
    )

    with pytest.raises(ConnectionModelError, match="incremental key"):
        await _materialize(activity_environment, ateam, adag, ajob, node)

    assert not _built_table_exists(node)


def _build_waits_on_its_lock(node: Node) -> bool:
    lock_key = _view_id(node).int >> 65
    return bool(
        _run_in_warehouse(
            sql.SQL(
                "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND classid = {} AND objid = {}"
            ).format(sql.Literal(lock_key >> 32), sql.Literal(lock_key & 0xFFFFFFFF))
        )
    )


@pytest.mark.parametrize("waiting_step", ["build", "session_setup"])
async def test_cancelling_a_build_on_a_server_that_ignores_the_cancel_ends_the_build(
    activity_environment, ateam, adag, ajob, shop_schema, waiting_step
):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])
    lock_key = _view_id(node).int >> 65
    session_setup_sql = f"SELECT pg_advisory_lock({lock_key})" if waiting_step == "session_setup" else None

    with (
        psycopg.connect(make_conninfo(**_warehouse_dsn()), autocommit=True) as lock_holder,
        patch.object(psycopg.Connection, "cancel_safe"),
        patch("products.data_modeling.backend.temporal.activities.materialize_view.CONNECTION_CANCEL_GRACE_SECONDS", 0),
        patch(
            "posthog.hogql.direct_sql.postgres_adapter.direct_postgres_session_setup_sql",
            return_value=session_setup_sql,
        ),
    ):
        lock_holder.execute("SELECT pg_advisory_lock(%s)", [lock_key])
        build = asyncio.ensure_future(_materialize(activity_environment, ateam, adag, ajob, node))
        await asyncio.to_thread(wait_until, lambda: _build_waits_on_its_lock(node), timeout=30)
        activity_environment.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(build, timeout=30)


async def test_a_swap_that_cannot_lock_the_built_table_leaves_no_build_table(ateam, adag, ajob, shop_schema):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])

    def rebuild_while_a_reader_holds_the_built_table() -> None:
        _build_directly(_load_view(node), ajob)
        with psycopg.connect(make_conninfo(**_warehouse_dsn())) as reader:
            reader.execute(
                sql.SQL("SELECT 1 FROM {} LIMIT 0").format(sql.Identifier("posthog_models", _built_table_name(node)))
            )
            with (
                patch("products.data_modeling.backend.logic.connection_models.SWAP_LOCK_TIMEOUT", "50ms"),
                pytest.raises(psycopg.errors.LockNotAvailable),
            ):
                _build_directly(_load_view(node), ajob)

    await database_sync_to_async(rebuild_while_a_reader_holds_the_built_table)()

    assert not _models_table_exists(f"posthog_build_{_view_id(node).hex}")
    assert _built_rows(node, "customer_id", "revenue") == [(1, 30), (2, 5)]


async def test_a_cancelled_build_writes_nothing(ateam, adag, ajob, shop_schema):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])
    control = ConnectionBuildControl()
    control.cancel()

    with pytest.raises(ConnectionBuildCancelledError):
        await database_sync_to_async(lambda: _build_directly(_load_view(node), ajob, control))()

    assert not _built_table_exists(node)


async def test_a_connection_that_cannot_create_tables_fails_without_retrying(
    activity_environment, ateam, adag, ajob, shop_schema
):
    _run_in_warehouse(
        sql.SQL(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {role}) "
            "THEN CREATE ROLE {ident} LOGIN PASSWORD {password}; END IF; END $$"
        ).format(
            role=sql.Literal(READER_ROLE), ident=sql.Identifier(READER_ROLE), password=sql.Literal(READER_PASSWORD)
        )
    )
    _run_in_warehouse(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(shop_schema), sql.Identifier(READER_ROLE))
    )
    _run_in_warehouse(
        sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(shop_schema, "orders"), sql.Identifier(READER_ROLE))
    )
    node, _ = await _connection_view(ateam, adag, shop_schema, READER_ROLE, READER_PASSWORD)

    with pytest.raises(ConnectionModelError, match="Grant CREATE and USAGE on schema posthog_models"):
        await _materialize(activity_environment, ateam, adag, ajob, node)

    assert ConnectionModelError.__name__ in NON_RETRYABLE_ERRORS


@pytest.mark.parametrize(
    "view_options, error",
    [
        ({"view_materialization_enabled": False}, "does not let PostHog materialize views"),
        ({"is_materialized": False}, "Materialize this view before you run it"),
    ],
)
async def test_a_connection_that_does_not_allow_builds_fails_without_retrying(
    activity_environment, ateam, adag, ajob, shop_schema, view_options, error
):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(
        ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"], **view_options
    )

    with pytest.raises(ConnectionModelError, match=error):
        await _materialize(activity_environment, ateam, adag, ajob, node)

    assert not _built_table_exists(node)


def _int_columns(*names: str) -> dict[str, dict]:
    return {name: {"hogql": "IntegerDatabaseField", "clickhouse": "Int32", "valid": True} for name in names}


async def test_a_view_that_reads_a_connection_view_picks_up_its_new_columns(ateam, adag, shop_schema):
    settings_dict = django_connection.settings_dict
    upstream, source = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query="SELECT id, amount FROM orders",
    )

    def refresh_after_the_upstream_view_gains_a_column() -> tuple[set[uuid.UUID], DataWarehouseSavedQuery]:
        downstream = DataWarehouseSavedQuery.objects.create(
            team=ateam,
            name=f"downstream_{uuid.uuid4().hex[:8]}",
            query={"kind": "HogQLQuery", "query": f"SELECT * FROM {upstream.name}", "connectionId": str(source.pk)},
            columns=_int_columns("id", "amount"),
        )
        DataWarehouseSavedQuery.objects.filter(pk=_view_id(upstream)).update(
            query={
                "kind": "HogQLQuery",
                "query": "SELECT id, amount, customer_id FROM orders",
                "connectionId": str(source.pk),
            },
            columns=_int_columns("id", "amount", "customer_id"),
        )
        with patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
        ):
            changed = refresh_view_columns(ateam, [downstream.id], None)
        downstream.refresh_from_db()
        return changed, downstream

    changed, downstream = await database_sync_to_async(refresh_after_the_upstream_view_gains_a_column)()

    assert changed == {downstream.id}
    assert set(downstream.columns or {}) == {"id", "amount", "customer_id"}


async def test_a_column_refresh_on_a_server_that_stops_answering_gives_up_at_its_deadline(ateam, adag, shop_schema):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])
    lock_key = _view_id(node).int >> 65

    def refresh_while_the_server_hangs() -> set[uuid.UUID]:
        with (
            patch(
                "posthog.hogql.direct_sql.postgres_adapter.direct_postgres_session_setup_sql",
                return_value=f"SELECT pg_advisory_lock({lock_key})",
            ),
            patch("products.data_modeling.backend.logic.connection_models.COLUMN_PROBE_STATEMENT_TIMEOUT_MS", 0),
            patch("products.data_modeling.backend.logic.connection_models.COLUMN_PROBE_DEADLINE_SECONDS", 1),
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
            ),
        ):
            return refresh_view_columns(ateam, [_view_id(node)], None)

    with psycopg.connect(make_conninfo(**_warehouse_dsn()), autocommit=True) as lock_holder:
        lock_holder.execute("SELECT pg_advisory_lock(%s)", [lock_key])
        changed = await asyncio.wait_for(database_sync_to_async(refresh_while_the_server_hangs)(), timeout=20)

    assert changed == set()


async def test_a_column_refresh_waits_for_a_retry_while_the_team_runs_its_most_probes(ateam, adag, shop_schema):
    settings_dict = django_connection.settings_dict
    node, _ = await _connection_view(ateam, adag, shop_schema, settings_dict["USER"], settings_dict["PASSWORD"])

    def refresh_with_every_probe_slot_taken() -> None:
        slots = [COLUMN_PROBE_LIMIT.use(team_id=ateam.pk) for _ in range(COLUMN_PROBES_PER_TEAM)]
        try:
            with (
                patch(
                    "posthoganalytics.feature_enabled",
                    side_effect=lambda key, *_, **__: key == CONNECTION_MODELS_FEATURE_FLAG,
                ),
                pytest.raises(ConcurrencyLimitExceeded),
            ):
                refresh_view_columns(ateam, [_view_id(node)], None)
        finally:
            for slot in slots:
                if slot is not None:
                    COLUMN_PROBE_LIMIT.release(slot)

    await database_sync_to_async(refresh_with_every_probe_slot_taken)()


async def test_a_rebuild_that_adds_a_column_refreshes_the_views_that_read_it(
    ateam, adag, ajob, shop_schema, django_capture_on_commit_callbacks
):
    settings_dict = django_connection.settings_dict
    upstream, source = await _connection_view(
        ateam,
        adag,
        shop_schema,
        settings_dict["USER"],
        settings_dict["PASSWORD"],
        query="SELECT id, amount FROM orders",
    )

    def rebuild_the_upstream_view_with_a_new_column() -> tuple[DataWarehouseSavedQuery, DataWarehouseSavedQuery]:
        _build_directly(_load_view(upstream), ajob)
        downstream = DataWarehouseSavedQuery.objects.create(
            team=ateam,
            name=f"downstream_{uuid.uuid4().hex[:8]}",
            query={"kind": "HogQLQuery", "query": f"SELECT * FROM {upstream.name}", "connectionId": str(source.pk)},
            columns=_int_columns("id", "amount"),
        )
        downstream_node = Node.objects.create(
            team=ateam, dag=adag, saved_query=downstream, name=downstream.name, type=NodeType.VIEW
        )
        Edge.objects.create(team=ateam, dag=adag, source=upstream, target=downstream_node)
        DataWarehouseSavedQuery.objects.filter(pk=_view_id(upstream)).update(
            query={
                "kind": "HogQLQuery",
                "query": "SELECT id, amount, customer_id FROM orders",
                "connectionId": str(source.pk),
            }
        )
        with django_capture_on_commit_callbacks(execute=True):
            _build_directly(_load_view(upstream), ajob)
        downstream.refresh_from_db()
        return _load_view(upstream), downstream

    rebuilt, downstream = await database_sync_to_async(rebuild_the_upstream_view_with_a_new_column)()

    assert rebuilt.table is not None
    assert rebuilt.table.column_order == ["id", "amount", "customer_id"]
    assert set(downstream.columns or {}) == {"id", "amount", "customer_id"}
