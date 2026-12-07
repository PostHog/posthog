"""Postgres CDC adapter using pgoutput logical replication."""

from __future__ import annotations

import uuid
import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal

import psycopg
import structlog
from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import cdc_error_info
from products.warehouse_sources.backend.temporal.data_imports.cdc.naming import cdc_qualified_table_name
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCLag
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import tls_options
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.config import (
    PostgresCDCConfig,
    PostgresCDCTarget,
    PostgresSetupNames,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.errors import (
    classify_postgres_cdc_error,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.slot_manager import (
    add_table_to_publication,
    cdc_pg_connection,
    create_publication,
    create_slot,
    create_slot_and_publication,
    drop_publication,
    drop_slot,
    drop_slot_and_publication,
    get_max_slot_wal_keep_size_mb,
    get_publication_tables,
    get_slot_lag_bytes,
    get_visible_wal_lsn,
    is_slot_invalidation_error,
    publication_exists,
    remove_table_from_publication,
    slot_exists,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline import (
    client_side_deadline,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import (
    SSLRequiredError,
    _is_dropped_or_connect_timeout,
    _retry_on_connection_dropped,
    source_requires_ssl,
)
from products.warehouse_sources.backend.types import CDCEngine

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import CDCErrorInfo
    from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCStreamReader

logger = logging.getLogger(__name__)

# Both lag statements read catalog views, so a server that answers at all answers in well under this.
LAG_CHECK_CLIENT_DEADLINE_SECONDS = 30
_retry_logger = structlog.get_logger(__name__)


class ManagedPublicationMissingError(Exception):
    """The PostHog-managed publication is gone from the source database while other CDC tables
    still depend on it, so only Repair CDC can bring capture back without a silent gap."""

    def __init__(self, publication_name: str) -> None:
        super().__init__(f'Publication "{publication_name}" does not exist on your database.')
        self.publication_name = publication_name


def _customer_fixable_setup_message(exc: BaseException) -> str | None:
    """User-facing advice when a slot/publication setup failure is one the customer can fix on
    their own database, or None for anything else.

    When the failure is a lack of replication privilege — the most common CDC blocker —
    point at the simplest fix rather than only echoing the raw error: switch the affected
    tables to Incremental sync, which needs only SELECT.
    """
    message = str(exc).lower()
    # PostgreSQL rejects CREATE PUBLICATION FOR TABLE and ALTER PUBLICATION ADD TABLE with this
    # wording when the connecting role does not own the table. A role with REPLICATION and SELECT
    # but no ownership reaches that point, so it needs its own guidance: the replication grant the
    # permission branch below asks for does not fix it.
    if "must be owner of" in message:
        return (
            f"Could not publish the tables CDC syncs: {exc} "
            "PostgreSQL only lets a table's owner publish it. Make the database user the owner of "
            "these tables, or add it to the role that owns them. If you can't change ownership, "
            "switch these tables to Incremental sync instead of CDC. Incremental needs only SELECT "
            "permission."
        )
    is_permission_error = isinstance(exc, psycopg.errors.InsufficientPrivilege) or (
        "permission denied" in message or "must be superuser" in message
    )
    if is_permission_error:
        return (
            f"Failed to create replication slot: {exc} "
            "The database user lacks permission to create logical replication slots. "
            "Either grant it replication access, or switch these tables to Incremental sync "
            "instead of CDC. Incremental needs only SELECT permission."
        )
    # A read replica or read-only standby rejects the CREATE PUBLICATION that CDC needs.
    if "in a read-only transaction" in message:
        return (
            f"Failed to create replication slot: {exc} "
            "CDC has to create a replication slot and publication, which only a writable primary "
            "database allows. This connection points at a read replica or read-only standby. "
            "Connect to the primary database, or switch these tables to Incremental sync, which "
            "needs only SELECT."
        )
    if isinstance(exc, ManagedPublicationMissingError):
        return (
            f"Could not add this table to change data capture: {exc} "
            "PostHog needs it to capture changes, so the other change data capture tables on this "
            "source no longer receive changes. In the source's change data capture settings, click "
            "Repair CDC to recreate it and re-sync those tables. Then turn this table on again."
        )
    # ALTER PUBLICATION ADD TABLE raises this when the table was renamed or dropped on the
    # source database after PostHog last synced the schema — the customer's database, not ours.
    if isinstance(exc, psycopg.errors.UndefinedTable):
        return (
            f"Could not add this table to change data capture: {exc} "
            "The table doesn't exist on your database — it may have been renamed or dropped "
            "since PostHog last synced the schema. Refresh the schema and try again."
        )
    # ALTER PUBLICATION ADD/DROP TABLE raises this when the publication itself is gone — the same
    # condition the streaming path classifies as PUBLICATION_MISSING, but this call site (adding a
    # table to the capture set) reaches psycopg directly rather than through classify_postgres_cdc_error.
    if isinstance(exc, psycopg.errors.UndefinedObject) and "publication" in message:
        return (
            f"Could not add this table to change data capture: {exc} "
            "The publication used for change data capture no longer exists on your database. "
            "Recreate it (self-managed), or use Repair CDC (PostHog-managed) to recreate it, then "
            "try again."
        )
    return None


def _slot_setup_error_message(exc: Exception) -> str:
    """User-facing message for a failed slot/publication setup."""
    return _customer_fixable_setup_message(exc) or f"Failed to create replication slot: {exc}"


def _source_uuid(source: ExternalDataSource | PostgresCDCTarget) -> uuid.UUID:
    return uuid.UUID(source.source_id) if isinstance(source, PostgresCDCTarget) else source.id


def _split_qualified_table(qualified: str, default_schema: str) -> tuple[str, str]:
    """Split a ``schema.table`` name into ``(schema, table)``, falling back to
    ``default_schema`` for a bare table name."""
    if "." in qualified:
        table_schema, table_name = qualified.split(".", 1)
        return table_schema, table_name
    return default_schema, qualified


class PostgresCDCAdapter:
    """CDC management for Postgres sources.

    The management methods take the source model, or a `PostgresCDCTarget` resolved from it.
    Given a target, they open their connection from its values and read no model.
    """

    engine = CDCEngine.POSTGRES

    def parse_cdc_config(self, source: ExternalDataSource | PostgresCDCTarget) -> PostgresCDCConfig:
        if isinstance(source, PostgresCDCTarget):
            return PostgresCDCConfig.from_dict(source.cdc_settings)
        return PostgresCDCConfig.from_source(source)

    def position_to_seq(self, position_serialized: str) -> int:
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.position import PgLSN

        return PgLSN.deserialize(position_serialized).value

    def create_reader(self, source: ExternalDataSource) -> CDCStreamReader:
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.stream_reader import (
            PgCDCConnectionParams,
            PgCDCStreamReader,
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

        inputs = SourceInputsStore.load(source)
        cdc_config = self.parse_cdc_config(source)
        # Two-arg form honors the SSH-tunnel `require_tls` opt-out, matching the management
        # path (slot_manager.cdc_pg_connection) so a tunnelled source that opted out of TLS
        # is not force-upgraded on the data path.
        config = PostgresSource().parse_config(inputs)
        params = PgCDCConnectionParams(
            host=inputs.get("host", ""),
            port=int(inputs.get("port", 5432)),
            database=inputs.get("database", ""),
            user=inputs.get("user", ""),
            password=inputs.get("password", ""),
            require_ssl=source_requires_ssl(source, config),
            tls=tls_options(config),
            slot_name=cdc_config.slot_name,
            publication_name=cdc_config.publication_name,
        )
        return PgCDCStreamReader(params, source=source)

    def current_position(self, conn: Any) -> str:
        return get_visible_wal_lsn(conn)

    @contextmanager
    def management_connection(
        self, source: ExternalDataSource | PostgresCDCTarget, connect_timeout: int = 15
    ) -> Iterator[Any]:
        with cdc_pg_connection(source, connect_timeout=connect_timeout) as conn:
            yield conn

    def validate_prerequisites(
        self,
        source: ExternalDataSource | PostgresCDCTarget,
        management_mode: Literal["posthog", "self_managed"],
        tables: list[str],
        schema: str,
        setup: Mapping[str, Any],
    ) -> list[str]:
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.prerequisite_validator import (
            validate_cdc_prerequisites,
        )

        names = PostgresSetupNames.from_setup(setup)
        publication_name = names.publication_name
        if management_mode == "posthog" and publication_name is None:
            # Mirrors the default setup_resources adopts or creates, so the privilege check looks for it.
            publication_name = f"posthog_pub_{_source_uuid(source).hex[:12]}"
        with self.management_connection(source) as conn:
            return validate_cdc_prerequisites(
                conn=conn,
                management_mode=management_mode,
                tables=tables,
                schema=schema,
                slot_name=names.slot_name,
                publication_name=publication_name,
            )

    def drop_stream(self, conn: Any, source: ExternalDataSource) -> None:
        cdc_config = self.parse_cdc_config(source)
        drop_slot_and_publication(conn, cdc_config.slot_name, cdc_config.publication_name)

    def stream_exists(self, conn: Any, source: ExternalDataSource) -> bool:
        with client_side_deadline(conn, LAG_CHECK_CLIENT_DEADLINE_SECONDS):
            return slot_exists(conn, self.parse_cdc_config(source).slot_name)

    def get_lag(self, conn: Any, source: ExternalDataSource) -> CDCLag | None:
        # The connect timeout ends at the handshake, and a server that then stops answering would hold
        # the caller past its activity heartbeat.
        with client_side_deadline(conn, LAG_CHECK_CLIENT_DEADLINE_SECONDS):
            lag_bytes = get_slot_lag_bytes(conn, self.parse_cdc_config(source).slot_name)
            retention_cap_mb = get_max_slot_wal_keep_size_mb(conn)
        if lag_bytes is None:
            return None
        return CDCLag(behind_bytes=lag_bytes, retention_cap_mb=retention_cap_mb)

    def is_slot_invalidation_error(self, exc: BaseException) -> bool:
        return is_slot_invalidation_error(exc)

    def is_connection_error(self, exc: BaseException) -> bool:
        # psycopg raises OperationalError for every failure to reach the source DB
        # (connect timeout, refused, unreachable host, DNS, dropped, auth); sshtunnel
        # raises BaseSSHTunnelForwarderError when the tunnel itself can't be established;
        # the host policy raises HostNotAllowedError before any socket opens;
        # _connect_to_postgres replaces the OperationalError of a server without SSL
        # with SSLRequiredError, a plain Exception. None points at a bug in our code.
        return isinstance(
            exc, psycopg.OperationalError | BaseSSHTunnelForwarderError | HostNotAllowedError | SSLRequiredError
        )

    def customer_fixable_error_message(self, exc: BaseException) -> str | None:
        return _customer_fixable_setup_message(exc)

    def classify_error(self, exc: BaseException) -> CDCErrorInfo | None:
        category = classify_postgres_cdc_error(exc)
        return cdc_error_info(category) if category is not None else None

    def recreate_stream(self, source: ExternalDataSource | PostgresCDCTarget, tables: list[str]) -> dict[str, Any]:
        """Drop the dead replication slot and create a fresh one against the existing
        publication, recreating the publication first when PostHog owns it and it's gone.

        ``tables`` are schema-qualified ``schema.table`` names — a publication can span
        schemas, so each table keeps its own schema rather than inheriting the source's
        default. Returns the job_inputs updates (new consistent point). Raises when
        recreation isn't possible (no slot configured, customer-owned publication missing).
        """
        cdc_config = self.parse_cdc_config(source)
        if not cdc_config.slot_name:
            raise RuntimeError("Cannot recreate CDC replication slot: no slot name configured for this source")

        default_schema = self._resolve_schema(source)

        def _recreate() -> str:
            with cdc_pg_connection(source) as conn:
                drop_slot(conn, cdc_config.slot_name)
                if cdc_config.publication_name and not publication_exists(conn, cdc_config.publication_name):
                    if cdc_config.management_mode != "posthog":
                        raise RuntimeError(
                            f"Publication '{cdc_config.publication_name}' does not exist on the source database. "
                            "Recreate it (see the CDC setup instructions), then resync the source."
                        )
                    return create_slot_and_publication(
                        conn,
                        cdc_config.slot_name,
                        cdc_config.publication_name,
                        tables=[_split_qualified_table(t, default_schema) for t in tables],
                    )
                return create_slot(conn, cdc_config.slot_name)

        # Recovery reconnects and reruns DDL on a source that just dropped our streaming
        # connection (the slot invalidation that triggered recovery), so a transient drop
        # mid-recreate — the server terminating our backend on a deploy/failover, an idle cull —
        # is likely. drop_slot runs first on every attempt, so retrying is idempotent; absorb the
        # drop in-process instead of failing the whole recovery. Widen the predicate to also
        # retry connect-time timeouts: cdc_pg_connection opens with the same _connect_to_postgres
        # the main streaming path uses, and classify_postgres_cdc_error now treats an exhausted
        # ConnectionTimeout as non-retryable on the assumption every reconnect already timed out —
        # without retrying it here first, a single transient connect timeout would abort recovery
        # instead of reaching that exhausted state. Permanent errors (auth, a missing
        # customer-owned publication) don't match either predicate and re-raise immediately.
        consistent_point = _retry_on_connection_dropped(
            _recreate, _retry_logger, is_retryable=_is_dropped_or_connect_timeout
        )

        return {"cdc_consistent_point": consistent_point}

    def setup_resources(
        self,
        source: ExternalDataSource | PostgresCDCTarget,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        """Create the logical replication slot (and the publication, for PostHog-managed
        mode) on the source database. Returns the cdc_* fields the caller should merge
        into ``source.job_inputs``, or an error string. Cleans up partial state on failure.
        """
        management_mode: Literal["posthog", "self_managed"] = (
            "self_managed" if payload.get("cdc_management_mode") == "self_managed" else "posthog"
        )
        source_id = _source_uuid(source)
        default_slot_name = f"posthog_{source_id.hex[:12]}"
        slot_name = payload.get("cdc_slot_name") or default_slot_name
        default_pub_name = "posthog_pub" if management_mode == "self_managed" else f"posthog_pub_{source_id.hex[:12]}"
        pub_name = payload.get("cdc_publication_name") or default_pub_name
        uses_default_posthog_resources = (
            management_mode == "posthog" and slot_name == default_slot_name and pub_name == default_pub_name
        )

        resource_fields: dict[str, Any] = {
            "cdc_management_mode": management_mode,
            "cdc_slot_name": slot_name,
            "cdc_publication_name": pub_name,
        }

        if management_mode == "posthog":
            created_publication = False
            created_slot = False
            try:
                with cdc_pg_connection(source) as conn:
                    slot_present = slot_exists(conn, slot_name)
                    publication_present = publication_exists(conn, pub_name)
                    # Default names are source-id derived, so pre-existing resources are recoverable
                    # PostHog state from this source. Custom-name conflicts still belong to the user/DBA.
                    if uses_default_posthog_resources and slot_present:
                        if not publication_present:
                            create_publication(conn, pub_name, tables=[])
                        logger.info("Adopted existing CDC slot/publication for source_id=%s", source_id)
                        return resource_fields, None
                    if slot_present:
                        return {}, f"A replication slot named '{slot_name}' already exists on your database."
                    if uses_default_posthog_resources and publication_present:
                        resource_fields["cdc_consistent_point"] = create_slot(conn, slot_name)
                        logger.info("Adopted existing CDC publication for source_id=%s", source_id)
                        return resource_fields, None
                    if publication_present:
                        return {}, f"A publication named '{pub_name}' already exists on your database."
                    create_publication(conn, pub_name, tables=[])
                    created_publication = True
                    resource_fields["cdc_consistent_point"] = create_slot(conn, slot_name)
                    created_slot = True
            except Exception as e:
                logger.exception("Failed to create CDC slot and publication: %s", e)
                try:
                    with cdc_pg_connection(source, connect_timeout=10) as conn:
                        if created_slot and created_publication:
                            drop_slot_and_publication(conn, slot_name, pub_name)
                        elif created_slot:
                            drop_slot(conn, slot_name)
                        elif created_publication:
                            drop_publication(conn, pub_name)
                except Exception as rollback_error:
                    logger.exception("Failed to roll back partial CDC slot/publication: %s", rollback_error)
                return {}, _slot_setup_error_message(e)
            return resource_fields, None

        # self_managed: the publication is customer-owned; PostHog only creates the slot.
        try:
            with cdc_pg_connection(source) as conn:
                if slot_exists(conn, slot_name):
                    return {}, f"A replication slot named '{slot_name}' already exists on your database."
                if not publication_exists(conn, pub_name):
                    return (
                        {},
                        (
                            f"Publication '{pub_name}' does not exist. Run the CREATE PUBLICATION "
                            f"statement we showed you, then retry."
                        ),
                    )
                resource_fields["cdc_consistent_point"] = create_slot(conn, slot_name)
        except Exception as e:
            logger.exception("Failed to set up self-managed CDC slot: %s", e)
            # Slot only — the publication is customer-owned.
            try:
                with cdc_pg_connection(source, connect_timeout=10) as conn:
                    drop_slot(conn, slot_name)
            except Exception as rollback_error:
                logger.exception("Failed to roll back partial self-managed CDC slot: %s", rollback_error)
            return {}, _slot_setup_error_message(e)
        return resource_fields, None

    def cleanup_resources(self, source: ExternalDataSource | PostgresCDCTarget) -> None:
        """Drop the PostHog-managed replication slot (and publication, for PostHog-managed
        mode) on the source database. Self-managed mode drops only the slot — the
        publication is customer-owned. Best-effort: logs and continues on errors.
        """
        cdc_config = self.parse_cdc_config(source)
        if not cdc_config.enabled or not cdc_config.slot_name:
            return
        try:
            with cdc_pg_connection(source, connect_timeout=10) as conn:
                if cdc_config.management_mode == "self_managed":
                    drop_slot(conn, cdc_config.slot_name)
                elif cdc_config.publication_name:
                    drop_slot_and_publication(conn, cdc_config.slot_name, cdc_config.publication_name)
        except Exception:
            logger.exception(
                "Failed to drop CDC slot/publication on source DB (best-effort), source_id=%s slot=%s",
                _source_uuid(source),
                cdc_config.slot_name,
            )

    def get_status(self, source: ExternalDataSource | PostgresCDCTarget) -> dict[str, Any]:
        """Read live slot/publication existence and WAL lag from the source DB."""
        cdc_config = self.parse_cdc_config(source)
        with cdc_pg_connection(source, connect_timeout=10) as conn:
            slot_present = slot_exists(conn, cdc_config.slot_name) if cdc_config.slot_name else False
            pub_present = (
                publication_exists(conn, cdc_config.publication_name) if cdc_config.publication_name else False
            )
            lag_bytes = get_slot_lag_bytes(conn, cdc_config.slot_name) if cdc_config.slot_name else None
            published_tables = (
                get_publication_tables(conn, cdc_config.publication_name)
                if cdc_config.publication_name and pub_present
                else []
            )
        return {
            "slot_name": cdc_config.slot_name,
            "publication_name": cdc_config.publication_name,
            "slot_exists": slot_present,
            "publication_exists": pub_present,
            "lag_bytes": lag_bytes,
            "published_tables": published_tables,
        }

    def capture_resources_present(self, status: Mapping[str, Any]) -> bool:
        return status.get("slot_exists") is not False and status.get("publication_exists") is not False

    def add_table(
        self,
        source: ExternalDataSource | PostgresCDCTarget,
        schema: str,
        table: str,
        *,
        active_cdc_tables: Sequence[str] | None = None,
    ) -> None:
        """ALTER PUBLICATION ADD TABLE. No-op for self-managed / no publication. Recreates a missing
        managed publication when no other active CDC table depends on it. Raises on failure.

        ``active_cdc_tables`` are the ``schema.table`` names of the source's CDC tables with sync on.
        A target must pass them; for a source model they are read only when the publication is missing.
        """
        self._alter_publication_membership(source, schema, table, add=True, active_cdc_tables=active_cdc_tables)

    def remove_table(self, source: ExternalDataSource | PostgresCDCTarget, schema: str, table: str) -> None:
        """Best-effort ALTER PUBLICATION DROP TABLE. No-op for self-managed / no publication."""
        try:
            self._alter_publication_membership(source, schema, table, add=False)
        except Exception:
            logger.exception(
                "Failed to remove table %s.%s from CDC publication (best-effort), source_id=%s",
                schema,
                table,
                _source_uuid(source),
            )

    def manages_capture_set(self, source: ExternalDataSource | PostgresCDCTarget) -> bool:
        return self._managed_publication_name(source) is not None

    def _alter_publication_membership(
        self,
        source: ExternalDataSource | PostgresCDCTarget,
        schema: str,
        table: str,
        add: bool,
        active_cdc_tables: Sequence[str] | None = None,
    ) -> None:
        publication_name = self._managed_publication_name(source)
        if publication_name is None:
            return
        with cdc_pg_connection(source) as conn:
            if not add:
                remove_table_from_publication(conn, publication_name, schema, table)
                return
            try:
                add_table_to_publication(conn, publication_name, schema, table)
            except psycopg.errors.UndefinedObject:
                conn.rollback()
                if publication_exists(conn, publication_name):
                    raise
                if active_cdc_tables is None:
                    active_cdc_tables = self._active_cdc_tables(source)
                self._recreate_missing_publication(conn, source, publication_name, schema, table, active_cdc_tables)

    def _recreate_missing_publication(
        self,
        conn: psycopg.Connection,
        source: ExternalDataSource | PostgresCDCTarget,
        publication_name: str,
        schema: str,
        table: str,
        active_cdc_tables: Sequence[str],
    ) -> None:
        # Another active CDC table lost its changes from the moment the publication was dropped.
        # A silent recreate would hide that gap, and Repair CDC refuses to run once the publication
        # exists again. So recreate only when no other table streams through the slot.
        new_table = f"{schema}.{table}"
        if any(active_table != new_table for active_table in active_cdc_tables):
            raise ManagedPublicationMissingError(publication_name)
        create_publication(conn, publication_name, tables=[])
        add_table_to_publication(conn, publication_name, schema, table)
        logger.warning(
            "Recreated missing CDC publication '%s' for source_id=%s", publication_name, _source_uuid(source)
        )

    def _active_cdc_tables(self, source: ExternalDataSource | PostgresCDCTarget) -> list[str]:
        if isinstance(source, PostgresCDCTarget):
            raise TypeError("A resolved CDC target must pass active_cdc_tables to add_table")
        default_schema = self._resolve_schema(source)
        active_cdc_schemas = ExternalDataSchema.objects.filter(
            team_id=source.team_id,
            source=source,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        ).exclude(deleted=True)
        return [cdc_qualified_table_name(s, default_schema) for s in active_cdc_schemas]

    def _managed_publication_name(self, source: ExternalDataSource | PostgresCDCTarget) -> str | None:
        cdc_config = self.parse_cdc_config(source)
        # PostHog only manages the publication in posthog-managed mode.
        if cdc_config.management_mode != "posthog" or not cdc_config.publication_name:
            return None
        return cdc_config.publication_name

    def _resolve_schema(self, source: ExternalDataSource | PostgresCDCTarget) -> str:
        if isinstance(source, PostgresCDCTarget):
            return source.default_schema
        raw = SourceInputsStore.load_settings(source).get("schema")
        return raw.strip() if isinstance(raw, str) and raw.strip() else "public"
