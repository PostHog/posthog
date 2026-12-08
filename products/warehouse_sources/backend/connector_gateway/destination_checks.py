"""The destination connection probes that open a connection to the customer's system.

Each probe returns the failure as a plain string, or None when the destination is usable. The
strings are the values of the contract's `DestinationCheckFailure`, which `CheckFailure` in
`presentation/destination_connection_check.py` mirrors. That module also holds the messages the user sees.
"""

import socket
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import psycopg
import structlog
from psycopg import errors as pg_errors

from posthog.psycopg_helpers import UserServerCursor

from products.warehouse_sources.backend.connector_gateway.contract.actions.destination import DestinationCheckFailure
from products.warehouse_sources.backend.facade.destinations import probe_motherduck_destination
from products.warehouse_sources.backend.facade.source_management import HostNotAllowedError, pinned_host_kwargs

logger = structlog.get_logger(__name__)

CONNECT_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MILLISECONDS = 5_000
MOTHERDUCK_CONNECT_TIMEOUT_SECONDS = 15

# A file that does not exist. libpq reads ~/.postgresql by default, and web pods cannot read that
# directory, so the connection names this path for the root certificate, client certificate and key.
MISSING_CERT_PATH = "/tmp/posthog/batch-exports/MISSING.crt"

UNREACHABLE = DestinationCheckFailure.UNREACHABLE.value
AUTHENTICATION = DestinationCheckFailure.AUTHENTICATION.value
UNKNOWN_DATABASE = DestinationCheckFailure.UNKNOWN_DATABASE.value
MISSING_PRIVILEGE = DestinationCheckFailure.MISSING_PRIVILEGE.value


@contextmanager
def _ssl_root_cert_path(ssl_root_cert: str | None) -> Iterator[str]:
    if ssl_root_cert is None:
        yield MISSING_CERT_PATH
        return
    if ssl_root_cert == "system":
        yield ssl_root_cert
        return
    with tempfile.NamedTemporaryFile(mode="w", suffix=".crt") as cert_file:
        cert_file.write(ssl_root_cert)
        cert_file.flush()
        yield cert_file.name


@contextmanager
def _query_deadline(connection: psycopg.Connection, timeout_seconds: float) -> Iterator[None]:
    """Interrupt libpq's socket if an untrusted server ignores the statement timeout."""

    def _interrupt() -> None:
        try:
            interrupt_socket = socket.socket(fileno=connection.pgconn.socket)
            try:
                interrupt_socket.shutdown(socket.SHUT_RDWR)
            finally:
                # The request thread owns libpq's descriptor and closes it after the query unwinds.
                interrupt_socket.detach()
        except Exception:
            pass

    timer = threading.Timer(timeout_seconds, _interrupt)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        # Wait for a callback that already started before the connection owner can close and reuse its descriptor.
        timer.join()


def probe_postgres(config: Mapping[str, Any], team_id: int) -> str | None:
    """Connect to the destination with a short timeout and check that a writer can create tables.

    `config` holds `host`, `port`, `user`, `password`, `ssl_mode`, `ssl_root_cert` (a PEM, `system`, or `None` for no custom root), `database` and
    `schema`. The writer creates a schema that does not exist yet, so a missing schema needs the
    CREATE privilege on the database instead.
    """
    database = config["database"]
    schema = config["schema"]

    try:
        host_kwargs = pinned_host_kwargs(
            config["host"],
            port=config["port"],
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            team_id=team_id,
        )
        with _ssl_root_cert_path(config["ssl_root_cert"]) as ssl_root_cert:
            with psycopg.connect(
                user=config["user"],
                password=config["password"],
                dbname=database,
                port=config["port"],
                sslmode=config["ssl_mode"],
                sslrootcert=ssl_root_cert,
                # Web pods run with an unreadable HOME, so libpq's default ~/.postgresql client cert
                # lookup fails with "Permission denied" before the TLS handshake starts.
                sslcert=MISSING_CERT_PATH,
                sslkey=MISSING_CERT_PATH,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                options=f"-c statement_timeout={STATEMENT_TIMEOUT_MILLISECONDS}",
                autocommit=True,
                cursor_factory=UserServerCursor,
                **host_kwargs,
            ) as connection:
                with _query_deadline(connection, CONNECT_TIMEOUT_SECONDS), connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)", (schema,))
                    schema_row = cursor.fetchone()
                    if schema_row is not None and schema_row[0]:
                        cursor.execute("SELECT has_schema_privilege(current_user, %s, 'CREATE')", (schema,))
                    else:
                        cursor.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
                    privilege_row = cursor.fetchone()
                    if privilege_row is None or not privilege_row[0]:
                        return MISSING_PRIVILEGE
    except (pg_errors.InvalidPassword, pg_errors.InvalidAuthorizationSpecification):
        return AUTHENTICATION
    except pg_errors.InvalidCatalogName:
        return UNKNOWN_DATABASE
    except pg_errors.InsufficientPrivilege:
        return MISSING_PRIVILEGE
    except (psycopg.Error, HostNotAllowedError) as error:
        # The user sees one generic message, so the driver's reason is only in this log.
        logger.warning(
            "postgres_destination_check_unreachable",
            team_id=team_id,
            error_type=type(error).__name__,
            error=str(error),
        )
        return UNREACHABLE
    return None


def probe_motherduck(config: Mapping[str, Any], team_id: int) -> str | None:
    """Connect to the destination's MotherDuck database and check that a writer can create tables.

    `config` holds `access_token`, `database` and `schema`. The probe does not use `team_id`.
    """
    return probe_motherduck_destination(
        config["access_token"],
        config["database"],
        config["schema"],
        timeout_seconds=MOTHERDUCK_CONNECT_TIMEOUT_SECONDS,
    )


class UnsupportedDestinationTypeError(ValueError):
    pass


# Keyed by the destination type, which is the `ExternalDataDestination.Type` value.
DESTINATION_PROBES: dict[str, Callable[[Mapping[str, Any], int], str | None]] = {
    "Postgres": probe_postgres,
    "MotherDuck": probe_motherduck,
}


def check_connection(destination_type: str, config: Mapping[str, Any], team_id: int) -> str | None:
    probe = DESTINATION_PROBES.get(destination_type)
    if probe is None:
        raise UnsupportedDestinationTypeError(f"Destination type {destination_type} has no connection check")
    return probe(config, team_id)
