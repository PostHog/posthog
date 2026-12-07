"""Replication slot and publication lifecycle management for PostgreSQL CDC."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import psycopg
from psycopg import sql

from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.config import PostgresCDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline import (
    client_side_deadline,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.postgres import (
        PostgresSourceConfig,
    )

logger = logging.getLogger(__name__)


def _connection_config(source: ExternalDataSource) -> tuple[PostgresSourceConfig, bool]:
    from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import source_requires_ssl
    from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

    config = PostgresSource().parse_config(SourceInputsStore.load(source))
    # Pass `config` so the SSH-tunnel `require_tls` opt-out is honored, matching the main
    # pipeline path. Without it SSL is forced on, and a database reached over an SSH tunnel
    # that doesn't speak SSL fails with "server does not support SSL, but SSL was required".
    return config, source_requires_ssl(source, config)


def resolve_cdc_target(source: ExternalDataSource) -> PostgresCDCTarget:
    """Read what a CDC management call needs from the source, including its stored credentials."""
    config, require_ssl = _connection_config(source)
    settings = SourceInputsStore.load_settings(source)
    raw_schema = settings.get("schema")
    return PostgresCDCTarget(
        source_id=str(source.id),
        team_id=source.team_id,
        config=config,
        require_ssl=require_ssl,
        cdc_settings={key: value for key, value in settings.items() if key.startswith("cdc_")},
        default_schema=raw_schema.strip() if isinstance(raw_schema, str) and raw_schema.strip() else "public",
    )


@contextmanager
def cdc_pg_connection(
    source: ExternalDataSource | PostgresCDCTarget, connect_timeout: int = 15
) -> Iterator[psycopg.Connection]:
    """Open a connection to the source database for CDC management operations.

    A source model's connection config is read here. A `PostgresCDCTarget` already holds it, so
    that call needs no database access. Handles SSH tunnel and delegates the actual connection
    to _connect_to_postgres which owns SSL cert overrides.
    """
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import tls_options
    from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import _connect_to_postgres
    from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

    if isinstance(source, PostgresCDCTarget):
        config, require_ssl = source.config, source.require_ssl
    else:
        config, require_ssl = _connection_config(source)
    team_id = source.team_id

    with PostgresSource().with_ssh_tunnel(config, team_id) as (host, port):
        conn = _connect_to_postgres(
            host=host,
            port=port,
            database=config.database,
            user=config.user,
            password=config.password,
            require_ssl=require_ssl,
            connect_timeout=connect_timeout,
            tls=tls_options(config),
            team_id=team_id,
        )
        try:
            yield conn
        finally:
            conn.close()


def create_slot_and_publication(
    conn: psycopg.Connection,
    slot_name: str,
    pub_name: str,
    tables: list[tuple[str, str]],
) -> str:
    """Create a publication and replication slot.

    ``tables`` is a list of ``(schema, table)`` pairs — each table is qualified by
    its own schema, since a publication can span schemas. An empty list creates an
    empty publication (tables added later via ALTER PUBLICATION ADD TABLE).

    Returns the consistent_point LSN from slot creation.
    """
    create_publication(conn, pub_name, tables)
    consistent_point = create_slot(conn, slot_name)
    logger.info("Created publication '%s' with slot '%s'", pub_name, slot_name)
    return consistent_point


def create_publication(
    conn: psycopg.Connection,
    pub_name: str,
    tables: list[tuple[str, str]],
) -> None:
    """Create a publication, optionally pre-populated with schema-qualified tables."""
    with conn.cursor() as cur:
        if tables:
            table_list = sql.SQL(", ").join(
                sql.SQL("{}.{}").format(sql.Identifier(table_schema), sql.Identifier(table_name))
                for table_schema, table_name in tables
            )
            cur.execute(
                sql.SQL("CREATE PUBLICATION {} FOR TABLE {} WITH (publish_via_partition_root = true)").format(
                    sql.Identifier(pub_name),
                    table_list,
                )
            )
        else:
            # Empty publication — tables added individually via ALTER PUBLICATION ADD TABLE
            cur.execute(
                sql.SQL("CREATE PUBLICATION {}").format(
                    sql.Identifier(pub_name),
                )
            )
        # Commit immediately so callers can create a replication slot on the same connection next.
        conn.commit()
    logger.info("Created publication '%s'", pub_name)


def create_slot(conn: psycopg.Connection, slot_name: str) -> str:
    """Create just a logical replication slot against an already-existing publication.

    Used by self-managed CDC: the customer's DBA creates the publication with an owner
    account, then PostHog creates and manages the slot with its own REPLICATION user.

    Returns the consistent_point LSN from slot creation.
    """
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL("SELECT lsn FROM pg_create_logical_replication_slot({}, 'pgoutput')").format(
                sql.Literal(slot_name),
            )
        )
        row = cur.fetchone()
        if row is None:
            raise RuntimeError(f"pg_create_logical_replication_slot returned no result for slot '{slot_name}'")
        consistent_point: str = row[0]
        conn.commit()

    logger.info("Created replication slot '%s' at LSN %s", slot_name, consistent_point)
    return consistent_point


def drop_slot(conn: psycopg.Connection, slot_name: str) -> None:
    """Drop just the replication slot. Best-effort — used by self-managed rollback,
    where the publication is customer-owned and must not be touched.
    """
    with conn.cursor() as cur:
        try:
            cur.execute(
                sql.SQL("SELECT pg_drop_replication_slot({})").format(sql.Literal(slot_name)),
            )
            conn.commit()
            logger.info("Dropped replication slot '%s'", slot_name)
        except psycopg.errors.UndefinedObject:
            conn.rollback()
            logger.info("Replication slot '%s' does not exist, skipping drop", slot_name)
        except Exception:
            conn.rollback()
            logger.exception("Failed to drop replication slot '%s'", slot_name)


def drop_slot_and_publication(
    conn: psycopg.Connection,
    slot_name: str,
    pub_name: str,
) -> None:
    """Drop a replication slot and publication. Best-effort — logs and continues on errors."""
    drop_slot(conn, slot_name)
    drop_publication(conn, pub_name)


def drop_publication(
    conn: psycopg.Connection,
    pub_name: str,
) -> None:
    """Drop a publication. Best-effort — logs and continues on errors."""
    with conn.cursor() as cur:
        try:
            cur.execute(
                sql.SQL("DROP PUBLICATION IF EXISTS {}").format(sql.Identifier(pub_name)),
            )
            conn.commit()
            logger.info("Dropped publication '%s'", pub_name)
        except Exception:
            conn.rollback()
            logger.exception("Failed to drop publication '%s'", pub_name)


def add_table_to_publication(
    conn: psycopg.Connection,
    pub_name: str,
    schema: str,
    table: str,
) -> None:
    """Add a table to an existing publication. No-op if already a member."""
    with conn.cursor() as cur:
        try:
            cur.execute(
                sql.SQL("ALTER PUBLICATION {} ADD TABLE {}.{}").format(
                    sql.Identifier(pub_name),
                    sql.Identifier(schema),
                    sql.Identifier(table),
                )
            )
            conn.commit()
        except psycopg.errors.DuplicateObject:
            conn.rollback()
            logger.info("Table %s.%s is already in publication '%s', skipping", schema, table, pub_name)
            return

    logger.info("Added table %s.%s to publication '%s'", schema, table, pub_name)


def remove_table_from_publication(
    conn: psycopg.Connection,
    pub_name: str,
    schema: str,
    table: str,
) -> None:
    """Remove a table from an existing publication. No-op if not a member."""
    with conn.cursor() as cur:
        try:
            cur.execute(
                sql.SQL("ALTER PUBLICATION {} DROP TABLE {}.{}").format(
                    sql.Identifier(pub_name),
                    sql.Identifier(schema),
                    sql.Identifier(table),
                )
            )
            conn.commit()
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            logger.info("Table %s.%s is not in publication '%s', skipping", schema, table, pub_name)
            return

    logger.info("Removed table %s.%s from publication '%s'", schema, table, pub_name)


# Substrings of the errors Postgres raises when reading from / advancing a slot that it
# invalidated (max_slot_wal_keep_size exceeded). Wordings differ across PG 13–17.
_SLOT_INVALIDATION_MESSAGE_MARKERS = (
    "can no longer get changes from replication slot",
    "slot has been invalidated",
    "cannot advance replication slot that has not previously reserved WAL",
)


def is_slot_invalidation_error(exc: BaseException) -> bool:
    """Whether the exception (or anything in its chain) means the replication slot is
    unusable and must be recreated: invalidated by Postgres or dropped entirely.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current)
        if isinstance(current, psycopg.errors.ObjectNotInPrerequisiteState) and any(
            marker in message for marker in _SLOT_INVALIDATION_MESSAGE_MARKERS
        ):
            return True
        if (
            isinstance(current, psycopg.errors.UndefinedObject)
            and "replication slot" in message
            and "does not exist" in message
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def get_max_slot_wal_keep_size_mb(conn: psycopg.Connection) -> int | None:
    """The server's max_slot_wal_keep_size in MB, or None when unlimited (-1) or unreadable."""
    with conn.cursor() as cur:
        cur.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'max_slot_wal_keep_size'")
        row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    value = int(row[0])
    return value if value >= 0 else None


VISIBLE_WAL_WAIT_SECONDS = 30.0
_VISIBLE_WAL_POLL_SECONDS = 0.5
_VISIBLE_WAL_STATEMENT_GRACE_SECONDS = 10.0

# An xid's exclusive lock outlives the commit becoming visible, and prepared transactions hold one too.
# A snapshot's xip list would miss xids at or past its xmax.
_RUNNING_FROM = (
    "FROM pg_locks l "
    "LEFT JOIN pg_stat_activity a ON a.pid = l.pid "
    "LEFT JOIN pg_prepared_xacts p ON p.transaction = l.transactionid "
    "WHERE l.locktype = 'transactionid' AND l.mode = 'ExclusiveLock' AND l.granted "
    "AND l.pid IS DISTINCT FROM pg_backend_pid() AND coalesce(a.datname, p.database) = current_database()"
)
_RUNNING_XIDS = "SELECT coalesce(array_agg(DISTINCT l.transactionid::text::bigint), '{}') " + _RUNNING_FROM

# `pg_stat_activity` is snapshotted once per transaction, so each check clears it to see new backends.
_NOT_VISIBLE_MARKER = "posthog_wal_position_not_visible"
_WAIT_FOR_XIDS = (
    "DO $wait$ DECLARE deadline timestamptz := clock_timestamp() + make_interval(secs => {timeout}); "
    "BEGIN LOOP "
    "PERFORM pg_stat_clear_snapshot(); "
    "EXIT WHEN NOT EXISTS (SELECT 1 " + _RUNNING_FROM + " AND l.transactionid::text::bigint = ANY({xids})); "
    "IF clock_timestamp() >= deadline THEN RAISE EXCEPTION '" + _NOT_VISIBLE_MARKER + "'; END IF; "
    "PERFORM pg_sleep({poll}); "
    "END LOOP; END $wait$"
)


class WalPositionNotVisibleError(Exception):
    """A transaction running when the WAL position was read did not end in time."""


def get_visible_wal_lsn(conn: psycopg.Connection, *, timeout: float = VISIBLE_WAL_WAIT_SECONDS) -> str:
    """A WAL position whose every commit is visible to any snapshot taken after the call returns.

    A commit writes its WAL before it becomes visible, and with synchronous replication it stays
    invisible until a standby confirms it. Such a transaction is still running after the position is
    read, so waiting for every one running then to end closes the gap. The insert position, not the
    write position, so an asynchronous commit already visible is not left above it. A standby
    reports how far it has replayed, since it writes no WAL of its own.
    """
    with client_side_deadline(conn, timeout + _VISIBLE_WAL_STATEMENT_GRACE_SECONDS), conn.cursor() as cur:
        cur.execute(
            "SELECT (CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn() ELSE pg_current_wal_insert_lsn() END)::text"
        )
        row = cur.fetchone()
        if row is None or row[0] is None:
            raise ValueError("The server reported no WAL position")
        lsn = str(row[0])
        cur.execute("SELECT pg_stat_clear_snapshot()")
        cur.execute(_RUNNING_XIDS)
        row = cur.fetchone()
        running = [int(xid) for xid in row[0]] if row is not None and isinstance(row[0], list) else []
        if not running:
            return lsn
        wait = sql.SQL(_WAIT_FOR_XIDS).format(
            timeout=sql.Literal(float(timeout)),
            xids=sql.SQL("ARRAY[{}]::bigint[]").format(sql.SQL(",").join(sql.Literal(xid) for xid in running)),
            poll=sql.Literal(_VISIBLE_WAL_POLL_SECONDS),
        )
        try:
            cur.execute(wait)
        except psycopg.errors.RaiseException as e:
            if _NOT_VISIBLE_MARKER not in str(e):
                raise
            raise WalPositionNotVisibleError(f"{len(running)} transaction(s) still running after {timeout}s") from e
    return lsn


def get_slot_lag_bytes(conn: psycopg.Connection, slot_name: str) -> int | None:
    """Get the WAL lag in bytes for a replication slot.

    Returns None if the slot doesn't exist or has no confirmed_flush_lsn.
    """
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)::bigint "
                "FROM pg_replication_slots WHERE slot_name = {}"
            ).format(sql.Literal(slot_name))
        )
        row = cur.fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])


def slot_exists(conn: psycopg.Connection, slot_name: str) -> bool:
    """Check if a replication slot exists."""
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT 1 FROM pg_replication_slots WHERE slot_name = {}").format(sql.Literal(slot_name)))
        return cur.fetchone() is not None


def publication_exists(conn: psycopg.Connection, pub_name: str) -> bool:
    """Check if a publication exists."""
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT 1 FROM pg_publication WHERE pubname = {}").format(sql.Literal(pub_name)))
        return cur.fetchone() is not None


def get_publication_tables(conn: psycopg.Connection, pub_name: str) -> list[str]:
    """List the schema-qualified tables (``schema.table``) in a publication, sorted.

    Returns an empty list when the publication doesn't exist or has no tables.
    These are exactly the tables whose changes the replication slot streams.
    """
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "SELECT schemaname, tablename FROM pg_publication_tables "
                "WHERE pubname = {} ORDER BY schemaname, tablename"
            ).format(sql.Literal(pub_name))
        )
        return [f"{schemaname}.{tablename}" for schemaname, tablename in cur.fetchall()]
