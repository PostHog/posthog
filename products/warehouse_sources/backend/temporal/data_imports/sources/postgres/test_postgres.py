import re
import errno
import socket
import threading
from collections.abc import Generator, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import time_machine
from unittest import mock
from unittest.mock import MagicMock, patch

from django.db import (
    OperationalError as DjangoOperationalError,
    connection as django_connection,
)
from django.test import override_settings

import psycopg
import pyarrow as pa
import structlog
from parameterized import parameterized
from psycopg import sql
from sshtunnel import BaseSSHTunnelForwarderError

from posthog.dataclasses import frozen
from posthog.psycopg_helpers import (
    BINARY_RESULT_ERROR,
    HOST_RESOLUTION_TIMEOUT_ERROR,
    TEMPORARY_HOST_RESOLUTION_ERROR,
    UserServerCursor,
)

import products.warehouse_sources.backend.temporal.data_imports.sources.postgres.partitioned_tables as partitioned_tables_pkg
from products.warehouse_sources.backend.models.ssh_tunnel import SSHGatewayClosedBeforeBannerError
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    DEFAULT_NUMERIC_SCALE,
    MAX_NUMERIC_SCALE,
    QueryTimeoutException,
    TemporaryFileSizeExceedsLimitException,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_TABLE_SIZE_BYTES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.table_stats import table_payload_bytes
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HostNotAllowedError,
    TemporaryHostResolutionError,
    _resolve_hostaddr_with_timeout,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import batching
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.keyset import KeysetResumeState
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.types import Table
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tests.resolver import addrinfo
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import TLSOptions
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline import (
    CLIENT_DEADLINE_ERROR,
    ClientDeadlineExceededError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.exceptions import (
    ForeignServerUnreachableError,
    XminUnsupportedError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.partitioned_tables import (
    WINDOW_MAX_CONNECTION_DROP_RETRIES,
    WINDOW_MAX_QUERY_CANCELED_RETRIES,
    WINDOW_MAX_SERIALIZATION_RETRIES,
    ChildPartition,
    PartitionStrategy,
    build_partition_query,
    derive_upper_bound,
    get_partition_strategy,
    is_supported_incremental_type_for_window,
    iterate_date_windows,
    iterate_partitions,
    list_child_partitions,
    partition_bounds_for_range,
    should_preserve_asc_sort,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import (
    _MAX_SETUP_CONNECTION_DROPPED_RETRIES,
    _MAX_SETUP_RECOVERY_CONFLICT_RETRIES,
    _MIN_RECOVERY_CONFLICT_CHUNK_SIZE,
    _SSH_HANDSHAKE_EOF_ERROR,
    _STREAM_SERVER_CURSOR,
    _TCP_LIVENESS_KWARGS,
    EXPLAIN_CLIENT_DEADLINE_SECONDS,
    FORCE_UTF8_CLIENT_ENCODING,
    METADATA_STATEMENT_TIMEOUT_MS,
    MIN_SIZE_SAMPLE_PERCENT,
    SIZE_SAMPLE_MAX_ROWS,
    SIZE_SAMPLE_TARGET_ROWS,
    SSL_REQUIRED_AFTER_DATE,
    UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS,
    XMIN_PROJECTED_COLUMN,
    JsonAsStringLoader,
    LenientTextLoader,
    NetworkAsStringLoader,
    PostgresDiscoveredSchema,
    PostgresImplementation,
    PostgresKeyset,
    PostgreSQLColumn,
    RangeAsStringLoader,
    SafeDateLoader,
    SafeTimeLoader,
    SafeTimestampLoader,
    SafeTimestamptzLoader,
    SafeTimetzLoader,
    SSLRequiredError,
    XminBounds,
    _build_count_query,
    _build_query,
    _capture_xmin_ceiling,
    _check_keyset_page_plan,
    _connect_to_postgres,
    _connect_with_dropped_retry,
    _fetch_rows_for,
    _full_table_timeout_error,
    _get_estimated_row_count_for_partitioned_table,
    _get_partition_settings,
    _get_partition_settings_for_partitioned_table,
    _get_primary_keys,
    _get_rows_to_sync,
    _get_sslmode,
    _get_table,
    _get_table_chunk_size,
    _has_duplicate_primary_keys,
    _is_connection_dropped_error,
    _is_connection_limit_error,
    _is_dropped_or_connect_timeout,
    _is_invalid_ssl_negotiation_response,
    _is_options_startup_param_unsupported,
    _is_partitioned_table,
    _is_read_replica,
    _is_statement_timeout_error,
    _is_unsupported_function_error,
    _is_unsupported_statement_timeout_error,
    _next_recovery_conflict_chunk_size,
    _normalize_function_names,
    _open_connection,
    _parent_primary_key,
    _pk_uniqueness_probe_timeout_error,
    _raise_if_setup_connection_broken,
    _recovery_conflict_abort_error,
    _rls_active_from_conn,
    _role_subject_to_rls,
    _safe_close_connection,
    _schema_discovery_timeout_error,
    _schemas_from_conn,
    _size_sample_percent,
    _statement_timeout_as_non_retryable,
    _TableChunking,
    _tunnel_with_handshake_translation,
    _xmin_capable_tables_from_conn,
    filter_postgres_incremental_fields,
    get_connection_metadata,
    get_enforced_unique_keys,
    get_foreign_keys,
    get_leading_index_columns,
    get_postgres_row_count,
    get_schemas,
    new_source_requires_ssl,
    postgres_source,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource
from products.warehouse_sources.backend.types import IncrementalFieldType


@pytest.fixture
def server_cursor_path():
    # Every full load over a seekable key reads by keyset seek. These tests cover the server-cursor
    # path, which still serves a table without one, so they make the table ineligible to seek.
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.resolve_postgres_keyset",
        return_value=PostgresKeyset(reason="no_primary_key"),
    ):
        yield


class TestSafeDateLoader:
    @pytest.fixture
    def loader(self):
        return SafeDateLoader(oid=1082)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            (b"2024-01-15", date(2024, 1, 15)),
            (b"1999-12-31", date(1999, 12, 31)),
            (b"0001-01-01", date(1, 1, 1)),
            (b"9999-12-31", date(9999, 12, 31)),
            (b"48113-11-21", date.max),
            (b"10000-01-01", date.max),
            (b"99999-12-31", date.max),
            (b"infinity", date.max),
            (b"-infinity", date.min),
            (b"-0001-01-01", date.min),
            (b"-0044-03-15", date.min),
            (b"0000-01-01", date.min),
            (b"0044-03-15 BC", date.min),
            # duckdb/duckgres render `date` in text mode with a trailing time component; the
            # date portion must survive rather than falling through to a fabricated 9999-12-31.
            (b"2022-04-01 00:00:00", date(2022, 4, 1)),
            (b"2022-04-01T00:00:00", date(2022, 4, 1)),
            (b"2022-04-01 00:00:00+00", date(2022, 4, 1)),
            (b"  2024-01-15  ", date(2024, 1, 15)),
            (None, None),
        ],
    )
    def test_load_dates(self, loader, input_data, expected):
        assert loader.load(input_data) == expected

    @pytest.mark.parametrize("input_data", [b"04/01/2022", b"not-a-date", b"20220401"])
    def test_unparseable_dates_raise_instead_of_clamping(self, loader, input_data):
        # A silent clamp to date.max corrupts the whole column with a real-looking date;
        # an unparseable value must surface as a loud sync failure instead.
        with pytest.raises(ValueError):
            loader.load(input_data)


class TestSafeTimestampLoader:
    @pytest.fixture
    def loader(self):
        return SafeTimestampLoader(oid=1114)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            (b"2024-01-15 10:30:00", datetime(2024, 1, 15, 10, 30, 0)),
            (b"2024-01-15 10:30:00.123456", datetime(2024, 1, 15, 10, 30, 0, 123456)),
            (b"0001-01-01 00:00:00", datetime(1, 1, 1, 0, 0, 0)),
            (b"9999-12-31 23:59:59", datetime(9999, 12, 31, 23, 59, 59)),
            (b"200082-12-31 18:30:00", datetime.max),
            (b"20424-11-14 10:30:00", datetime.max),
            (b"10000-01-01 00:00:00", datetime.max),
            (b"infinity", datetime.max),
            (b"-infinity", datetime.min),
            (b"0044-03-15 00:00:00 BC", datetime.min),
            (None, None),
        ],
    )
    def test_load_timestamps(self, loader, input_data, expected):
        assert loader.load(input_data) == expected

    def test_clamped_values_are_naive(self, loader):
        assert loader.load(b"200082-12-31 18:30:00").tzinfo is None


class TestSafeTimestamptzLoader:
    @pytest.fixture
    def loader(self):
        return SafeTimestamptzLoader(oid=1184)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            (b"2024-01-15 10:30:00+00", datetime(2024, 1, 15, 10, 30, 0, tzinfo=UTC)),
            (b"200082-12-31 18:30:00+00", datetime.max.replace(tzinfo=UTC)),
            (b"infinity", datetime.max.replace(tzinfo=UTC)),
            (b"-infinity", datetime.min.replace(tzinfo=UTC)),
            (None, None),
        ],
    )
    def test_load_timestamptz(self, loader, input_data, expected):
        assert loader.load(input_data) == expected

    def test_clamped_values_are_utc_aware(self, loader):
        # timestamptz columns map to a UTC-aware Arrow type, so clamps must stay aware
        # to avoid mixing naive and aware datetimes in the same column.
        assert loader.load(b"200082-12-31 18:30:00+00").tzinfo is UTC


class TestSafeTimeLoader:
    @pytest.fixture
    def loader(self):
        return SafeTimeLoader(oid=1083)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            # Postgres allows 24:00:00 (end-of-day) but Python's time caps at 23 — clamp to max.
            (b"24:00:00", time.max),
            (b"24:00:00.000000", time.max),
            # Normal values are parsed unchanged.
            (b"00:00:00", time(0, 0, 0)),
            (b"13:45:30", time(13, 45, 30)),
            (b"13:45:30.123456", time(13, 45, 30, 123456)),
            (b"23:59:59.999999", time(23, 59, 59, 999999)),
        ],
    )
    def test_load_times(self, loader, input_data, expected):
        assert loader.load(input_data) == expected

    def test_non_hour_24_errors_still_propagate(self, loader):
        with pytest.raises(psycopg.DataError):
            loader.load(b"99:99:99")


class TestSafeTimetzLoader:
    @pytest.fixture
    def loader(self):
        return SafeTimetzLoader(oid=1266)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            (b"24:00:00+00", time.max.replace(tzinfo=UTC)),
            (b"24:00:00.000000+00", time.max.replace(tzinfo=UTC)),
            (b"24:00:00+05:30", time.max.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))),
            (b"24:00:00-08", time.max.replace(tzinfo=timezone(timedelta(hours=-8)))),
            (b"13:45:30+02", time(13, 45, 30, tzinfo=timezone(timedelta(hours=2)))),
        ],
    )
    def test_load_timetz(self, loader, input_data, expected):
        assert loader.load(input_data) == expected


class TestPostgresImplementationWiring:
    def test_source_exposes_postgres_implementation_singleton(self):
        source = PostgresSource()
        assert isinstance(source.get_implementation, PostgresImplementation)
        # Same instance across two PostgresSource constructions — module-level singleton.
        assert source.get_implementation is PostgresSource().get_implementation

    def test_get_incremental_filter_returns_filter_postgres_incremental_fields(self):
        impl = PostgresSource().get_implementation
        assert impl.get_incremental_filter() is filter_postgres_incremental_fields


class TestPostgresSourceMetadataConnectionErrors:
    def test_posthog_database_connection_failure_propagates_unwrapped(self):
        # `source_for_pipeline` first reads sync metadata from PostHog's own database. A transient
        # connection failure there (e.g. a DNS blip resolving our host) must propagate as the same
        # Django `OperationalError` it was raised as. `_handle_import_error` already classifies that
        # type, regardless of message, as a self-recovering app-DB blip and keeps it out of error
        # tracking — wrapping it in a source-specific exception type would hide it from that check
        # and report it as a new bug on every occurrence instead.
        source = PostgresSource()
        config = MagicMock()
        inputs = MagicMock()
        original_error = DjangoOperationalError("[Errno -2] Name or service not known")

        with (
            patch.object(PostgresSource, "make_ssh_tunnel_func", return_value=None),
            patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema"
            ) as mock_schema_model,
        ):
            mock_schema_model.objects.select_related.return_value.get.side_effect = original_error
            with pytest.raises(DjangoOperationalError) as exc_info:
                source.source_for_pipeline(config, MagicMock(), inputs)

        assert exc_info.value is original_error


class TestPostgresSourceForeignServerConnectionError:
    def test_foreign_server_connection_failure_stays_retryable(self):
        # A setup query touched a postgres_fdw foreign table and the foreign server it points at
        # refused the connection (SQLSTATE 08001). libpq embeds "... Connection refused" verbatim,
        # which would collide with the connect-time "Connection refused" non-retryable rule meant for
        # the direct connection — so a transient foreign-server outage must be re-raised clear of that
        # substring to stay retryable instead of disabling a healthy sync.
        source = PostgresSource()
        schema_model = mock.MagicMock()
        schema_model.is_cdc = False
        schema_model.cdc_mode = None
        schema_model.schema_metadata = {"source_schema": "public", "source_table_name": "orders"}
        schema_model.initial_sync_complete = True

        inputs = mock.MagicMock(
            schema_id="00000000-0000-0000-0000-000000000000",
            schema_name="orders",
            team_id=1,
        )
        config = mock.MagicMock(user="u", password="p", database="db", schema="public")

        fdw_error = psycopg.errors.SqlclientUnableToEstablishSqlconnection(
            'could not connect to server "some_fdw_server"\n'
            'DETAIL:  connection to server at "10.0.0.5", port 5432 failed: Connection refused\n'
            "\tIs the server running on that host and accepting TCP/IP connections?"
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source",
                side_effect=fdw_error,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            objects_mock.select_related.return_value.get.return_value = schema_model
            with pytest.raises(ForeignServerUnreachableError) as exc_info:
                source.source_for_pipeline(config, MagicMock(), inputs)

        error_msg = str(exc_info.value)
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"A foreign-server connection failure must stay retryable: {error_msg}"
        assert "Connection refused" not in error_msg

        # Also classified in get_retryable_errors, so _handle_import_error logs this self-recovering
        # failure as a warning instead of flooding error tracking with an exception on every retry.
        assert error_message_matches(error_msg, source.get_retryable_errors())

        message = next(
            (
                friendly
                for pattern, friendly in source.get_retry_exhausted_errors().items()
                if error_message_matches(error_msg, [pattern])
            ),
            None,
        )
        assert message is not None, "an unreachable foreign server must surface an actionable message once exhausted"
        assert "still enabled" in message.lower()


class TestPostgresSourceNonRetryableErrors:
    @pytest.fixture
    def source(self):
        return PostgresSource()

    @pytest.mark.parametrize(
        "error_msg",
        [
            'OperationalError: connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL: MaxClientsInSessionMode: max clients reached',
            # Newer Supabase/Supavisor session-mode pooler wording for the same client-slot
            # exhaustion as "MaxClientsInSessionMode: max clients reached". The pooler has
            # momentarily run out of client slots (pool_size reached); it recovers as connections
            # free up, so a fresh attempt succeeds — must stay retryable.
            'OperationalError: connection failed: connection to server at "44.216.29.125", port 5432 failed: FATAL:  (EMAXCONNSESSION) max clients reached in session mode - max clients are limited to pool_size: 15',
            'OperationalError: connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL: remaining connection slots are reserved for roles with the SUPERUSER attribute',
            'OperationalError: connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL: too many connections for role "user"',
            # Server-wide max_connections reached. Transient capacity on the customer's DB — a slot
            # frees as soon as another connection closes — so it's retried in-process on connect and
            # must stay out of NonRetryableErrors.
            'OperationalError: connection failed: connection to server at "142.93.153.201", port 25060 failed: FATAL:  sorry, too many clients already',
            # Mid-stream SSL/connection drops during schema discovery — the pooler culled an idle
            # connection or the socket died. A fresh attempt reconnects, so these must stay retryable.
            "consuming input failed: SSL connection has been closed unexpectedly",
            # The socket-level variant of the same TLS drop (network blip / idle cull mid-stream). It
            # triggers the offset-chunking recovery and must stay retryable — only the reconnect wall it
            # can hit on a hot-standby-disabled replica is non-retryable (see the permanent cases below).
            "consuming input failed: SSL SYSCALL error: EOF detected",
            "the connection is lost",
            # A hot standby still reaching a consistent recovery point (SQLSTATE 57P03). Transient —
            # it accepts connections once recovery completes — so unlike the permanent
            # hot-standby-disabled refusal it must stay out of NonRetryableErrors.
            'connection failed: connection to server at "127.0.0.1", port 5432 failed: FATAL:  the database system is not yet accepting connections DETAIL:  Consistent recovery state has not been yet reached.',
            # A connect that timed out on every in-process attempt. The same schema often syncs again
            # on the next run with no change to the source.
            "ConnectionTimeout: connection timeout expired",
            # A pooler wake timeout on one address and connect timeouts on the others. Both are
            # temporary, so the timeout lines must not disable the sync either.
            'OperationalError: connection failed: connection to server at "198.51.100.7", port 5432 failed: '
            "FATAL:  Failed to connect to database: authentication did not complete within 5000ms\n"
            "Multiple connection attempts failed. All failures were:\n"
            "- host: 'db.example.com', port: '5432', hostaddr: '198.51.100.8': connection timeout expired",
            # Supavisor blocks a project for a short time after failed sign-ins from any client, so the
            # block alone does not prove that this source's credentials are wrong.
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  (ECIRCUITBREAKER) too many authentication failures, new connections are temporarily blocked',
            # The one "(EAUTHQUERY)" outcome that clears on its own, so a key on the bare code must
            # not disable it along with the missing-user and secret-format outcomes.
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  (EAUTHQUERY) auth_query secret check timed out',
            # Scaleway's serverless proxy has refused an existing database this way for a day, then
            # served it again, so the refusal must not disable the sync.
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  No database with this UUID: 00000000-0000-4000-8000-000000000000',
        ],
    )
    def test_transient_connection_errors_are_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Transient error should be retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            'psycopg2.OperationalError: could not connect to server: Connection refused\n\tIs the server running on host "10.0.0.1" and accepting TCP/IP connections on port 5432?',
            'psycopg2.OperationalError: could not connect to server: No route to host\n\tIs the server running on host "10.0.0.1"?',
            # The OS-level TCP connect() timeout (ETIMEDOUT) — no response at all, as opposed to the
            # immediate rejection of "Connection refused". Observed against a private RDS endpoint
            # PostHog can't route to.
            'could not connect to server "some_server"\nDETAIL:  connection to server at "10.0.5.177", port 5432 failed: Connection timed out\n\tIs the server running on that host and accepting TCP/IP connections?',
            'could not translate host name "bad-hostname.example.com" to address: Name or service not known',
            'FATAL:  password authentication failed for user "myuser"',
            'FATAL: no such database "nonexistent_db"',
            # A connection pooler (e.g. PgBouncer) rejects a username it doesn't recognize.
            # Distinct from "password authentication failed for user", which means the username
            # exists but the password is wrong.
            'connection failed: connection to server at "10.0.0.1", port 6543 failed: FATAL:  no such user',
            "Name or service not known",
            "OperationalError: [Errno -5] No address associated with hostname",
            "BaseSSHTunnelForwarderError: Could not establish session to SSH gateway",
            # Newer Supabase/Supavisor pooler wording for a missing tenant/user. The older
            # "Tenant or user not found connection to server" / "FATAL: Tenant or user not found"
            # patterns don't substring-match this, so it needs its own key.
            'connection failed: connection to server at "52.45.94.125", port 6543 failed: FATAL:  (ENOTFOUND) tenant/user postgres.hksbxxtlcfeyyalgveif not found',
            "ProtocolViolation: server login has been failing, cached error: connect timeout (server_login_retry)",
            "server login has been failing, cached error: connection refused (server_login_retry)",
            # AWS RDS Proxy rejects bad credentials with its own wording (validated against Secrets
            # Manager), not PostgreSQL's "password authentication failed for user". Newlines are
            # normalized to spaces upstream, so the real message arrives as the doubled single line.
            'connection failed: connection to server at "127.0.0.1", port 35425 failed: FATAL:  The password that was provided for the role postgres is wrong. connection to server at "127.0.0.1", port 35425 failed: FATAL:  This RDS Proxy requires TLS connections',
            # A read replica started with `hot_standby = off` refuses every connection (SQLSTATE 57P03).
            # Newlines are normalized to spaces upstream, so the FATAL/DETAIL pair arrives on one line.
            # Permanent until the replica's config changes or it's promoted — must not keep retrying.
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  the database system is not accepting connections DETAIL:  Hot standby mode is disabled.',
            # A custom app.* session GUC the connecting role doesn't set (SQLSTATE 42704), read by a
            # customer RLS policy, view, or pooler. Permanent until the customer changes it — must not
            # keep retrying. Parameter name is invented, not a real customer value.
            'unrecognized configuration parameter "app.current_tenant"',
            # A database proxy (e.g. Prisma Accelerate) refuses the connection because the account
            # hit a plan limit. Account-level state only the customer can lift, so retrying re-hits
            # the same refusal — must not keep retrying. Host/port are invented, not a real value.
            'connection failed: connection to server at "db.example.com", port 5432 failed: Your account has restrictions: planLimitReached. Please contact your provider to resolve account restrictions.',
            # The target database has datallowconn off, or a managed provider paused/suspended it
            # (SQLSTATE 57P03). Permanent until the customer restores it, so it must not keep retrying.
            # Distinct from the transient "not yet accepting connections" startup refusal above (which
            # reads "not yet", not "not currently"). Host/db are invented, not a real value.
            'connection failed: connection to server at "db.example.com", port 5432 failed: FATAL:  database "postgres" is not currently accepting connections',
            # A serverless provider refuses every connect while the branch is hibernated, until the
            # customer reactivates it. Host and IP are invented, not real values.
            'connection failed: connection to server at "203.0.113.7", port 5432 failed: FATAL:  branch is hibernated, reactivate it to continue',
            # The "Certificate authority" field holds a value that isn't a parseable PEM certificate,
            # so libpq can't load the file `tls_files` wrote for it. Permanent until the customer
            # fixes the field. Host and temp path are invented, not real values.
            'connection failed: connection to server at "203.0.113.7", port 5432 failed: could not read root certificate file "/tmp/source-tls-xxxxxxxx/ca.crt": no certificate or crl found',
            # Supavisor's auth_query finds no such role. Repeated misses trip its credential-fetch
            # circuit breaker, so the first address can report that block while a later one still
            # names the missing user. Hosts and IPs are invented, not real values.
            'connection failed: connection to server at "203.0.113.20", port 5432 failed: FATAL:  '
            "(ECIRCUITBREAKER) failed to retrieve database credentials after multiple attempts, new "
            "connections are temporarily blocked\n"
            "Multiple connection attempts failed. All failures were:\n"
            "- host: 'pooler.example.com', port: '5432', hostaddr: '203.0.113.21': connection failed: "
            'connection to server at "203.0.113.21", port 5432 failed: FATAL:  (EAUTHQUERY) user not '
            "found in the database",
            'connection failed: connection to server at "203.0.113.20", port 5432 failed: FATAL:  (EAUTHQUERY) unsupported or invalid secret format',
            str(psycopg.errors.ProtocolViolation(BINARY_RESULT_ERROR)),
        ],
    )
    def test_permanent_connection_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Permanent error should be non-retryable: {error_msg}"

    def test_unrecognized_session_parameter_surfaces_actionable_message(self, source):
        # A missing custom app.* session setting must stop retrying and explain the pooler/RLS/view
        # source, rather than storing the raw driver text. Mirror the finalizer's first-match
        # selection so a future reorder that shadows it with an earlier None-valued key is caught.
        error_msg = 'unrecognized configuration parameter "app.current_tenant"'
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, "unrecognized session parameter must be classified non-retryable"
        assert matches[0] is not None, "unrecognized session parameter must surface an actionable message"
        assert "session setting" in matches[0].lower()

    def test_missing_relation_surfaces_actionable_message(self, source):
        # A dropped/renamed table or column stays non-retryable, but must surface an actionable
        # message rather than the raw psycopg text (which echoes the relation name and SQL fragment).
        # Mirror the finalizer's first-match selection so a reorder that shadows it with an earlier
        # None-valued key, or a revert of this bucket back to None, is caught. The relation name is
        # invented, not a real customer value.
        error_msg = (
            'relation "public.orders" does not exist LINE 1: DECLARE _cur CURSOR FOR SELECT * FROM "public"."orders"'
        )
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, "a dropped relation must be classified non-retryable"
        assert matches[0] is not None, "a dropped relation must surface an actionable message, not raw driver text"
        assert "no longer exists" in matches[0].lower()

    def test_hibernated_branch_wins_over_a_generic_refusal_for_another_address(self, source):
        # Host and IPs are invented, not real values.
        error_msg = (
            'connection failed: connection to server at "203.0.113.7", port 5432 failed: Connection refused '
            'Multiple connection attempts failed. All failures were: - host: "db.example.com", port: "5432", '
            'hostaddr: "203.0.113.8": connection failed: connection to server at "203.0.113.8", port 5432 '
            "failed: FATAL:  branch is hibernated, reactivate it to continue"
        )
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches and matches[0] is not None
        assert "reactivate the branch" in matches[0].lower()

    @pytest.mark.parametrize(
        "error_msg",
        [
            'connection failed: connection to server at "db.example.com", port 5432 failed: FATAL:  database "postgres" is not currently accepting connections',
            # A role without the LOGIN privilege.
            'connection failed: connection to server at "db.example.com", port 5432 failed: FATAL:  role "example_user" is not permitted to log in',
        ],
    )
    def test_connection_refusal_surfaces_actionable_message(self, source, error_msg):
        # A paused/disallowed database or a role that can't log in must stop retrying and tell the
        # customer what to fix, rather than storing the raw driver text (which echoes the host, IP,
        # and database or role name). Mirror the finalizer's first-match selection so a future
        # reorder that shadows it with an earlier None-valued key is caught. Hosts, databases and
        # roles are invented, not real values.
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, "a connection refusal must be classified non-retryable"
        assert matches[0] is not None, "a connection refusal must surface an actionable message"
        assert "re-enable the sync" in matches[0].lower()
        assert "db.example.com" not in matches[0]

    def test_ssh_gateway_session_failure_tells_the_customer_to_re_enable(self, source):
        # This entry is non-retryable, so matching it switches the schema off. Without the
        # re-enable step the customer fixes the bastion and the sync stays silently stopped.
        # Mirror the finalizer's first-match selection so a reorder that shadows it with an
        # earlier None-valued key is caught.
        error_msg = "BaseSSHTunnelForwarderError: Could not establish session to SSH gateway"
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, "an unreachable SSH gateway must be classified non-retryable"
        assert matches[0] is not None, "an unreachable SSH gateway must surface an actionable message"
        assert "re-enable the sync" in matches[0].lower()

    def test_ssh_forward_failure_stays_retryable_and_explains_once_exhausted(self, source):
        # Unlike the gateway-session error above, what sits behind this channel is the customer's
        # database, which can have a brief, self-recovering outage the same as a direct connection
        # can. `_connected_ssh_tunnel`'s own ~14 second retry only rules out the shortest blips, so
        # this must stay retryable rather than disable an otherwise healthy sync, and still explain
        # itself once the activity's own retries are spent.
        error_msg = "HandlerSSHTunnelForwarderError: An error occurred while opening tunnels."
        assert error_message_matches(error_msg, source.get_retryable_errors())
        assert not error_message_matches(error_msg, source.get_non_retryable_errors().keys())

        message = next(
            (
                friendly
                for pattern, friendly in source.get_retry_exhausted_errors().items()
                if error_message_matches(error_msg, [pattern])
            ),
            None,
        )
        assert message is not None, "a failed SSH port forward must surface an actionable message once exhausted"
        assert "still enabled" in message.lower()

    @pytest.mark.parametrize(
        ("error_msg", "reason_code", "expected_word"),
        [
            (
                "Your account has restrictions: planLimitReached. Please contact your provider to resolve account restrictions.",
                "planLimitReached",
                "plan",
            ),
            # The billing reason code, carrying the libpq connect prefix the proxy's refusal arrives
            # with. Host and port are invented, not real values.
            (
                'connection failed: connection to server at "203.0.113.7", port 5432 failed: Failed to identify your database: Your account has restrictions: unpaidPlanInvoice. Please contact your provider to resolve account restrictions.',
                "unpaidPlanInvoice",
                "invoice",
            ),
            # A reason code we don't recognise yet must still stop retrying and say who to contact.
            ("Your account has restrictions: someFutureReason.", "someFutureReason", "restricted"),
        ],
    )
    def test_account_restriction_surfaces_actionable_message(self, source, error_msg, reason_code, expected_word):
        # A proxy account-restriction refusal must stop retrying and explain how to lift the
        # restriction, rather than storing the raw provider text (which libpq prefixes with the
        # customer's host and port). Mirror the finalizer's first-match selection so a reorder that
        # shadows a specific reason code with the catch-all is caught.
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, f"an account restriction must be classified non-retryable: {error_msg}"
        assert matches[0] is not None, (
            "an account restriction must surface an actionable message, not raw provider text"
        )
        assert expected_word in matches[0].lower()
        assert reason_code not in matches[0], "the provider's reason code must stay out of the customer-facing message"
        assert "203.0.113.7" not in matches[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            'could not translate host name "bad-hostname.example.com" to address: Name or service not known',
            "[Errno -2] Name or service not known",
            "OperationalError: [Errno -5] No address associated with hostname",
        ],
    )
    def test_dns_resolution_failure_surfaces_actionable_message(self, source, error_msg):
        # A host that doesn't resolve is non-retryable, but must explain that the host can't be
        # resolved rather than store the bare getaddrinfo/libpq text. Mirror the finalizer's
        # first-match selection so a reorder that shadows it with an earlier None key is caught.
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, f"DNS resolution failure must be classified non-retryable: {error_msg}"
        assert matches[0] is not None, "DNS resolution failure must surface an actionable message, not raw driver text"
        assert "resolve" in matches[0].lower()

    @pytest.mark.parametrize(
        "error_msg",
        [
            # ENETUNREACH — a resolved-but-unroutable host (IPv6-only, or a firewall dropping our
            # IPs). Host/IP and port are invented, not real customer values.
            'connection is bad: connection to server at "2600:1f18::1", port 5432 failed: Network is unreachable',
            # EHOSTUNREACH — the routing sibling; libpq may append the "Is the server running..." hint.
            'connection failed: connection to server at "203.0.113.7", port 5432 failed: No route to host',
        ],
    )
    def test_unreachable_host_surfaces_actionable_message(self, source, error_msg):
        # A resolved-but-unroutable host stays non-retryable, but the sync path must surface the same
        # IPv4/firewall guidance the validate path gives rather than the raw driver text (which
        # echoes the customer's host/IP into latest_error). Mirror the finalizer's first-match
        # selection so a reorder that shadows it with an earlier None key, or a revert back to None,
        # is caught.
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches, f"an unreachable host must be classified non-retryable: {error_msg}"
        assert matches[0] is not None, "an unreachable host must surface an actionable message, not raw driver text"
        assert "IPv4" in matches[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            'OperationalError: connection failed: connection to server at "db.example.com", port 5432 failed: server closed the connection unexpectedly',
            'OperationalError: connection failed: connection to server at "db.example.com", port 5432 failed: SSL connection has been closed unexpectedly',
            # A single hot-standby recovery conflict on a connection `get_rows` didn't classify as a
            # read replica (e.g. a pooled/multi-node reader endpoint that routed the probe and the
            # read to different backends), so its in-process offset/keyset fallback never ran and the
            # raw driver message reaches here instead. It's the same self-recovering condition the
            # in-process fallback already retries elsewhere, unlike the "kept canceling reads..."/"no
            # key that can resume..." exhausted-retry aborts below, which stay non-retryable.
            "canceling statement due to conflict with recovery\nDETAIL:  User query might have needed to see row versions that must be removed.",
            # Not our own client-side deadline (that path always converts to
            # ClientDeadlineExceededError first) — either our watchdog's cancel request landed on a
            # later statement after its own one already finished, or an external cancel (a pooler
            # recycling the connection, an admin cancel) hit the query. Neither is a verdict on this
            # query, so a fresh connection on retry recovers.
            "canceling statement due to user request",
            # CockroachDB's serialization-conflict wrapper (its Postgres-compatible wire protocol
            # means customers configure it as a plain Postgres source). CockroachDB expects the
            # whole transaction to be retried on conflict, which the whole-activity Temporal retry
            # already does, so it's self-recovering like the other entries here. Timestamps and txn
            # ids are invented; CockroachDB embeds both in every message of this class.
            "restart transaction: TransactionRetryWithProtoRefreshError: ReadWithinUncertaintyIntervalError: "
            "read at time 100.000000000,0 encountered previous write with future timestamp 100.000000000,1: "
            '"sql txn" meta={id=00000000}',
            # A proxy/pooler's own brief service outage at connect time, with no lifecycle or
            # capacity wording. Self-recovering once the outage clears, so it must stay classified
            # retryable like the other connect-time refusals above. IP is invented, not a real
            # customer value.
            'OperationalError: connection failed: connection to server at "203.0.113.7", port 5432 failed: FATAL:  service temporarily unavailable',
            # A TCP reset while the setup connection opens. The connect retry gives up only when the
            # reset recurs on every attempt, so the whole-activity retry takes it from there.
            'OperationalError: connection failed: connection to server at "203.0.113.7", port 5432 failed: Connection reset by peer',
        ],
    )
    def test_exhausted_connection_drops_are_classified_retryable(self, source, error_msg):
        # These transient drops are retried in-process, then re-raised once that budget is exhausted.
        # If they drop out of get_retryable_errors, _handle_import_error logs the self-recovering
        # failure as a tracked exception again instead of a warning. They must also stay out of
        # get_non_retryable_errors so the sync keeps retrying rather than being disabled.
        assert error_message_matches(error_msg, source.get_retryable_errors())
        assert not error_message_matches(error_msg, source.get_non_retryable_errors().keys())

    @pytest.mark.parametrize(
        "error_msg,expected_phrase",
        [
            (
                'OperationalError: connection failed: connection to server at "db.example.com" (10.0.0.1), port 5432 failed: server closed the connection unexpectedly',
                "closing",
            ),
            (
                'OperationalError: connection failed: connection to server at "db.example.com" (10.0.0.1), port 5432 failed: FATAL: the database system is starting up',
                "accepting connections",
            ),
            (
                'OperationalError: connection failed: connection to server at "db.example.com" (10.0.0.1), port 5432 failed: FATAL: sorry, too many clients already',
                "connection slots",
            ),
            (
                "canceling statement due to user request",
                "canceled",
            ),
            (
                "ConnectionTimeout: connection timeout expired",
                "timed out",
            ),
            (
                'OperationalError: connection failed: connection to server at "db.example.com" (10.0.0.1), port 5432 failed: '
                "FATAL:  (ECIRCUITBREAKER) too many authentication failures, new connections are temporarily blocked",
                "blocked new connections",
            ),
            (
                "restart transaction: TransactionRetryWithProtoRefreshError: ReadWithinUncertaintyIntervalError: "
                "read at time 100.000000000,0",
                "serialization conflict",
            ),
            (
                'OperationalError: connection failed: connection to server at "203.0.113.7", port 5432 failed: FATAL:  service temporarily unavailable',
                "temporarily unavailable",
            ),
            (
                "canceling statement due to lock timeout",
                "lock timeout",
            ),
            (
                'OperationalError: connection failed: connection to server at "db.example.com" (10.0.0.1), port 5432 failed: '
                "FATAL:  No database with this UUID: 00000000-0000-4000-8000-000000000000",
                "couldn't find the database",
            ),
        ],
    )
    def test_exhausted_retries_replace_raw_driver_text(self, source, error_msg, expected_phrase):
        # Once Temporal's retries run out these land on the job as-is, so without a mapping the
        # customer reads libpq's host and IP and gets no next action. Mirror the finalizer's
        # first-match selection over get_retry_exhausted_errors.
        message = next(
            (
                friendly
                for pattern, friendly in source.get_retry_exhausted_errors().items()
                if error_message_matches(error_msg, [pattern])
            ),
            None,
        )
        assert message is not None, f"Exhausted retryable error must surface a message: {error_msg}"
        assert expected_phrase in message.lower()
        assert "db.example.com" not in message and "10.0.0.1" not in message and "203.0.113.7" not in message

    def test_every_retryable_error_has_an_exhaustion_message(self, source):
        # A transient substring added to postgres.py flows into get_retryable_errors automatically,
        # so one missing here would silently fall back to storing the raw driver text.
        assert source.get_retryable_errors() == set(source.get_retry_exhausted_errors().keys())

    @pytest.mark.parametrize(
        "error_msg",
        [
            f"{HOST_RESOLUTION_TIMEOUT_ERROR} after 15.0s",
            TEMPORARY_HOST_RESOLUTION_ERROR,
        ],
    )
    def test_resolver_failures_before_the_connect_are_classified_retryable(self, source, error_msg):
        # The bounded lookup in front of every connect raises these when the resolver stalls or
        # answers "try again". Neither is a verdict on the host, so a fresh attempt recovers. Without
        # the classification, `_handle_import_error` reports a self-recovering failure on every one
        # of the activity's retries. They must stay out of get_non_retryable_errors too, which is
        # checked first and would disable the schema.
        assert error_message_matches(error_msg, source.get_retryable_errors())
        assert not error_message_matches(error_msg, source.get_non_retryable_errors().keys())

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) when require_ssl=False
            # leaves the OperationalError unwrapped. The host/port are volatile; the alert text is stable.
            'connection failed: connection to server at "37.16.27.102", port 6432 failed: SSL error: tlsv1 alert no application protocol',
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: SSL error: tlsv1 alert no application protocol',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'OperationalError: connection failed: connection to server at "37.16.27.102", port 6432 failed: SSL error: tlsv1 alert no application protocol',
        ],
    )
    def test_tls_no_application_protocol_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"TLS ALPN rejection error should be non-retryable: {error_msg}"

    def test_invalid_ssh_tunnel_auth_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "SSHTunnel auth is not valid"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Invalid SSH tunnel auth error should surface an actionable message"
        assert "SSH authentication details" in friendly[0]

    def test_tls_no_application_protocol_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "37.16.27.102", port 6432 failed: '
            "SSL error: tlsv1 alert no application protocol"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "TLS ALPN rejection error should surface an actionable message"
        assert "host and port" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)). The host/IP, port,
            # and trailing response byte are volatile; the negotiation text is stable.
            'connection failed: connection to server at "66.33.22.254", port 41667 failed: received invalid response to SSL negotiation: I',
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: received invalid response to SSL negotiation: H',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'OperationalError: connection failed: connection to server at "66.33.22.254", port 41667 failed: received invalid response to SSL negotiation: I',
        ],
    )
    def test_invalid_ssl_negotiation_response_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Invalid SSL-negotiation response should be non-retryable: {error_msg}"

    def test_invalid_ssl_negotiation_response_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "66.33.22.254", port 41667 failed: '
            "received invalid response to SSL negotiation: I"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Invalid SSL-negotiation response should surface an actionable message"
        assert "host and port" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)). libpq concatenates
            # the SSL and no-encryption attempts into one message when sslmode=prefer retries after the
            # SSL attempt is rejected; the host/user/database are volatile, the pg_hba.conf phrase is
            # stable.
            'connection failed: connection to server at "127.0.0.1", port 36079 failed: FATAL:  no '
            'pg_hba.conf entry for host "172.31.4.66", user "postgres", database "peak_staging_db", '
            'SSL encryption\nconnection to server at "127.0.0.1", port 36079 failed: FATAL:  no '
            'pg_hba.conf entry for host "172.31.4.66", user "postgres", database "peak_staging_db", '
            "no encryption",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'OperationalError: connection failed: connection to server at "10.0.0.5", port 5432 failed: '
            'FATAL:  no pg_hba.conf entry for host "10.0.0.5", user "postgres", database "app", no encryption',
        ],
    )
    def test_no_pg_hba_conf_entry_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Missing pg_hba.conf entry error should be non-retryable: {error_msg}"

    def test_no_pg_hba_conf_entry_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "127.0.0.1", port 36079 failed: FATAL:  no '
            'pg_hba.conf entry for host "172.31.4.66", user "postgres", database "peak_staging_db", '
            "no encryption"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Missing pg_hba.conf entry error should surface an actionable message"
        assert "pg_hba.conf" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message: a pg_hba.conf line matches the host/user/database but its auth
            # method is "reject", the explicit-rule sibling of "no pg_hba.conf entry for host" above.
            # libpq concatenates the SSL and no-encryption attempts when sslmode=prefer retries after
            # the SSL attempt is rejected; the host/user/database are volatile, the phrase is stable.
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  '
            'pg_hba.conf rejects connection for host "10.9.8.7", user "reporting_ro", database '
            '"analytics", SSL encryption\nconnection to server at "203.0.113.10", port 5432 failed: '
            'FATAL:  pg_hba.conf rejects connection for host "10.9.8.7", user "reporting_ro", '
            'database "analytics", no encryption',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'OperationalError: connection failed: connection to server at "10.0.0.5", port 5432 '
            'failed: FATAL:  pg_hba.conf rejects connection for host "10.0.0.5", user "postgres", '
            'database "app", no encryption',
        ],
    )
    def test_pg_hba_conf_rejects_connection_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Explicit pg_hba.conf rejection should be non-retryable: {error_msg}"

    def test_pg_hba_conf_rejects_connection_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  '
            'pg_hba.conf rejects connection for host "10.9.8.7", user "reporting_ro", database '
            '"analytics", no encryption'
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Explicit pg_hba.conf rejection should surface an actionable message"
        assert "pg_hba.conf" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg,expected_fragment",
        [
            # Neon suspends compute when the plan's compute-time quota is exhausted; the handshake
            # fails with this provider message. The host/IP and port are volatile and excluded.
            (
                'connection failed: connection to server at "44.198.216.75", port 5432 failed: ERROR:  Your account or project has exceeded the compute time quota. Upgrade your plan to increase limits.',
                "compute-time quota",
            ),
            (
                "OperationalError: Your account or project has exceeded the compute time quota. Upgrade your plan to increase limits.",
                "compute-time quota",
            ),
            # The same provider family blocks the handshake once the project's data-transfer
            # allowance is spent, so it needs the same classification as the compute-time quota.
            (
                'connection failed: connection to server at "203.0.113.10", port 5432 failed: ERROR:  Your project has exceeded the data transfer quota. Upgrade your plan to increase limits.',
                "data transfer quota",
            ),
            (
                "OperationalError: Your project has exceeded the data transfer quota. Upgrade your plan to increase limits.",
                "data transfer quota",
            ),
            # Some refusals from the same family name no quota at all, so only the sentence they
            # all end with is left to classify them by.
            (
                'connection failed: connection to server at "203.0.113.10", port 5432 failed: ERROR:  Your account or project has exceeded the quota. Upgrade your plan to increase limits.',
                "a plan quota",
            ),
            (
                "OperationalError: Your account or project has exceeded the quota. Upgrade your plan to increase limits.",
                "a plan quota",
            ),
        ],
    )
    def test_exceeded_provider_quota_is_non_retryable_with_friendly_message(self, source, error_msg, expected_fragment):
        non_retryable = source.get_non_retryable_errors()
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, f"Exceeded provider quota error should surface an actionable message: {error_msg}"
        assert expected_fragment in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A Neon-style proxy refuses the connection because the compute endpoint has been
            # disabled (distinct from the quota entries above, which describe a still-enabled
            # database). Host/IP and port are volatile and excluded from the match.
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: ERROR:  '
            "The endpoint has been disabled. Enable it using the API and retry.",
            "OperationalError: The endpoint has been disabled. Enable it using the API and retry.",
        ],
    )
    def test_endpoint_disabled_is_non_retryable_with_friendly_message(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, f"Disabled-endpoint error should surface an actionable message: {error_msg}"
        assert "endpoint" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)). The leading
            # "pg_readonly:" prefix and trailing docs URL are volatile; "cluster is read-only" is stable.
            "pg_readonly: invalid statement because cluster is read-only. See planetscale.com/docs/postgres/troubleshooting/readonly",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "InternalError_: pg_readonly: invalid statement because cluster is read-only. See planetscale.com/docs/postgres/troubleshooting/readonly",
        ],
    )
    def test_read_only_cluster_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Read-only cluster error should be non-retryable: {error_msg}"

    def test_read_only_cluster_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "pg_readonly: invalid statement because cluster is read-only. See planetscale.com/docs/postgres/troubleshooting/readonly"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Read-only cluster error should surface an actionable message"
        assert "read-only mode" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)). The request size
            # and memory-context name are volatile; the "out of memory" text is stable.
            'out of memory DETAIL:  Failed on request of size 12 in memory context "MessageContext".',
            'out of memory DETAIL:  Failed on request of size 32816 in memory context "get_actual_variable_range workspace".',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'OutOfMemory: out of memory DETAIL:  Failed on request of size 32816 in memory context "MessageContext".',
        ],
    )
    def test_server_out_of_memory_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Server out-of-memory error should be non-retryable: {error_msg}"

    def test_server_out_of_memory_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'out of memory DETAIL:  Failed on request of size 12 in memory context "MessageContext".'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Server out-of-memory error should surface an actionable message"
        assert "ran out of memory" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)). The request size
            # is volatile; the "invalid memory alloc request size" text is stable.
            "invalid memory alloc request size 18446744073709551613",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "InternalError_: invalid memory alloc request size 18446744073709551613",
        ],
    )
    def test_invalid_memory_alloc_request_size_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Invalid memory alloc request size error should be non-retryable: {error_msg}"

    def test_invalid_memory_alloc_request_size_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "invalid memory alloc request size 18446744073709551613"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Invalid memory alloc request size error should surface an actionable message"
        assert "corrupted" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg messages (what the activity-level check sees via str(e)). The chunk and
            # block numbers and the relation names are volatile.
            "missing chunk number 0 for toast value 90210 in pg_toast_16384",
            'index "orders_pkey" contains unexpected zero page at block 42',
            'could not read block 7 in file "base/16384/16385": read only 0 of 8192 bytes',
            # The server couldn't open the relation file at all (IoError, SQLSTATE 58030) rather than
            # failing to read a block from one already open.
            'could not open file "base/16384/1259": Input/output error',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "InternalError_: missing chunk number 0 for toast value 90210 in pg_toast_16384",
        ],
    )
    def test_damaged_source_page_is_non_retryable(self, source, error_msg):
        # The sibling wordings of the allocation-size failure above name the page rather than the
        # row length, so none of them match that key and each would otherwise retry to exhaustion.
        non_retryable = source.get_non_retryable_errors()
        assert error_message_matches(error_msg, non_retryable.keys()), (
            f"Damaged source page should be non-retryable: {error_msg}"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Damaged source page should surface an actionable message"
        assert "damaged data on disk" in friendly[0]

    def test_file_descriptor_exhaustion_on_open_is_retryable(self, source):
        # Same "could not open file" prefix as the damaged-page case above, but a different errno
        # reason: file-descriptor exhaustion clears once load on the source drops, unlike the
        # physical "Input/output error" case, so it must not be classified as permanent corruption.
        error_msg = 'could not open file "base/16384/1259": Too many open files'
        non_retryable = source.get_non_retryable_errors()
        assert not error_message_matches(error_msg, non_retryable.keys()), (
            f"Transient file-descriptor exhaustion should be retryable: {error_msg}"
        )

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)). The library path
            # (which embeds the server's build/version) is volatile.
            'could not load library "/rdsdbbin_1/aurora-16.11.16.11.2.1042.0/lib/postgresql/postgis-3.so": '
            "libgeos_c.so.1: cannot open shared object file: No such file or directory",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'UndefinedFile: could not load library "/usr/lib/postgresql/16/lib/postgis-3.so": '
            "libgeos_c.so.1: cannot open shared object file: No such file or directory",
        ],
    )
    def test_missing_extension_library_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert error_message_matches(error_msg, non_retryable.keys()), (
            f"Missing extension native library should be non-retryable: {error_msg}"
        )

    def test_missing_extension_library_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'could not load library "/rdsdbbin_1/aurora-16.11.16.11.2.1042.0/lib/postgresql/postgis-3.so": '
            "libgeos_c.so.1: cannot open shared object file: No such file or directory"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Missing extension native library error should surface an actionable message"
        assert "OS-level dependencies" in friendly[0]

    def test_extension_library_fd_exhaustion_on_dlopen_is_retryable(self, source):
        # Same "cannot open shared object file" prefix as the missing-library case above, but a
        # different errno reason: dlopen() reports this for EMFILE/ENFILE too, and file-descriptor
        # exhaustion clears once load on the source drops, unlike a genuinely absent library.
        error_msg = 'could not load library "/usr/lib/postgresql/16/lib/postgis-3.so": cannot open shared object file: Too many open files'
        non_retryable = source.get_non_retryable_errors()
        assert not error_message_matches(error_msg, non_retryable.keys()), (
            f"Transient file-descriptor exhaustion on dlopen should be retryable: {error_msg}"
        )

    @pytest.mark.parametrize(
        "error_msg",
        [
            'connection failed: connection to server at "127.0.0.1", port 35425 failed: FATAL:  The password that was provided for the role postgres is wrong.',
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  The password that was provided for the role posthog_readonly is wrong.',
        ],
    )
    def test_rds_proxy_wrong_password_is_non_retryable(self, source, error_msg):
        # RDS Proxy's wrong-credentials wording isn't covered by the PostgreSQL "password
        # authentication failed for user" key, so confirm the dedicated role-password key is what
        # recognises it, independent of the volatile role name.
        non_retryable = source.get_non_retryable_errors()
        assert "The password that was provided for the role" in non_retryable
        assert "password authentication failed for user" not in error_msg
        assert any(pattern in error_msg for pattern in non_retryable.keys())

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Supabase's Supavisor transaction pooler (port 6543) rejects bad credentials with
            # "FATAL: SASL authentication failed" rather than PostgreSQL's "password authentication
            # failed for user". When `options` is rejected first, this is the message that propagates
            # via str(e) (the options error is only the chained context). Host/port are volatile.
            'connection failed: connection to server at "52.57.91.216", port 6543 failed: FATAL:  SASL authentication failed connection to server at "52.57.91.216", port 6543 failed: FATAL:  SASL authentication failed',
            'OperationalError: connection failed: connection to server at "10.0.0.1", port 6543 failed: FATAL:  SASL authentication failed',
        ],
    )
    def test_sasl_authentication_failed_is_non_retryable(self, source, error_msg):
        # The PostgreSQL "password authentication failed for user" key doesn't substring-match the
        # pooler's SASL wording, so confirm the dedicated key recognises it independent of host/port.
        non_retryable = source.get_non_retryable_errors()
        assert "SASL authentication failed" in non_retryable
        assert "password authentication failed for user" not in error_msg
        assert any(pattern in error_msg for pattern in non_retryable.keys())

    def test_sasl_authentication_failed_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "52.57.91.216", port 6543 failed: '
            "FATAL:  SASL authentication failed"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "SASL authentication failure should surface an actionable message"
        assert "credentials" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Postgres configured with `pam` auth in pg_hba.conf rejects bad credentials with this
            # wording instead of "password authentication failed for user". Host/port are volatile.
            'connection failed: connection to server at "98.87.250.60", port 5432 failed: FATAL:  PAM authentication failed for user "postgres"',
            'OperationalError: connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  PAM authentication failed for user "myuser"',
        ],
    )
    def test_pam_authentication_failed_is_non_retryable(self, source, error_msg):
        # The PostgreSQL "password authentication failed for user" key doesn't substring-match the
        # PAM wording, so confirm the dedicated key recognises it independent of host/port.
        non_retryable = source.get_non_retryable_errors()
        assert "PAM authentication failed" in non_retryable
        assert "password authentication failed for user" not in error_msg
        assert any(pattern in error_msg for pattern in non_retryable.keys())

    def test_pam_authentication_failed_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "98.87.250.60", port 5432 failed: '
            'FATAL:  PAM authentication failed for user "postgres"'
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "PAM authentication failure should surface an actionable message"
        assert "credentials" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # libpq concatenates both attempts when sslmode=prefer falls back after the SSL attempt
            # is rejected on channel binding. Host/port are volatile.
            'connection failed: connection to server at "35.1.2.3", port 5432 failed: FATAL:  SCRAM channel binding check failed\nconnection to server at "35.1.2.3", port 5432 failed: FATAL:  SSL/TLS required',
            'OperationalError: connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  SCRAM channel binding check failed',
        ],
    )
    def test_scram_channel_binding_check_failed_is_non_retryable(self, source, error_msg):
        # A channel-binding mismatch is a property of the network path (a pooler/proxy
        # re-terminating TLS), not a transient blip, so confirm the dedicated key recognises it.
        non_retryable = source.get_non_retryable_errors()
        assert "SCRAM channel binding check failed" in non_retryable
        assert any(pattern in error_msg for pattern in non_retryable.keys())

    def test_scram_channel_binding_check_failed_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "35.1.2.3", port 5432 failed: '
            "FATAL:  SCRAM channel binding check failed"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Channel-binding failure should surface an actionable message"
        assert "channel-binding" in friendly[0]

    def test_circuit_breaker_with_a_rejected_password_still_stops_the_sync(self, source):
        # The block itself stays retryable, but a rejected password reported on another address
        # must still stop the sync and point the customer at the credentials.
        error_msg = (
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
            "FATAL:  (ECIRCUITBREAKER) too many authentication failures, new connections are "
            "temporarily blocked\nMultiple connection attempts failed. All failures were:\n"
            "- host: 'db.example.com', port: '5432', hostaddr: '10.0.0.2': connection failed: "
            'FATAL:  password authentication failed for user "postgres"'
        )
        matches = [
            friendly
            for pattern, friendly in source.get_non_retryable_errors().items()
            if error_message_matches(error_msg, [pattern])
        ]
        assert matches and matches[0] is not None
        assert "password" in matches[0].lower()

    def test_supavisor_enotfound_tenant_user_uses_new_key(self, source):
        # The older tenant/user patterns don't cover the newer "(ENOTFOUND) tenant/user" wording,
        # so confirm it's specifically the new key that recognises this message.
        error_msg = (
            'connection failed: connection to server at "52.45.94.125", port 6543 failed: '
            "FATAL:  (ENOTFOUND) tenant/user postgres.hksbxxtlcfeyyalgveif not found"
        )
        non_retryable = source.get_non_retryable_errors()
        assert "(ENOTFOUND) tenant/user" in non_retryable
        assert "Tenant or user not found connection to server" not in error_msg
        assert "FATAL: Tenant or user not found" not in error_msg
        assert any(pattern in error_msg for pattern in non_retryable.keys())

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Supabase Supavisor pooler wording when the tenant/user is gone (project paused/deleted
            # or pooler username changed). The id between "tenant/user" and "not found" is volatile.
            'connection failed: connection to server at "13.238.183.126", port 5432 failed: FATAL:  (ENOTFOUND) tenant/user readonly_user.yvpaylojqoditoupicws not found',
            'connection failed: connection to server at "44.216.29.125", port 6543 failed: FATAL:  (ENOTFOUND) tenant/user postgres.xysbwpayipjbkimdauqr not found',
            # The real production message repeats the line (newlines are normalized to spaces upstream).
            'connection failed: connection to server at "13.200.110.68", port 6543 failed: FATAL:  (ENOTFOUND) tenant/user postgres.yszohtdqidnoqckysyff not found connection to server at "13.200.110.68", port 6543 failed: FATAL:  (ENOTFOUND) tenant/user postgres.yszohtdqidnoqckysyff not found',
        ],
    )
    def test_missing_pooler_tenant_or_user_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Missing pooler tenant/user error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Supavisor's Erlang resolver can't find a DNS record for its upstream backend — the
            # stable signal that the underlying project is paused or deleted. Distinct from the
            # sibling ":etimedout"/":econnrefused" tuples, which are transient and stay retryable.
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  Failed to connect to database: {:error, :nxdomain}',
            'connection failed: connection to server at "203.0.113.20", port 6543 failed: FATAL:  Failed to connect to database: {:error, :nxdomain}',
        ],
    )
    def test_supavisor_nxdomain_pooler_dns_failure_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Supavisor nxdomain pooler DNS failure should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Supavisor reports ENETUNREACH (no route to the upstream backend's network) with its
            # erlang-tuple wording, which never contains libpq's "Network is unreachable". Distinct
            # from the sibling ":etimedout"/":econnrefused" tuples, which are transient and retryable.
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  Failed to connect to database: {:error, :enetunreach}',
            'connection failed: connection to server at "203.0.113.20", port 6543 failed: FATAL:  Failed to connect to database: {:error, :enetunreach}',
        ],
    )
    def test_supavisor_enetunreach_pooler_routing_failure_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, f"Supavisor enetunreach routing failure should surface an actionable message: {error_msg}"
        assert "IPv4" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Supabase Supavisor rejects a connection with no tenant identifier when the pooler
            # username omits the project ref. The host/IP and port are volatile; the message is stable.
            'connection failed: connection to server at "54.255.219.82", port 5432 failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required)',
            # The real production message repeats the line (newlines are normalized to spaces upstream).
            'connection failed: connection to server at "52.74.252.201", port 5432 failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required) connection to server at "52.74.252.201", port 5432 failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required)',
        ],
    )
    def test_missing_pooler_tenant_identifier_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Missing pooler tenant identifier error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Supabase Supavisor rejects a connection with no tenant identifier when the pooler
            # username omits the project ref. The host/IP and port are volatile; the message is stable.
            'connection failed: connection to server at "54.255.219.82", port 5432 failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required)',
            # The real production message repeats the line (newlines are normalized to spaces upstream).
            'connection failed: connection to server at "52.74.252.201", port 5432 failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required) connection to server at "52.74.252.201", port 5432 failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required)',
        ],
    )
    def test_missing_pooler_tenant_identifier_returns_friendly_message(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Missing pooler tenant identifier error should surface an actionable message"
        assert "project ref" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Real production wording (a Neon-style proxy) lowercases "address", unlike the
            # capitalized key this replaced, which never matched production traffic. Host/IP, port,
            # and the allow-listed IP tuple are volatile and excluded from the match.
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  '
            "(EADDRNOTALLOWED) address not in tenant allow_list: {203, 0, 113, 99}\n"
            'connection to server at "203.0.113.10", port 5432 failed: FATAL:  (ESSLREQUIRED) SSL '
            "connection is required for user: postgres",
        ],
    )
    def test_ip_not_in_tenant_allow_list_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert "address not in tenant allow_list" in non_retryable
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"IP-not-in-allow-list error should be non-retryable: {error_msg}"

    def test_ip_not_in_tenant_allow_list_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  '
            "(EADDRNOTALLOWED) address not in tenant allow_list: {203, 0, 113, 99}"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "IP-not-in-allow-list error should surface an actionable message"
        assert "allow list" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg,expected_fragment",
        [
            (
                'connection failed: connection to server at "203.0.113.30", port 5432 failed: ERROR:  This IP '
                "address 198.51.100.7 is not allowed to connect to this endpoint.\n"
                'connection to server at "203.0.113.30", port 5432 failed: ERROR:  connection is insecure',
                "allow list",
            ),
            (
                'connection failed: connection to server at "203.0.113.31", port 5432 failed: ERROR:  This '
                "connection is trying to access this endpoint from a blocked network.\n"
                'connection to server at "203.0.113.31", port 5432 failed: ERROR:  connection is insecure',
                "public access",
            ),
        ],
    )
    def test_neon_network_policy_rejection_is_non_retryable_with_friendly_message(
        self, source, error_msg, expected_fragment
    ):
        non_retryable = source.get_non_retryable_errors()
        friendly = [
            reason
            for pattern, reason in non_retryable.items()
            if error_message_matches(error_msg, [pattern]) and reason
        ]
        assert friendly, f"Network policy rejection should be non-retryable with an actionable message: {error_msg}"
        assert expected_fragment in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A Neon-style proxy rejects the connection for a specific branch before the SSL-required
            # fallback attempt is even tried. Host/IP, port, and the branch id are volatile.
            'connection failed: connection to server at "203.0.113.20", port 6432 failed: FATAL:  '
            "connection not allowed for branch abc123xyz\n"
            'connection to server at "203.0.113.20", port 6432 failed: FATAL:  SSL/TLS required',
        ],
    )
    def test_branch_connection_not_allowed_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert "connection not allowed for branch" in non_retryable
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Branch connection restriction error should be non-retryable: {error_msg}"

    def test_branch_connection_not_allowed_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "203.0.113.20", port 6432 failed: FATAL:  '
            "connection not allowed for branch abc123xyz"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Branch connection restriction error should surface an actionable message"
        assert "branch" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A multi-tenant Postgres provider rejects a connection with no SNI (the host was
            # configured as a raw IP), naming the hostname to use instead, then also rejects the
            # sslmode=prefer fallback attempt for lacking SSL/TLS. Host/IP, port, and the named
            # hostname are volatile; the rejection reason is stable.
            'connection failed: connection to server at "34.200.85.18", port 5432 failed: FATAL:  '
            "this server requires connecting via org123.dw.us.example.com\n"
            'connection to server at "34.200.85.18", port 5432 failed: FATAL:  SSL/TLS connection '
            "required. Connect with sslmode=require or higher.",
        ],
    )
    def test_sni_hostname_routing_rejection_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert "requires connecting via" in non_retryable
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"SNI hostname routing rejection should be non-retryable: {error_msg}"

    def test_sni_hostname_routing_rejection_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "34.200.85.18", port 5432 failed: FATAL:  '
            "this server requires connecting via org123.dw.us.example.com"
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "SNI hostname routing rejection should surface an actionable message"
        assert "hostname" in friendly[0]

    def test_sni_hostname_routing_rejection_wins_over_the_plaintext_refusal(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "34.200.85.18", port 5432 failed: FATAL:  '
            "this server requires connecting via org123.dw.us.example.com\n"
            'connection to server at "34.200.85.18", port 5432 failed: FATAL:  SSL/TLS connection '
            "required. Connect with sslmode=require or higher."
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "SNI hostname routing rejection should surface an actionable message"
        assert "requires connecting via" in friendly[0]

    def test_neon_endpoint_id_not_specified_is_non_retryable(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "127.0.0.1", port 35975 failed: ERROR:  '
            "Endpoint ID is not specified. Either please upgrade the postgres client library "
            "(libpq) for SNI support or pass the endpoint ID (first part of the domain name) as "
            "a parameter: '?options=endpoint%3D<endpoint-id>'. See more at https://neon.com/sni\n"
            'connection to server at "127.0.0.1", port 35975 failed: ERROR:  connection is '
            "insecure (try using `sslmode=require`)"
        )
        assert "Endpoint ID is not specified" in non_retryable
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Neon endpoint ID rejection should be non-retryable: {error_msg}"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Neon endpoint ID rejection should surface an actionable message"
        assert "SSH tunnel" in friendly[0]
        assert "hostname" in friendly[0]

    def test_plaintext_refusal_alone_is_non_retryable(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = (
            'connection failed: connection to server at "34.200.85.18", port 5432 failed: FATAL:  '
            "SSL/TLS connection required. Connect with sslmode=require or higher."
        )
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "A refused unencrypted connection should surface an actionable message"
        assert "unencrypted connection" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Observed on a Neon-style pooler: the role is reported on its own line instead of
            # libpq's "for user" wording, so it doesn't substring-match "password authentication
            # failed for user". Host/IP, port, and the role id are volatile.
            'connection failed: connection to server at "203.0.113.30", port 5432 failed: FATAL:  '
            'password authentication failed\nuser "11111111-2222-3333-4444-555555555555"',
        ],
    )
    def test_password_authentication_failed_without_for_user_wording_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert "password authentication failed" in non_retryable
        assert "password authentication failed for user" not in error_msg
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, (
            f"Password auth failure without 'for user' wording should be non-retryable: {error_msg}"
        )

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A proxy/pooler in front of some providers rejects bad credentials during its own
            # database-identification step, wrapping the rejection in its own sentence instead of
            # libpq's "password authentication failed for user". Host/IP and port are volatile.
            'connection failed: connection to server at "66.135.14.99", port 5432 failed: '
            "Failed to identify your database: Your Postgres credentials are incorrect. "
            "Please check your username and password and try again.",
        ],
    )
    def test_identify_database_credentials_error_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert "Your Postgres credentials are incorrect" in non_retryable
        assert "password authentication failed" not in error_msg
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Proxy credentials rejection should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            'connection to server at "203.0.113.30", port 5432 failed: FATAL:  password authentication failed for user "u"',
            'connection to server at "203.0.113.30", port 5432 failed: FATAL:  password authentication failed\nuser "u"',
            "connection failed: error received from server in SCRAM exchange: Wrong password",
        ],
    )
    def test_password_authentication_failure_surfaces_a_host_free_message(self, source, error_msg):
        # The raw driver string embeds the host/IP and port; the surfaced message must be actionable
        # and carry neither. Guards a regression back to the raw error (value `None`).
        non_retryable = source.get_non_retryable_errors()
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "A rejected password should surface an actionable message"
        assert "username or password" in friendly[0]
        assert "203.0.113.30" not in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Source column type changed",
            "SchemaColumnTypeChangedException: Source column type changed: 'id' has values that no longer fit",
        ],
    )
    def test_widened_integer_column_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Widened integer column error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            'invalid input syntax for type integer: "1.5"',
            'InvalidTextRepresentation: invalid input syntax for type integer: "1.5"',
            'invalid input syntax for type bigint: "2026-04-26T20:58:57.557000"',
            'InvalidTextRepresentation: invalid input syntax for type bigint: "2026-04-26T20:58:57.557000"',
            'invalid input syntax for type boolean: "2"',
            'InvalidTextRepresentation: invalid input syntax for type boolean: "2"',
        ],
    )
    def test_non_integer_incremental_cursor_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Non-integer incremental cursor error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "builder",
        [
            # schema, table_name, should_use_incremental_field, table_type, incremental_field,
            # incremental_field_type, db_incremental_field_last_value
            lambda: _build_query("public", "my_table", True, None, None, None, None),
            # _build_count_query has no `table_type` parameter
            lambda: _build_count_query("public", "my_table", True, None, None, None),
        ],
    )
    def test_missing_incremental_field_is_non_retryable(self, source, builder):
        # Drive the real raise sites so a message change that breaks the classifier key is caught.
        with pytest.raises(ValueError) as exc_info:
            builder()
        error_msg = str(exc_info.value)
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Missing incremental field error should be non-retryable: {error_msg}"

        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Missing incremental field error should surface an actionable message"
        assert "incremental field" in friendly[0]

    @pytest.mark.parametrize(
        "builder",
        [
            # schema, table_name, should_use_incremental_field, table_type, incremental_field,
            # incremental_field_type, db_incremental_field_last_value
            lambda: _build_query("public", "my_table", True, None, "xmin", IncrementalFieldType.XID, None),
            # _build_count_query has no `table_type` parameter
            lambda: _build_count_query("public", "my_table", True, "xmin", IncrementalFieldType.XID, None),
        ],
    )
    def test_xmin_as_incremental_field_is_non_retryable(self, source, builder):
        # `xmin` is only valid through the dedicated xmin replication sync type. Picking it as a
        # plain incremental/append field used to build `"xmin" >= 0`, which Postgres rejects with
        # `UndefinedFunction: operator does not exist: xid >= integer`. Drive the real raise sites so
        # a message change that breaks the classifier key is caught.
        with pytest.raises(ValueError) as exc_info:
            builder()
        error_msg = str(exc_info.value)
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"xmin-as-incremental-field error should be non-retryable: {error_msg}"

        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "xmin-as-incremental-field error should surface an actionable message"
        assert "xmin replication" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw activity-level message (what `_handle_import_error` sees via str(e)) — no class name.
            # Raised by get_rows when a recovery conflict forces offset chunking and a chunk then hits
            # the 10-minute statement timeout.
            "Reading from your read replica timed out: Postgres canceled the initial read with a "
            "recovery conflict, and the chunked fallback read still couldn't finish within the 10 "
            "minute statement timeout. Increase max_standby_streaming_delay or enable "
            "hot_standby_feedback on the replica, or sync from the primary database instead.",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "QueryTimeoutException: Reading from your read replica timed out: Postgres canceled the "
            "initial read with a recovery conflict",
        ],
    )
    def test_read_replica_timeout_query_timeout_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Read-replica timeout error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw activity-level message (what `sync_new_schemas_activity` sees via str(e)) — no
            # class name. Raised by `_schemas_from_conn` when the column-listing catalog scan
            # itself exhausts the raised METADATA_STATEMENT_TIMEOUT_MS.
            str(_schema_discovery_timeout_error()),
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            f"QueryTimeoutException: {_schema_discovery_timeout_error()}",
        ],
    )
    def test_schema_discovery_catalog_timeout_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Schema discovery catalog timeout should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) — no class name.
            "permission denied for table brand",
            "permission denied for view posthog_areas",
            "permission denied for materialized view posthog_notifications",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "InsufficientPrivilege: permission denied for table brand",
        ],
    )
    def test_permission_denied_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Permission-denied error should be non-retryable: {error_msg}"

    def test_permission_denied_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "permission denied for table brand"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Permission-denied error should surface an actionable message"
        assert "SELECT" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            "permission denied for function crypto_aead_det_decrypt",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "InsufficientPrivilege: permission denied for function crypto_aead_det_decrypt",
        ],
    )
    def test_permission_denied_for_function_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Permission-denied-for-function error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "permission denied for function crypto_aead_det_decrypt",
            "InsufficientPrivilege: permission denied for function crypto_aead_det_decrypt",
        ],
    )
    def test_permission_denied_for_function_returns_execute_message(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Permission-denied-for-function error should surface an actionable message"
        # The function-permission message must win over the generic table-SELECT message and advise
        # EXECUTE rather than the misleading "GRANT SELECT ON <table>".
        assert "EXECUTE" in friendly[0]
        assert "GRANT SELECT" not in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            "permission denied for schema extensions",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "InsufficientPrivilege: permission denied for schema extensions",
        ],
    )
    def test_permission_denied_for_schema_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Permission-denied-for-schema error should be non-retryable: {error_msg}"

    def test_permission_denied_for_schema_returns_usage_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "permission denied for schema extensions"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Permission-denied-for-schema error should surface an actionable message"
        # The schema-USAGE message must win over the generic table-SELECT message and advise USAGE
        # rather than the misleading "GRANT SELECT ON <table>".
        assert "USAGE" in friendly[0]
        assert "GRANT SELECT" not in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) — no class name.
            'infinite recursion detected in policy for relation "list_members"',
            'infinite recursion detected in policy for relation "grocery_lists"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'InvalidObjectDefinition: infinite recursion detected in policy for relation "orders"',
        ],
    )
    def test_recursive_rls_policy_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Recursive RLS policy error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            'infinite recursion detected in policy for relation "list_members"',
            # Temporal-wrapped form matches both this pattern and the "InvalidObjectDefinition"
            # class-name key, so the first matching entry must carry the actionable message.
            'InvalidObjectDefinition: infinite recursion detected in policy for relation "orders"',
        ],
    )
    def test_recursive_rls_policy_returns_friendly_message(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        first_match = next((reason for pattern, reason in non_retryable.items() if pattern in error_msg), None)
        assert first_match is not None, "Recursive RLS policy error should surface an actionable message"
        assert "BYPASSRLS" in first_match

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) — no class
            # name. Unlike InsufficientPrivilege's SQLSTATE 42501 text, this wording is
            # customer-authored RAISE text, but "access denied"/"unauthorized" is common enough
            # phrasing for a hand-rolled access check to match directly, without a class name.
            "Access denied: No user ID provided",
            "unauthorized: missing tenant claim",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class
            # name, matched the same way regardless.
            "RaiseException: Access denied: No user ID provided",
        ],
    )
    def test_custom_access_denial_raise_is_non_retryable(self, source, error_msg):
        # Matching is case-insensitive in production (`error_message_matches`), unlike the
        # customer-authored sentence-case wording a hand-rolled RAISE typically uses.
        non_retryable = source.get_non_retryable_errors()
        assert error_message_matches(error_msg, non_retryable.keys()), (
            f"Custom access-denial RAISE EXCEPTION should be non-retryable: {error_msg}"
        )

    def test_custom_access_denial_raise_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "RaiseException: Access denied: No user ID provided"
        friendly = [
            reason
            for pattern, reason in non_retryable.items()
            if error_message_matches(error_msg, [pattern]) and reason
        ]
        assert friendly, "Custom access-denial RAISE EXCEPTION should surface an actionable message"
        assert "row-level security" in friendly[0]

    def test_unrelated_custom_raise_exception_stays_retryable(self, source):
        # A custom RAISE EXCEPTION that doesn't name an access denial (e.g. a lock wait or a
        # maintenance-window check) must stay retryable — classifying every RaiseException would
        # wrongly auto-disable a sync over a transient condition instead of a permanent one.
        error_msg = "RaiseException: table is temporarily locked for maintenance, try again later"
        non_retryable = source.get_non_retryable_errors()
        assert not error_message_matches(error_msg, non_retryable.keys()), (
            f"Unrelated custom RAISE EXCEPTION should stay retryable: {error_msg}"
        )

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'materialized view "mv_dayplan_blocks" has not been populated\nHINT:  Use the REFRESH MATERIALIZED VIEW command.',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'ObjectNotInPrerequisiteState: materialized view "mv_dayplan_blocks" has not been populated',
        ],
    )
    def test_unpopulated_materialized_view_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unpopulated materialized view error should be non-retryable: {error_msg}"

    def test_unpopulated_materialized_view_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'materialized view "mv_dayplan_blocks" has not been populated'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Unpopulated materialized view error should surface an actionable message"
        assert "REFRESH MATERIALIZED VIEW" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'pg_stat_statements must be loaded via "shared_preload_libraries"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'ObjectNotInPrerequisiteState: pg_stat_statements must be loaded via "shared_preload_libraries"',
        ],
    )
    def test_pg_stat_statements_not_loaded_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"pg_stat_statements not loaded error should be non-retryable: {error_msg}"

    def test_pg_stat_statements_not_loaded_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'pg_stat_statements must be loaded via "shared_preload_libraries"'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "pg_stat_statements not loaded error should surface an actionable message"
        assert "shared_preload_libraries" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) — a view/RLS
            # policy's own PL/pgSQL function doing FOREACH over an array that is null for a row.
            'FOREACH expression must not be null\nCONTEXT:  PL/pgSQL function ledger.holdout_hash(text,text) line 4 at FOREACH over array\nSQL function "is_holdout_domain" statement 1',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "NullValueNotAllowed: FOREACH expression must not be null",
        ],
    )
    def test_foreach_over_null_array_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"FOREACH-over-null-array error should be non-retryable: {error_msg}"

    def test_foreach_over_null_array_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "FOREACH expression must not be null"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "FOREACH-over-null-array error should surface an actionable message"
        assert "FOREACH" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) — a view/trigger
            # function refreshing a materialized view during our read-only SELECT.
            'cannot execute REFRESH MATERIALIZED VIEW in a read-only transaction\nCONTEXT:  SQL statement "REFRESH MATERIALIZED VIEW CONCURRENTLY analyticssnapshot"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "ReadOnlySqlTransaction: cannot execute REFRESH MATERIALIZED VIEW in a read-only transaction",
            # Same class of upstream write via a different statement — the match must generalize.
            "cannot execute INSERT in a read-only transaction",
        ],
    )
    def test_readonly_transaction_write_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Write in a read-only transaction should be non-retryable: {error_msg}"

    def test_readonly_transaction_write_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "cannot execute REFRESH MATERIALIZED VIEW in a read-only transaction"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Write in a read-only transaction should surface an actionable message"
        assert "read-only transaction" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            "cannot call jsonb_each on a non-object",
            "InvalidParameterValue: cannot call jsonb_each on a non-object",
            "cannot call jsonb_each_text on a non-object",
            "InvalidParameterValue: cannot call jsonb_each_text on a non-object",
        ],
    )
    def test_jsonb_each_on_non_object_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"jsonb_each on non-object error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "cannot delete path in scalar",
            "InvalidParameterValue: cannot delete path in scalar",
        ],
    )
    def test_jsonb_delete_path_on_scalar_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"jsonb path-deletion on scalar error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'unit "week" not supported for type interval',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'FeatureNotSupported: unit "week" not supported for type interval',
        ],
    )
    def test_interval_unit_not_supported_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unsupported interval-unit error should be non-retryable: {error_msg}"

    def test_interval_unit_not_supported_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'unit "week" not supported for type interval'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Unsupported interval-unit error should surface an actionable message"
        assert "interval" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            "division by zero",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "DivisionByZero: division by zero",
        ],
    )
    def test_division_by_zero_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Division-by-zero error should be non-retryable: {error_msg}"

    def test_division_by_zero_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "division by zero"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Division-by-zero error should surface an actionable message"
        assert "divides by" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)) — a view/column's
            # own PL/pgSQL function raising a custom access-check error during our read.
            "Access denied: No user ID provided\nCONTEXT:  PL/pgSQL function reject_anonymous_reads(uuid) line 9 at RAISE",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "RaiseException: Access denied: No user ID provided",
        ],
    )
    def test_custom_function_access_denied_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Custom function access-denied error should be non-retryable: {error_msg}"

    def test_custom_function_access_denied_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "Access denied: No user ID provided"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Custom function access-denied error should surface an actionable message"
        assert "auth.uid()" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'user mapping not found for user "svc_role", server "remote_server"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'UndefinedObject: user mapping not found for user "svc_role", server "remote_server"',
        ],
    )
    def test_missing_fdw_user_mapping_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Missing FDW user mapping error should be non-retryable: {error_msg}"

    def test_missing_fdw_user_mapping_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'user mapping not found for user "svc_role", server "remote_server"'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Missing FDW user mapping error should surface an actionable message"
        assert "CREATE USER MAPPING" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'invalid input value for enum "InvitationType": "workshop"\nCONTEXT:  column "invitation_type" of foreign table "invitations"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'InvalidTextRepresentation: invalid input value for enum "InvitationType": "workshop"',
        ],
    )
    def test_fdw_enum_mismatch_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"FDW enum mismatch error should be non-retryable: {error_msg}"

    def test_fdw_enum_mismatch_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'invalid input value for enum "InvitationType": "workshop"'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "FDW enum mismatch error should surface an actionable message"
        assert "enum type" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'value too long for type character varying(3)\nCONTEXT:  column "currency" of foreign table "accounttransaction"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "StringDataRightTruncation: value too long for type character varying(3)",
        ],
    )
    def test_fdw_string_truncation_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"FDW column-width mismatch error should be non-retryable: {error_msg}"

    def test_fdw_string_truncation_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'value too long for type character varying(3)\nCONTEXT:  column "currency" of foreign table "accounttransaction"'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "FDW column-width mismatch error should surface an actionable message"
        assert "Widen the local" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            'invalid input syntax for type timestamp: "\\N"\nCONTEXT:  column "created_at" of foreign table "events"',
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            'InvalidDatetimeFormat: invalid input syntax for type timestamp: "\\N"',
            'invalid input syntax for type uuid: "not-a-uuid"',
            'InvalidTextRepresentation: invalid input syntax for type uuid: "not-a-uuid"',
        ],
    )
    def test_column_type_mismatch_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Column type mismatch error should be non-retryable: {error_msg}"

    def test_fdw_timestamp_mismatch_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = 'invalid input syntax for type timestamp: "\\N"'
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "FDW timestamp mismatch error should surface an actionable message"
        assert "timestamp" in friendly[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A single recovery conflict is retried in-process; on its own it must stay retryable.
            "canceling statement due to conflict with recovery",
            "could not serialize access due to conflict with recovery",
            # The connection-terminating variant is retried by the setup phase the same way.
            "terminating connection due to conflict with recovery",
            # The connection-error abort is a separate, genuinely transient condition.
            "Hit 10 successive connection errors. Aborting.",
        ],
    )
    def test_recovery_conflict_related_transients_stay_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Transient error should remain retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw activity-level message (what `_handle_import_error` sees via str(e)) — no class name.
            # The standard incremental-read path (postgres.py) and the partitioned-table window path
            # word the guidance slightly differently but share the "appropriate index" fragment.
            "10 min timeout statement reached. Please ensure your incremental field (updated_at) has an appropriate index created",
            "window 2024-01-01..2024-02-01 hit statement_timeout after 5 retries. Please ensure updated_at has an appropriate index.",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "QueryTimeoutException: 10 min timeout statement reached. Please ensure your incremental field (updated_at) has an appropriate index created",
        ],
    )
    def test_statement_timeout_query_timeout_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Statement-timeout error should be non-retryable: {error_msg}"

    def test_statement_timeout_raw_message_matches_index_fragment_not_class_name(self, source):
        # The raw activity-level message doesn't carry the class name, so the "QueryTimeoutException"
        # key can't catch it there — confirm the dedicated message fragment is what recognises it.
        error_msg = str(
            _statement_timeout_as_non_retryable(
                psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
                should_use_incremental_field=True,
                incremental_field="updated_at",
            )
        )
        non_retryable = source.get_non_retryable_errors()
        matching_keys = [pattern for pattern in non_retryable if pattern in error_msg]
        # The class-name key can't catch the raw message (str(e) carries no class name); the
        # dedicated message fragment is what recognises it at the activity layer.
        assert "QueryTimeoutException" not in matching_keys
        assert "has an appropriate index" in matching_keys

    def test_full_table_timeout_message_stays_retryable(self, source):
        # A full-table read restarts from scratch, so it keeps retrying. Wording it like the
        # incremental message would collide with a non-retryable key and disable the sync.
        error_msg = str(_full_table_timeout_error())
        non_retryable = source.get_non_retryable_errors()
        assert not any(pattern in error_msg for pattern in non_retryable)

        # The timeout is the customer's own setting. Without the retryable entry,
        # `_handle_import_error` logs it with `aexception` and error tracking reports every attempt.
        assert error_message_matches(error_msg, source.get_retryable_errors())
        message = next(
            friendly
            for pattern, friendly in source.get_retry_exhausted_errors().items()
            if error_message_matches(error_msg, [pattern])
        )
        assert "incremental replication" in message
        assert "still enabled" in message

    def test_pk_uniqueness_probe_timeout_is_non_retryable_and_points_at_primary_key(self, source):
        # A statement_timeout in the fallback `id` uniqueness probe used to surface the generic
        # "index your incremental field" message, which won't fix this full-table GROUP BY. The
        # message must point at the assumed primary key while staying non-retryable at the raw
        # activity-level layer (where str(e) carries no class name).
        error_msg = str(_pk_uniqueness_probe_timeout_error())
        assert "primary key" in error_msg
        assert "incremental field" not in error_msg
        non_retryable = source.get_non_retryable_errors()
        matching_keys = [pattern for pattern in non_retryable if pattern in error_msg]
        assert "has an appropriate index" in matching_keys

    def test_ssh_handshake_eof_is_non_retryable(self, source):
        # `_tunnel_with_handshake_translation` turns paramiko's bare, empty-message handshake
        # EOFError into this stable message; without the entry it would match no rule and retry forever.
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in _SSH_HANDSHAKE_EOF_ERROR for pattern in non_retryable.keys())
        assert is_non_retryable, f"SSH handshake EOF should be non-retryable: {_SSH_HANDSHAKE_EOF_ERROR}"

    def test_exhausted_recovery_conflict_retries_are_non_retryable(self, source):
        error_msg = str(_recovery_conflict_abort_error(10))
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Exhausted recovery-conflict abort should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw psycopg message (what the activity-level check sees via str(e)).
            "cannot access temporary or unlogged relations during recovery",
            # Temporal-wrapped message (what the workflow-level check sees) — carries the class name.
            "FeatureNotSupported: cannot access temporary or unlogged relations during recovery",
        ],
    )
    def test_unlogged_table_on_read_replica_is_non_retryable(self, source, error_msg):
        # An unlogged table is never replicated to a standby, so every retry re-hits the same
        # SQLSTATE 0A000 wall — must not keep retrying.
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unlogged-table-on-standby error should be non-retryable: {error_msg}"

    def test_unlogged_table_on_read_replica_returns_friendly_message(self, source):
        non_retryable = source.get_non_retryable_errors()
        error_msg = "cannot access temporary or unlogged relations during recovery"
        friendly = [reason for pattern, reason in non_retryable.items() if pattern in error_msg and reason]
        assert friendly, "Unlogged-table-on-standby error should surface an actionable message"
        assert "unlogged" in friendly[0]


class TestPostgresSourceRetryableErrors:
    @pytest.fixture
    def source(self):
        return PostgresSource()

    @pytest.mark.parametrize(
        "error_msg",
        [
            # SQLSTATE 57P01: a DBA (or a cloud provider's maintenance/failover automation) killed
            # our backend. `get_rows`'s in-process reconnect/offset-chunking already retries this
            # mid-stream; it only reaches `_handle_import_error` once that resume is unsafe (a
            # full-table scan with rows already yielded) or its retry budget is exhausted.
            "terminating connection due to administrator command",
            "OperationalError: terminating connection due to administrator command",
        ],
    )
    def test_admin_shutdown_is_classified_retryable(self, source, error_msg):
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Admin-shutdown error should be classified retryable: {error_msg}"

    def test_admin_shutdown_is_not_also_non_retryable(self, source):
        # Guards against the two classifications disagreeing — `_handle_import_error` checks
        # non-retryable first, so if this ever matched both, it would stop the sync instead of
        # retrying the activity.
        error_msg = "terminating connection due to administrator command"
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Admin-shutdown error should not be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # SQLSTATE 57P03: connect-time refusal while a smart/fast shutdown is in progress — the
            # connect-time sibling of the admin-shutdown case above. The offset-chunking reconnect
            # already retries this in-process (`_SERVER_STARTING_UP_ERROR_SUBSTRINGS` in
            # postgres.py); this is the whole-activity-retry fallback for when that budget is
            # exhausted (e.g. a longer maintenance window).
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
            "FATAL:  the database system is shutting down",
            "OperationalError: the database system is shutting down",
        ],
    )
    def test_server_shutting_down_is_classified_retryable(self, source, error_msg):
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Server-shutting-down error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # SQLSTATE 53300: the source (or a pooler in front of it) refuses a new connection
            # because only the superuser-reserved slots remain. `_connect_with_dropped_retry`
            # already retries this in-process on the read/sync connect path; this is the
            # whole-activity-retry fallback for when a sustained shortage outlasts that budget.
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
            "FATAL:  remaining connection slots are reserved for roles with the SUPERUSER attribute",
            "sorry, too many clients already",
            "too many connections for role",
        ],
    )
    def test_connection_limit_is_classified_retryable(self, source, error_msg):
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg.lower() for pattern in retryable)
        assert is_retryable, f"Connection-limit error should be classified retryable: {error_msg}"

    def test_connection_limit_is_not_also_non_retryable(self, source):
        error_msg = "remaining connection slots are reserved for roles with the SUPERUSER attribute"
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Connection-limit error should not be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # psycopg's own message when libpq finds the socket already gone (e.g. the setup
            # commit at the end of `get_connection`). `_connect_with_dropped_retry` already
            # retries this in-process on the read/sync connect path; this is the
            # whole-activity-retry fallback for when a sustained outage (e.g. a saturated pooler)
            # outlasts that bounded budget.
            "the connection is lost",
            "OperationalError: the connection is lost",
            # Supavisor's transaction-mode pooler checkout timeout, surfaced as a generic XX000
            # InternalError_ rather than the libpq/PgBouncer wordings above.
            "(ECHECKOUTTIMEOUT) unable to check out connection from the pool after 60000ms in Transaction mode",
        ],
    )
    def test_connection_dropped_is_classified_retryable(self, source, error_msg):
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern.lower() in error_msg.lower() for pattern in retryable)
        assert is_retryable, f"Connection-dropped error should be classified retryable: {error_msg}"

    def test_server_shutting_down_is_not_also_non_retryable(self, source):
        error_msg = "the database system is shutting down"
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Server-shutting-down error should not be non-retryable: {error_msg}"

    def test_connection_dropped_is_not_also_non_retryable(self, source):
        error_msg = "the connection is lost"
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Connection-dropped error should not be non-retryable: {error_msg}"

    def test_metadata_probe_statement_timeout_is_classified_retryable(self, source):
        # `_get_table`'s per-table catalog probes (materialized-view/view checks, the column
        # metadata SELECT) raise the raw psycopg QueryCanceled unconverted, unlike the data-read
        # path and the whole-schema catalog scan, which both convert a statement_timeout hit into a
        # more specific exception first. Without this classification, every occurrence floods error
        # tracking at `exception` level (see `_handle_import_error`) instead of being treated as the
        # self-recovering condition it is.
        error_msg = "canceling statement due to statement timeout"
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Metadata-probe statement timeout should be classified retryable: {error_msg}"

    def test_metadata_probe_statement_timeout_is_not_also_non_retryable(self, source):
        error_msg = "canceling statement due to statement timeout"
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Metadata-probe statement timeout should not be non-retryable: {error_msg}"

    def test_lock_timeout_is_classified_retryable(self, source):
        # `_has_duplicate_primary_keys`'s pre-read probe re-raises `LockNotAvailable` immediately
        # (no in-process retry), and `get_rows`'s server-cursor DECLARE and keyset-page reads
        # re-raise the same raw error once their own bounded in-process retry budget is spent.
        # Without this classification, every one of those floods error tracking at `exception`
        # level (see `_handle_import_error`) instead of being treated as the self-recovering
        # condition it is.
        error_msg = "canceling statement due to lock timeout"
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Lock timeout should be classified retryable: {error_msg}"

    def test_lock_timeout_is_not_also_non_retryable(self, source):
        error_msg = "canceling statement due to lock timeout"
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Lock timeout should not be non-retryable: {error_msg}"


def _raise_eof() -> None:
    # Indirection so the `yield` below stays reachable under mypy's warn_unreachable — at runtime
    # this raises before the generator yields, standing in for paramiko's handshake EOFError.
    raise EOFError()


@contextmanager
def _handshake_eof_tunnel() -> Iterator[tuple[str, int]]:
    _raise_eof()
    yield ("127.0.0.1", 5432)


@contextmanager
def _body_eof_tunnel() -> Iterator[tuple[str, int]]:
    yield ("127.0.0.1", 5432)


class TestTunnelWithHandshakeTranslation:
    def test_bare_handshake_eof_is_translated_with_cause(self):
        # The translated message (verified non-retryable in `test_ssh_handshake_eof_is_non_retryable`)
        # replaces the bare EOFError while preserving it as the cause.
        with pytest.raises(Exception, match=_SSH_HANDSHAKE_EOF_ERROR) as exc_info:
            with _tunnel_with_handshake_translation(_handshake_eof_tunnel):
                pass

        assert isinstance(exc_info.value.__cause__, EOFError)

    def test_body_eof_is_not_translated(self):
        # A failure raised by the body (not the handshake) must surface as the original EOFError,
        # never the translated handshake message — guards the `yield`-outside-`except` invariant.
        with pytest.raises(EOFError):
            with _tunnel_with_handshake_translation(_body_eof_tunnel):
                raise EOFError()


class TestPostgresSourceSetupRecoveryConflictRetry:
    @staticmethod
    @contextmanager
    def _tunnel():
        yield ("localhost", 5432)

    def _make_failing_connection(self, error: BaseException) -> mock.MagicMock:
        cursor = mock.MagicMock()
        cursor.execute.side_effect = error
        cursor_cm = mock.MagicMock()
        cursor_cm.__enter__.return_value = cursor
        cursor_cm.__exit__.return_value = False
        connection = mock.MagicMock()
        connection.closed = False
        connection.cursor.return_value = cursor_cm
        connection.__enter__.return_value = connection
        # Must return falsy so the raised error propagates out of the `with` block.
        connection.__exit__.return_value = False
        return connection

    def _call_postgres_source(self):
        return postgres_source(
            tunnel=self._tunnel,
            user="u",
            password="p",
            database="db",
            sslmode="prefer",
            schema="public",
            table_names=["t"],
            should_use_incremental_field=False,
            logger=structlog.get_logger(),
            db_incremental_field_last_value=None,
        )

    @pytest.mark.parametrize(
        "err",
        [
            # A hot-standby recovery conflict surfaces as either SerializationFailure (the
            # transaction was aborted) or QueryCanceled (the statement was canceled, e.g. a replica
            # reconnect) — the same transient condition. Both must be retried in-process during setup
            # and end in the non-retryable abort once sustained; before the QueryCanceled fix that
            # flavor escaped on the first probe and failed the whole activity.
            psycopg.errors.SerializationFailure("terminating connection due to conflict with recovery"),
            psycopg.errors.QueryCanceled(
                "canceling statement due to conflict with recovery\n"
                "DETAIL:  User query might have conflicted with replica reconnect."
            ),
        ],
    )
    def test_sustained_recovery_conflict_during_setup_aborts_non_retryably(self, err):
        connection = self._make_failing_connection(err)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            return_value=connection,
        ) as connect_mock:
            with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
                with pytest.raises(Exception) as exc_info:
                    self._call_postgres_source()

        message = str(exc_info.value)
        assert "conflict with recovery" in message and "max_standby_streaming_delay" in message
        non_retryable = PostgresSource().get_non_retryable_errors()
        assert any(pattern in message for pattern in non_retryable.keys())
        # Each retry reconnects, so connect is called once per attempt.
        assert connect_mock.call_count == _MAX_SETUP_RECOVERY_CONFLICT_RETRIES

    @pytest.mark.parametrize(
        "err",
        [
            # The in-process retry is scoped strictly to "conflict with recovery": a serialization
            # failure from a concurrent update, and a QueryCanceled from a statement_timeout, are
            # both unrelated to standby recovery and must propagate on the first probe.
            psycopg.errors.SerializationFailure("could not serialize access due to concurrent update"),
            psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
        ],
    )
    def test_non_recovery_conflict_during_setup_is_not_retried(self, err):
        connection = self._make_failing_connection(err)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            return_value=connection,
        ) as connect_mock:
            with pytest.raises(type(err)):
                self._call_postgres_source()

        assert connect_mock.call_count == 1

    def test_connection_dropped_while_opening_setup_connection_is_retried(self):
        # A transient drop while opening the setup connection ("server closed the connection
        # unexpectedly") is the same class of error the read path already recovers from. The setup
        # connect must retry in-process with bounded backoff instead of failing on the first drop.
        err = psycopg.OperationalError(
            'connection failed: connection to server at "3.151.121.165", port 5432 failed: '
            "server closed the connection unexpectedly"
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=err,
        ) as connect_mock:
            with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
                with pytest.raises(psycopg.OperationalError):
                    self._call_postgres_source()

        # `_connect_with_dropped_retry` defaults to 5 attempts; before the fix the drop escaped on
        # the first connect (call_count == 1).
        assert connect_mock.call_count == 5

    def test_permanent_error_while_opening_setup_connection_is_not_retried(self):
        # A permanent connect failure (bad password) must not be retried by the dropped-connection
        # handler — it should propagate on the first attempt.
        err = psycopg.OperationalError(
            'connection to server at "10.0.0.1" failed: FATAL: password authentication failed for user "u"'
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=err,
        ) as connect_mock:
            with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
                with pytest.raises(psycopg.OperationalError):
                    self._call_postgres_source()

        assert connect_mock.call_count == 1

    def test_sustained_connection_drop_during_setup_probes_is_retried_then_reraised(self):
        # A transient drop hit *during* the metadata probes — here Supavisor's pooler "DbHandler
        # exited" (XX000 InternalError_) raised by `_get_table` — must reconnect and retry the
        # probes in-process, not escape on the first failure. Once the drop is sustained the
        # original error re-raises (Temporal then retries the whole activity).
        err = psycopg.errors.InternalError_("(EDBHANDLEREXITED) DbHandler exited. Check logs for more information")
        connection = self._make_failing_connection(err)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            return_value=connection,
        ) as connect_mock:
            with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
                with pytest.raises(psycopg.errors.InternalError_):
                    self._call_postgres_source()

        # Each retry reconnects, so connect is called once per attempt before giving up.
        assert connect_mock.call_count == _MAX_SETUP_CONNECTION_DROPPED_RETRIES

    def test_non_dropped_internal_error_during_setup_probes_is_not_retried(self):
        # A genuine XX000 internal error that isn't the pooler drop is not a connection drop, so it
        # must propagate on the first probe instead of being retried by the dropped-connection handler.
        err = psycopg.errors.InternalError_("XX000: internal error: something went wrong")
        connection = self._make_failing_connection(err)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            return_value=connection,
        ) as connect_mock:
            with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
                with pytest.raises(psycopg.errors.InternalError_):
                    self._call_postgres_source()

        assert connect_mock.call_count == 1


class TestSetupStatementTimeoutUnsupported:
    """The row-serving setup connection raises a session `statement_timeout` before streaming.
    Some Postgres-compatible engines/poolers reject `SET statement_timeout` with
    FeatureNotSupported; that must degrade to the source's default rather than aborting the whole
    import, mirroring the metadata-probe sites that already fall back."""

    class _Cursor:
        def __init__(self, *, is_setup: bool):
            self._is_setup = is_setup
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, query, *args, **kwargs):
            # Only the setup connection's SET is unguarded in the reported crash; the streaming
            # cursor's SETs go through a separate (patched) psycopg.Cursor and stay benign.
            if self._is_setup and "statement_timeout" in str(query):
                raise psycopg.errors.FeatureNotSupported(
                    'setting configuration parameter "statement_timeout" not supported'
                )
            return None

        def fetchmany(self, _n: int):
            return []

        def fetchall(self):
            return []

        def fetchone(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self):
            self.autocommit = True
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()

        def cursor(self, *args, **kwargs):
            return TestSetupStatementTimeoutUnsupported._Cursor(is_setup="name" not in kwargs)

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def test_feature_not_supported_on_set_statement_timeout_degrades_gracefully(self):
        from contextlib import contextmanager

        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=self._Connection()),
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(is_setup=False)),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=0),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            # Setup completes and streaming runs to exhaustion; the rejected SET does not abort it.
            assert list(cast(Iterable[Any], response.items())) == []


@pytest.mark.usefixtures("server_cursor_path")
class TestPostgresSourceSyncAllProjection:
    """Sync-all names the discovered columns rather than rendering `SELECT *`.

    A source role that holds column grants instead of table grants cannot run `SELECT *`, because
    the star expands to columns it may not read. The read names what the streaming connection
    discovers, not what setup discovered minutes earlier. No other test covers this wiring, only
    the query builders in isolation."""

    class _Cursor:
        def __init__(self, recorder: list[str]):
            self._recorder = recorder
            column = mock.Mock()
            column.name = "id"
            self.description = [column]

        def execute(self, query, *args, **kwargs):
            self._recorder.append(query.as_string() if isinstance(query, sql.Composed) else str(query))
            return None

        def fetchmany(self, _n: int):
            return []

        def fetchone(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, streaming_queries: list[str], setup_queries: list[str]):
            self.autocommit = True
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()
            self._streaming_queries = streaming_queries
            self._setup_queries = setup_queries

        def cursor(self, *args, **kwargs):
            recorder = self._streaming_queries if "name" in kwargs else self._setup_queries
            return TestPostgresSourceSyncAllProjection._Cursor(recorder)

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def test_sync_all_names_the_columns_rediscovered_before_streaming(self):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        def table_with(*columns: str) -> Table[PostgreSQLColumn]:
            return Table(
                name="companies",
                parents=("public",),
                columns=[PostgreSQLColumn(name=name, data_type="text", nullable=False) for name in columns],
                type="table",
            )

        streaming_queries: list[str] = []
        setup_queries: list[str] = []
        connection = self._Connection(streaming_queries, setup_queries)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=connection),
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(setup_queries)),
            # The source drops `nickname` between setup and the read. Naming it would fail the
            # read as a permanent error, which disables the schema.
            patch(
                f"{module}._get_table",
                side_effect=[table_with("id", "email", "nickname"), table_with("id", "email")],
            ),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=0),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            list(cast(Iterable[Any], response.items()))

        assert [query for query in streaming_queries if query.startswith("SELECT")] == [
            'SELECT "id", "email" FROM "public"."companies"'
        ]


class TestIsConnectionDroppedError:
    @pytest.mark.parametrize(
        "error",
        [
            psycopg.errors.ProtocolViolation("server conn crashed?"),
            psycopg.OperationalError("server closed the connection unexpectedly"),
            psycopg.OperationalError("connection to server was lost"),
            psycopg.OperationalError("connection to server was closed unexpectedly"),
            psycopg.OperationalError("consuming input failed: EOF detected"),
            # libpq's bare SSL drop, exactly as it reaches the discovery/setup connect — no
            # "consuming input failed" prefix. A transient TLS close (pooler/firewall idle cull,
            # failover) the in-process reconnect must catch, not the permanent no-SSL-support case.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "SSL connection has been closed unexpectedly"
            ),
            # libpq's lower-level form of the same TLS drop — a socket-level EOF/reset during the
            # SSL handshake or read. Transient (pooler/firewall idle cull, failover, network blip),
            # not the permanent no-SSL-support case, so the in-process reconnect must catch it.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "SSL SYSCALL error: EOF detected"
            ),
            psycopg.OperationalError("terminating connection due to administrator command"),
            # psycopg's message when libpq finds the socket already gone (raised from
            # PGconn.socket inside the commit at the end of get_connection). A transient
            # dead-socket drop the in-process recovery must catch — without this the
            # reconnect retry gives up and the offset-chunking fallback never triggers.
            psycopg.OperationalError("the connection is lost"),
            psycopg.OperationalError("connection socket closed"),
            psycopg.errors.ProtocolViolation("SERVER CONN CRASHED?"),
            # SQLSTATE 25P03: the source's idle_in_transaction_session_timeout culled our
            # backend mid-stream. psycopg maps this to InternalError, not OperationalError,
            # so it's detected by type alone — even with no message to match on.
            psycopg.errors.IdleInTransactionSessionTimeout("terminating connection due to idle-in-transaction timeout"),
            psycopg.errors.IdleInTransactionSessionTimeout(),
            # Supavisor (Supabase's connection pooler) tears down a session whose backend connection
            # died and surfaces it as a generic XX000 InternalError_ — a transient drop, not a libpq
            # signature, so it's matched on the pooler's own "(EDBHANDLEREXITED)" code. The trailing
            # message wording varies for the same condition, so every observed variant must match.
            psycopg.errors.InternalError_("(EDBHANDLEREXITED) DbHandler exited. Check logs for more information"),
            psycopg.errors.InternalError_("(EDBHANDLEREXITED) DBHANDLER EXITED. Check logs for more information"),
            psycopg.errors.InternalError_(
                "(EDBHANDLEREXITED) connection to database closed. Check logs for more information"
            ),
            # Supavisor also surfaces a transient pool-checkout failure as an XX000 InternalError_
            # carrying the "(ECHECKOUTRETRIES)" code — it couldn't hand us a backend connection after
            # retrying internally. Same transient pooler class as EDBHANDLEREXITED; recovers on
            # reconnect once a session returns a connection to the pool.
            psycopg.errors.InternalError_("(ECHECKOUTRETRIES) failed to check out a connection after multiple retries"),
            # Transaction-mode sibling of ECHECKOUTRETRIES: Supavisor couldn't check out a backend
            # from the pool before its checkout timeout elapsed. Same transient pooler-saturation
            # class, also an XX000 InternalError_, matched on the "(ECHECKOUTTIMEOUT)" code.
            psycopg.errors.InternalError_(
                "(ECHECKOUTTIMEOUT) unable to check out connection from the pool after 60000ms in Transaction mode"
            ),
            # Supavisor loses the backend socket mid-session (idle cull, restart, failover) and, once
            # the client is past auth, surfaces it as an XX000 InternalError_ "Internal error
            # (authenticated): :closed" — ":closed" being the Erlang gen_tcp peer-closed reason. No
            # error code, so it's matched on the full phrase including the ":closed" reason; same
            # transient class as the pooler drops above and recovers on reconnect.
            psycopg.errors.InternalError_("Internal error (authenticated): :closed"),
            # Same Supavisor pooler-drop shape, but raised with Erlang's ":einval" (POSIX EINVAL)
            # reason instead of ":closed" — gen_tcp returns it when an operation hits a backend
            # socket the pooler has already torn down. Same transient class; recovers on reconnect.
            psycopg.errors.InternalError_("Internal error (authenticated): :einval"),
            # Supavisor reports a transient timeout reaching the upstream backend as a
            # ConnectionFailure (08006, an OperationalError) carrying the Erlang-tuple reason
            # "{:error, :etimedout}" — a transient drop the in-process recovery must catch.
            psycopg.errors.ConnectionFailure("Failed to connect to database: {:error, :etimedout}"),
            # The connection-refused sibling: Supavisor's TCP connect to its upstream backend is
            # refused while the backend is briefly down, carrying "{:error, :econnrefused}". Same
            # transient class as :etimedout — the in-process recovery reconnect must catch it rather
            # than letting it escape and fail the whole sync.
            psycopg.errors.ConnectionFailure(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  Failed to connect to database: {:error, :econnrefused}"
            ),
            # The generic GenServer-timeout sibling: Supavisor reports a pool checkout or internal
            # backend-connect timeout as "{:error, :timeout}", the Erlang GenServer call-timeout atom,
            # distinct from the POSIX-level ":etimedout". Same transient pooler class; reconnect recovers.
            psycopg.errors.ConnectionFailure("Failed to connect to database: {:error, :timeout}"),
            # The bare-atom sibling of the above: some Supavisor versions report the same pool
            # checkout/backend-connect timeout with the reason atom alone, not wrapped in the
            # `{:error, ...}` tuple. Same transient pooler class; reconnect must catch it.
            psycopg.errors.ConnectionFailure("Failed to connect to database: :timeout"),
            # Neon's proxy reports a compute that didn't wake from scale-to-zero before the auth
            # deadline as a ConnectionFailure — a transient drop the in-process recovery must catch.
            psycopg.errors.ConnectionFailure(
                "Failed to connect to database: authentication did not complete within 15000ms"
            ),
            # A Neon-style proxy's own round trip to its control plane fails with the bare, generic
            # "ERROR: Control plane request failed" — distinct from the specific, actionable
            # control-plane rejections (quota exceeded, allow-listed IP, ...) that stay non-retryable
            # in `get_non_retryable_errors`. The generic form means the round trip itself broke, not
            # that it returned a customer-fixable rejection, so the reconnect must catch it. The real
            # production message pairs it with the generic plaintext-fallback rejection on a second
            # line, which must not block the match.
            psycopg.OperationalError(
                'connection failed: connection to server at "203.0.113.40", port 5432 failed: ERROR:  '
                "Control plane request failed\n"
                'connection to server at "203.0.113.40", port 5432 failed: ERROR:  connection is '
                "insecure (try using `sslmode=require`)"
            ),
            # Neon's proxy gives up on a compute that's still mid-wake from scale-to-zero, explicitly
            # asking for a retry: "ERROR:  The endpoint is taking longer than expected to become
            # active. Please wait a moment and try again." The real production message pairs it with
            # the same generic plaintext-fallback rejection as the control-plane case above, on a
            # second line that must not block the match.
            psycopg.OperationalError(
                'connection failed: connection to server at "203.0.113.40", port 5432 failed: ERROR:  '
                "The endpoint is taking longer than expected to become active. Please wait a moment "
                "and try again.\n"
                'connection to server at "203.0.113.40", port 5432 failed: ERROR:  connection is '
                "insecure (try using `sslmode=require`)"
            ),
            # Supavisor's own auth_query secret lookup (used to authenticate a tenant with no static
            # user record) times out waiting for the backend, reporting a bare OperationalError
            # carrying its "(EAUTHQUERY)" code. A race in the pooler's bookkeeping, not a credential
            # rejection — transient and recovers once the secret is cached.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  (EAUTHQUERY) auth_query secret check timed out"
            ),
            # Supavisor's own credential fetch fails repeatedly and trips its internal circuit
            # breaker, rejecting new connects with a bare OperationalError carrying its
            # "(ECIRCUITBREAKER)" code. Same transient pooler-bookkeeping class as EAUTHQUERY —
            # recovers once the breaker resets — so the reconnect must catch it.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  (ECIRCUITBREAKER) failed to retrieve database credentials after multiple "
                "attempts, new connections are temporarily blocked"
            ),
            # pgcat refuses to hand out a backend when every pooled server is banned/down, reporting
            # it as SQLSTATE 58000 (psycopg's SystemError, an OperationalError) rather than the
            # Supavisor XX000 InternalError_ codes above. Transient — a banned server rejoins on a
            # passing health check or once its ban expires — so the reconnect must catch it.
            psycopg.errors.SystemError("could not get connection from the pool - AllServersDown"),
            # PgBouncer's own pool-checkout timeout: the client waits past `query_wait_timeout` for a
            # backend to free up in transaction/statement-pooling mode. PgBouncer reports this as a
            # bare "query_wait_timeout" over a raw error packet, which psycopg surfaces as
            # ProtocolViolation rather than OperationalError. Same transient pool-capacity class as
            # the pgcat/Supavisor checkout failures above; the reconnect must catch it.
            psycopg.errors.ProtocolViolation("query_wait_timeout"),
            # PgBouncer's own `idle_transaction_timeout` setting disconnects a client that leaves a
            # transaction open longer than the configured limit — exactly what our server-cursor
            # reads do between fetches during a slow delta-merge. Same bare error-packet shape as
            # `query_wait_timeout` above, so psycopg surfaces it as ProtocolViolation rather than the
            # `IdleInTransactionSessionTimeout` Postgres itself raises for the server-side timeout
            # (already covered by the type check); same transient class, so the reconnect must catch it.
            psycopg.errors.ProtocolViolation("idle transaction timeout"),
            # PgBouncer's own `client_idle_timeout` setting disconnects a client that is not inside
            # a transaction and has gone longer than the configured limit without a statement in
            # flight — exactly what the offset-chunking fallback's autocommit connection does
            # between pages while the destination's slow delta-merge runs. Same bare error-packet
            # shape as `query_wait_timeout`/`idle transaction timeout` above; same transient class,
            # so the reconnect must catch it.
            psycopg.errors.ProtocolViolation("client_idle_timeout"),
            # psycopg's own message when `PQconnectStart` reports the connection BAD before the
            # handshake begins and libpq has no server-reported error text to attach — a purely
            # local pre-handshake failure (e.g. the worker briefly out of file descriptors), not a
            # server-side rejection. Transient; the reconnect must catch it.
            psycopg.OperationalError("connection is bad: no error details available"),
            # Neon's compute-side walsender loses connectivity to a safekeeper (the storage-tier
            # peer holding the WAL) and surfaces it as a generic XX000 InternalError_, not the
            # libpq/Supavisor signatures above. Transient — a safekeeper failover or network blip —
            # so the reconnect must catch it. Hostname/port are volatile and excluded from the match.
            psycopg.errors.InternalError_(
                "[walsender] Failed to read WAL (req_lsn=0/1000000, len=8192): failed to connect to "
                "safekeeper-1.cell-1.us-east-1.aws.neon.tech:6401 to fetch WAL: poll error: connection "
                'to server at "safekeeper-1.cell-1.us-east-1.aws.neon.tech" (203.0.113.10), port 6401 '
                "failed: server closed the connection unexpectedly"
            ),
            # A TCP proxy fronting the actual backend (a public endpoint over a private-network
            # database) reports a failed connect to its own upstream as a bare FATAL error. The
            # proxy itself answered; the backend behind it was momentarily unreachable. Transient —
            # the reconnect must catch it rather than letting it escape and fail the whole sync.
            psycopg.OperationalError(
                'connection failed: connection to server at "203.0.113.5", port 5432 failed: '
                "FATAL:  failed to connect to upstream 10.0.0.2:5432"
            ),
            # A Neon-style proxy refuses a connect because the branch's compute endpoint has no
            # primary assigned yet — a brief failover/promotion window, not a permanent
            # customer-facing restriction. Transient; the reconnect must catch it rather than
            # letting it escape and fail the whole sync.
            psycopg.OperationalError(
                'connection failed: connection to server at "203.0.113.5", port 5432 failed: '
                "FATAL:  no primary available for branch ep-cool-branch-12345678"
            ),
            # PlanetScale Postgres refuses a connect because the branch currently has no
            # running member to serve it — the same failover/scaling-window shape as Neon's
            # "no primary available for branch" above. Transient; the reconnect must catch it
            # rather than letting it escape and fail the whole sync.
            psycopg.OperationalError(
                'connection failed: connection to server at "203.0.113.5", port 6432 failed: '
                "FATAL:  no running members available for branch abc123def456"
            ),
            # A bare TCP RST at connect time — something on the path (a firewall, load balancer, or
            # the server itself) actively killed an otherwise-reachable connection, unlike the
            # permanent "Connection refused"/"Connection timed out" siblings. Transient; the
            # reconnect must catch it rather than letting it escape and fail the whole sync.
            psycopg.OperationalError(
                'connection failed: connection to server at "203.0.113.5", port 5432 failed: '
                "Connection reset by peer\n\tIs the server running on that host and accepting "
                "TCP/IP connections?"
            ),
        ],
    )
    def test_connection_dropped_errors_are_detected(self, error):
        assert _is_connection_dropped_error(error) is True

    @pytest.mark.parametrize(
        "error",
        [
            psycopg.errors.SerializationFailure("could not serialize access due to conflict with recovery"),
            psycopg.errors.QueryCanceled("statement timeout"),
            psycopg.OperationalError("password authentication failed for user"),
            # Initial-connect failures embed "connection to server …" but are
            # permanent — they must not be misclassified as a recoverable drop.
            psycopg.OperationalError(
                'connection to server at "10.0.0.1" failed: FATAL: password authentication failed'
            ),
            psycopg.errors.UniqueViolation("duplicate key value violates unique constraint"),
            ValueError("server conn crashed?"),
            Exception("server conn crashed?"),
            # A genuine XX000 internal error that isn't the Supavisor pooler drop must stay
            # non-recoverable — the InternalError_ match is scoped to the known pooler codes
            # ("(EDBHANDLEREXITED)" / "(ECHECKOUTRETRIES)"), not every XX000.
            psycopg.errors.InternalError_("XX000: internal error: something went wrong"),
            # The Supavisor authenticated-state match is scoped to the ":closed" socket-drop reason.
            # Any other "Internal error (authenticated): ..." reason could be a permanent pooler or
            # protocol failure that must surface immediately, so it must NOT be treated as a drop.
            psycopg.errors.InternalError_("Internal error (authenticated): :protocol_error"),
            # libpq's bare English "Connection refused" is a permanent wrong-host/port
            # misconfiguration (non-retryable in source.py) and must NOT be confused with Supavisor's
            # transient Erlang-tuple "{:error, :econnrefused}" — broadening the match to a plain
            # "refused" substring would wrongly retry it.
            psycopg.OperationalError('connection to server at "10.0.0.1", port 5432 failed: Connection refused'),
            # A "connection is bad" failure that *does* carry a server-reported detail is a genuine,
            # permanent rejection — only the "no error details available" variant (a purely local,
            # pre-handshake failure) is transient, so the match must not broaden to the bare prefix.
            psycopg.OperationalError("connection is bad: FATAL: password authentication failed"),
            # Supavisor reuses the "(ECIRCUITBREAKER)" code for a distinct, permanent condition: its
            # own circuit breaker tripped by repeated authentication failures against a tenant, not
            # the transient pooler-bookkeeping variant ("failed to retrieve database credentials")
            # kept retryable above. Broadening the match to the bare code would wrongly retry a
            # deterministic credential rejection — see `get_non_retryable_errors` in source.py.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  (ECIRCUITBREAKER) too many authentication failures, new connections are "
                "temporarily blocked"
            ),
        ],
    )
    def test_unrelated_errors_are_not_detected(self, error):
        assert _is_connection_dropped_error(error) is False

    def test_connect_timeout_is_not_a_mid_stream_drop(self):
        # A connect-time timeout is not a mid-stream drop, so the discovery/validation path
        # (which uses `_is_connection_dropped_error`) keeps failing fast on it.
        assert _is_connection_dropped_error(psycopg.errors.ConnectionTimeout("connection timeout expired")) is False


class TestDroppedOrConnectTimeout:
    @pytest.mark.parametrize(
        "error",
        [
            # Every mid-stream drop the base predicate already recognises stays recognised.
            psycopg.OperationalError("consuming input failed: SSL connection has been closed unexpectedly"),
            psycopg.OperationalError("server closed the connection unexpectedly"),
            psycopg.errors.ProtocolViolation("server conn crashed?"),
            # The new case: the read-path reconnect that bootstraps offset-chunking recovery times
            # out establishing the socket. Transient — the source was reachable moments earlier.
            psycopg.errors.ConnectionTimeout("connection timeout expired"),
            # A hot standby that hasn't yet reached a consistent recovery point refuses the
            # reconnect with SQLSTATE 57P03 (cannot_connect_now). Transient — it starts accepting
            # connections once recovery completes — so the offset-chunking reconnect must retry it
            # in-process instead of failing the whole activity.
            psycopg.OperationalError(
                'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
                "FATAL:  the database system is not yet accepting connections "
                "DETAIL:  Consistent recovery state has not been yet reached."
            ),
            # Sibling 57P03 refusals while the source is booting / crash-recovering.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  the database system is starting up"
            ),
            # The mirror-image 57P03 refusal at shutdown: a smart/fast shutdown in progress refuses
            # new connections the same way a not-yet-started server does. Transient — the source
            # accepts connections again once it restarts — so the offset-chunking reconnect must
            # retry it in-process instead of failing the whole activity.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  the database system is shutting down"
            ),
            # A proxy/pooler in front of the source refusing a connect attempt during its own brief
            # internal hiccup — no SQLSTATE-mapped subclass, no lifecycle wording. Transient — a
            # fresh connect after a short backoff succeeds once the outage clears — so it must be
            # recognised here too instead of burning the whole activity's retry budget.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  service temporarily unavailable'
            ),
            # This worker's process-wide (EMFILE) or system-wide (ENFILE) file-descriptor table is
            # full while opening the socket for a fresh connect. Transient on our side of the wire —
            # a descriptor frees the moment another connection/cursor in this worker closes — so the
            # connect retry must recover instead of failing the whole activity on the first blip.
            OSError(errno.EMFILE, "Too many open files"),
            OSError(errno.ENFILE, "Too many open files in system"),
        ],
    )
    def test_transient_connect_path_errors_are_retryable(self, error):
        assert _is_dropped_or_connect_timeout(error) is True

    @pytest.mark.parametrize(
        "error",
        [
            psycopg.OperationalError(
                'connection to server at "10.0.0.1" failed: FATAL: password authentication failed'
            ),
            # A statement timeout is not a connect timeout — it must not be absorbed here.
            psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
            # A standby started with hot_standby=off refuses every connection permanently — it reads
            # "not accepting connections" (no "yet") with DETAIL "Hot standby mode is disabled". It
            # must NOT be treated as a transient server-startup refusal, so it fails fast to the
            # non-retryable classification rather than burning the in-process reconnect budget.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  the database system is not accepting connections "
                "DETAIL:  Hot standby mode is disabled."
            ),
            # An unrelated OSError must not be absorbed just because OSError is now one of the
            # caught types — only the EMFILE/ENFILE fd-exhaustion errno is retryable.
            OSError(errno.ENOSPC, "No space left on device"),
        ],
    )
    def test_permanent_and_non_connect_errors_are_not_retryable(self, error):
        assert _is_dropped_or_connect_timeout(error) is False


class TestIsConnectionLimitError:
    @pytest.mark.parametrize(
        "error",
        [
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  sorry, too many clients already"
            ),
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  remaining connection slots are reserved for roles with the SUPERUSER attribute"
            ),
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                'FATAL:  too many connections for role "reader"'
            ),
            # Supabase's Supavisor session-mode pooler refuses a new connection once every client
            # slot is in use. A plain OperationalError (not the XX000 pooler-drop class), so it must
            # be recognised here for the in-process connect retry to recover from it.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  (EMAXCONNSESSION) max clients reached in session mode - max clients are limited to pool_size: 15"
            ),
            # Supavisor's instance-wide sibling of EMAXCONNSESSION: the pooler's total client-facing
            # connection count (across every tenant) hit its own cap, not just this tenant's pool.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 6543 failed: '
                "FATAL:  (EMAXCONN) max client connections reached, limit: 200"
            ),
            # A pooler (PgBouncer-style) that caches an upstream login failure reveals the limit on
            # the first query as a ProtocolViolation, not an OperationalError — it must still be
            # recognised so the discovery retry recovers instead of surfacing it as captured noise.
            psycopg.errors.ProtocolViolation(
                "server login has been failing, cached error: remaining connection slots are "
                "reserved for roles with the SUPERUSER attribute (server_login_retry)"
            ),
            # PgBouncer's own instance-wide max_client_conn refusal — the exact message seen in
            # production against a Supabase pooler. Distinct literal from Supavisor's EMAXCONN
            # variant above, so it needs its own substring match.
            psycopg.OperationalError(
                'connection failed: connection to server at "10.0.0.1", port 6543 failed: '
                "FATAL:  no more connections allowed (max_client_conn)"
            ),
            # Odyssey's per-user pool limit. Seen on the rollback after a failed best-effort
            # `SET statement_timeout`, where an unrecognised message masked the real cause.
            psycopg.OperationalError(
                "odyssey: c0a1b2c3d4e5f: too many active clients for user (pool_size for user "
                "reader.analytics reached 15)"
            ),
        ],
    )
    def test_connection_limit_errors_are_detected(self, error):
        assert _is_connection_limit_error(error) is True
        assert _is_dropped_or_connect_timeout(error) is True

    @pytest.mark.parametrize(
        "error",
        [
            # A connection that was established then dropped is a different class — not a limit.
            psycopg.OperationalError("server closed the connection unexpectedly"),
            psycopg.OperationalError(
                'connection to server at "10.0.0.1" failed: FATAL: password authentication failed'
            ),
            psycopg.errors.QueryCanceled("statement timeout"),
            ValueError("sorry, too many clients already"),
        ],
    )
    def test_unrelated_errors_are_not_detected(self, error):
        assert _is_connection_limit_error(error) is False


class TestRaiseIfSetupConnectionBroken:
    """A connection dropped mid-discovery must surface as a retryable error, not the masked
    `ProgrammingError: Explicit commit() forbidden within a Transaction context` that psycopg's
    implicit `with connection:` exit-commit raises when a savepoint teardown leaks the
    transaction-nesting counter on a no-longer-OK connection."""

    def test_broken_connection_raises_retryable_dropped_error(self):
        connection = mock.MagicMock()
        connection.broken = True
        connection._num_transactions = 0

        with pytest.raises(psycopg.OperationalError) as exc_info:
            _raise_if_setup_connection_broken(cast(Any, connection))

        # Classified as a transient drop, so the activity keeps retrying...
        assert _is_connection_dropped_error(exc_info.value) is True
        # ...and the message is not matched by any NonRetryableErrors substring.
        message = str(exc_info.value)
        assert not any(key in message for key in PostgresSource().get_non_retryable_errors())

    def test_leaked_transaction_counter_raises_retryable_dropped_error(self):
        # A drop while psycopg was entering/leaving a probe's transaction() block leaves the
        # nesting counter incremented without flipping `broken` — the exact state (`INERROR`,
        # not BAD) that made the exit-commit raise the masked ProgrammingError in production.
        connection = mock.MagicMock()
        connection.broken = False
        connection._num_transactions = 1

        with pytest.raises(psycopg.OperationalError) as exc_info:
            _raise_if_setup_connection_broken(cast(Any, connection))

        assert _is_connection_dropped_error(exc_info.value) is True
        message = str(exc_info.value)
        assert not any(key in message for key in PostgresSource().get_non_retryable_errors())

    def test_healthy_connection_is_a_noop(self):
        connection = mock.MagicMock()
        connection.broken = False
        connection._num_transactions = 0

        # A healthy connection with no leaked transaction nesting must not raise.
        _raise_if_setup_connection_broken(cast(Any, connection))


class TestConnectWithDroppedRetry:
    @pytest.fixture
    def logger(self):
        return structlog.get_logger()

    def test_retries_dropped_connection_then_succeeds(self, logger):
        good_conn = mock.MagicMock()
        connect = mock.MagicMock(
            side_effect=[
                # The exact error surfaced in production: a mid-stream SSL EOF on
                # the reconnect that bootstraps offset-chunking recovery.
                psycopg.OperationalError("consuming input failed: SSL SYSCALL error: EOF detected"),
                psycopg.OperationalError("server closed the connection unexpectedly"),
                good_conn,
            ]
        )

        with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
            result = _connect_with_dropped_retry(connect, logger, max_attempts=5)

        assert result is good_conn
        assert connect.call_count == 3

    def test_retries_connect_timeout_then_succeeds(self, logger):
        # The exact production sequence: a mid-stream SSL drop routes into offset-chunking recovery,
        # and the reconnect that bootstraps it times out establishing the socket before succeeding.
        good_conn = mock.MagicMock()
        connect = mock.MagicMock(
            side_effect=[
                psycopg.errors.ConnectionTimeout("connection timeout expired"),
                good_conn,
            ]
        )

        with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
            result = _connect_with_dropped_retry(connect, logger, max_attempts=5)

        assert result is good_conn
        assert connect.call_count == 2

    def test_retries_connection_limit_error_then_succeeds(self, logger):
        good_conn = mock.MagicMock()
        connect = mock.MagicMock(
            side_effect=[
                # The source is momentarily at its connection limit; slots free up by a
                # later attempt, so the reconnect succeeds rather than failing the whole sync.
                # Two consecutive refusals lock in that the loop keeps retrying past one attempt.
                psycopg.OperationalError(
                    'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                    "FATAL:  sorry, too many clients already"
                ),
                psycopg.OperationalError(
                    'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                    "FATAL:  remaining connection slots are reserved for roles with the SUPERUSER attribute"
                ),
                good_conn,
            ]
        )

        with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
            result = _connect_with_dropped_retry(connect, logger, max_attempts=5)

        assert result is good_conn
        assert connect.call_count == 3

    def test_permanent_error_is_not_retried(self, logger):
        connect = mock.MagicMock(
            side_effect=psycopg.OperationalError(
                'connection to server at "10.0.0.1" failed: FATAL: password authentication failed'
            )
        )

        with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
            with pytest.raises(psycopg.OperationalError):
                _connect_with_dropped_retry(connect, logger, max_attempts=5)

        assert connect.call_count == 1

    @pytest.mark.parametrize(
        "message",
        [
            "consuming input failed: SSL SYSCALL error: EOF detected",
            # A reset on every connect (for example a firewall that resets each new connection) is
            # retried, but only up to the limit.
            'connection failed: connection to server at "203.0.113.7", port 5432 failed: Connection reset by peer',
        ],
    )
    def test_gives_up_after_max_attempts(self, logger, message):
        connect = mock.MagicMock(side_effect=psycopg.OperationalError(message))

        with patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"):
            with pytest.raises(psycopg.OperationalError):
                _connect_with_dropped_retry(connect, logger, max_attempts=3)

        assert connect.call_count == 3


class TestNextRecoveryConflictChunkSize:
    @pytest.mark.parametrize(
        "chunk_size,successive_errors,expected",
        [
            # Grace period — don't shrink on a one-off blip.
            (20_000, 1, 20_000),
            (20_000, 4, 20_000),
            # Sustained conflict → reduce.
            (20_000, 5, int(20_000 / 1.5)),
            # Never drops below the floor.
            (120, 5, _MIN_RECOVERY_CONFLICT_CHUNK_SIZE),
            (_MIN_RECOVERY_CONFLICT_CHUNK_SIZE, 5, _MIN_RECOVERY_CONFLICT_CHUNK_SIZE),
        ],
    )
    def test_chunk_size_reduction(self, chunk_size, successive_errors, expected):
        assert _next_recovery_conflict_chunk_size(chunk_size, successive_errors) == expected

    def test_converges_to_floor(self):
        chunk_size = 20_000
        for _ in range(50):
            chunk_size = _next_recovery_conflict_chunk_size(chunk_size, 5)
        assert chunk_size == _MIN_RECOVERY_CONFLICT_CHUNK_SIZE


class TestRecoveryConflictAbortError:
    def test_message_is_actionable(self):
        message = str(_recovery_conflict_abort_error(10))
        assert "conflict with recovery" in message
        assert "max_standby_streaming_delay" in message
        assert "hot_standby_feedback" in message

    def test_message_is_non_retryable(self):
        message = str(_recovery_conflict_abort_error(10))
        non_retryable = PostgresSource().get_non_retryable_errors()
        assert any(pattern in message for pattern in non_retryable.keys())


# Redshift (and other Postgres-wire engines) report `client_encoding` as the legacy alias
# `UNICODE`, which psycopg3 can't decode — it raises `NotSupportedError: codec not available in
# Python: 'UNICODE'`. We pin the client encoding to UTF8 on connect to avoid the crash.
class TestConnectForcesUtf8ClientEncoding:
    def test_connect_pins_client_encoding_to_utf8(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect"
        ) as connect_mock:
            _connect_to_postgres(
                host="redshift-cluster.example.com",
                port=5439,
                database="dev",
                user="user",
                password="password",
            )

        assert connect_mock.call_args.kwargs["options"] == FORCE_UTF8_CLIENT_ENCODING

    def test_caller_supplied_options_are_appended_after_utf8(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect"
        ) as connect_mock:
            _connect_to_postgres(
                host="db.example.com",
                port=5432,
                database="postgres",
                user="user",
                password="password",
                options="-c statement_timeout=5000",
            )

        assert connect_mock.call_args.kwargs["options"] == f"{FORCE_UTF8_CLIENT_ENCODING} -c statement_timeout=5000"


# psycopg3 resolves hostnames Python-side (`socket.getaddrinfo`) before libpq's `connect_timeout`
# applies, so a stalled resolver hangs the threaded sync activity until Temporal's
# `start_to_close_timeout` cancels it, surfacing a misleading `CancelledError`. We bound the lookup
# and hand psycopg the address via `hostaddr`.
class TestResolveHostaddrWithTimeout:
    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",  # already an IP (also the SSH-tunnel local endpoint) — nothing to resolve
            "::1",
            "[::1]",  # bracketed IPv6 literal — exercises the host.strip("[]") path in _is_ip_literal
            "/var/run/postgresql",  # Unix-socket path
            "",
        ],
    )
    def test_hosts_that_need_no_lookup_short_circuit(self, host):
        with patch("posthog.psycopg_helpers.socket.getaddrinfo") as getaddrinfo_mock:
            assert _resolve_hostaddr_with_timeout(host, 5432, 15) is None
        getaddrinfo_mock.assert_not_called()

    @pytest.mark.parametrize(
        "ipv6_routes,expected",
        [
            (True, ["2001:db8::5", "10.0.0.5"]),
            (False, ["10.0.0.5"]),
        ],
    )
    def test_resolved_hostname_returns_the_addresses_this_host_can_reach(self, ipv6_routes, expected):
        # A dual-stack host resolving to more than one address must return all of them, in order —
        # collapsing to just the first would defeat psycopg's own per-address failover. An address
        # family with no route is worse than useless though: psycopg reports only the last attempt's
        # error, so a trailing unreachable address overwrites the real one from an address that did
        # reach the server, and callers that read that message decide on the wrong error.
        addrinfo = [
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2001:db8::5", 5432)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 5432)),
        ]
        with (
            patch("posthog.psycopg_helpers.socket.getaddrinfo", return_value=addrinfo),
            patch("posthog.psycopg_helpers.has_ipv6_route", return_value=ipv6_routes),
        ):
            assert _resolve_hostaddr_with_timeout("db.example.com", 5432, 15) == expected

    def test_resolved_hostname_dedupes_repeated_addresses(self):
        # getaddrinfo can repeat an address across otherwise-distinct tuples (e.g. differing canonical
        # names); a duplicate must not produce a duplicate connection attempt.
        addrinfo = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 5432)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 5432)),
        ]
        with patch(
            "posthog.psycopg_helpers.socket.getaddrinfo",
            return_value=addrinfo,
        ):
            assert _resolve_hostaddr_with_timeout("db.example.com", 5432, 15) == ["10.0.0.5"]

    def test_genuine_resolution_failure_falls_through(self):
        # A host that doesn't resolve must return None (not raise) so psycopg connects as before and
        # its own "Name or service not known" error still reaches the non-retryable classifier.
        with patch(
            "posthog.psycopg_helpers.socket.getaddrinfo",
            side_effect=socket.gaierror(-2, "Name or service not known"),
        ):
            assert _resolve_hostaddr_with_timeout("does-not-exist.example.com", 5432, 15) is None

    @pytest.mark.parametrize(
        "resolver_result",
        [
            socket.gaierror(-2, "Name or service not known"),
            [],
        ],
    )
    def test_strict_resolution_failure_raises(self, resolver_result):
        patch_kwargs = (
            {"side_effect": resolver_result}
            if isinstance(resolver_result, BaseException)
            else {"return_value": resolver_result}
        )
        with patch("posthog.psycopg_helpers.socket.getaddrinfo", **patch_kwargs):
            with pytest.raises(psycopg.OperationalError, match="Could not resolve database host name"):
                _resolve_hostaddr_with_timeout(
                    "does-not-exist.example.com",
                    5432,
                    15,
                    fail_on_resolution_error=True,
                )

    def test_stalled_resolver_raises_fast_retryable_error(self):
        release = threading.Event()
        try:
            with patch(
                "posthog.psycopg_helpers.socket.getaddrinfo",
                side_effect=lambda *a, **k: release.wait(),
            ):
                with pytest.raises(psycopg.OperationalError) as exc_info:
                    _resolve_hostaddr_with_timeout("db.example.com", 5432, 0.1)
        finally:
            release.set()  # let the orphaned lookup thread exit

        message = str(exc_info.value)
        assert "Timed out resolving database host name" in message
        # Must stay retryable: it must not carry any of the non-retryable resolution fragments.
        assert "could not translate host name" not in message
        assert "Name or service not known" not in message

    def test_abort_check_interrupts_stalled_resolution(self):
        release = threading.Event()
        try:
            with patch(
                "posthog.psycopg_helpers.socket.getaddrinfo",
                side_effect=lambda *a, **k: release.wait(),
            ):
                with pytest.raises(RuntimeError, match="resolution canceled"):
                    _resolve_hostaddr_with_timeout(
                        "db.example.com",
                        5432,
                        15,
                        abort_check=MagicMock(side_effect=RuntimeError("resolution canceled")),
                    )
        finally:
            release.set()


# A dual-stack host (e.g. Neon) can resolve to both an IPv6 and an IPv4 address. Passing psycopg a
# single pre-resolved `hostaddr` collapses its connection attempt to just that one address, so a
# network that can't route that address family (no IPv6 egress) fails outright instead of falling
# back to the other address the way an unresolved `host` would. `_connect_to_postgres` must expand
# every resolved address into a matching-length comma-separated `host`/`hostaddr` pair so psycopg's
# own attempt loop (`Connection.connect`) still tries each one in turn.
class TestConnectToPostgresMultiAddressFailover:
    def test_expands_every_resolved_address_for_psycopg_failover(self):
        addrinfo = [
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2001:db8::1", 5432)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("203.0.113.5", 5432)),
        ]
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.settings"
            ) as mock_settings,
            patch(
                "posthog.psycopg_helpers.socket.getaddrinfo",
                return_value=addrinfo,
            ),
            patch("posthog.psycopg_helpers.has_ipv6_route", return_value=True),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect"
            ) as connect_mock,
        ):
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            _connect_to_postgres(
                host="db.example.com",
                port=5432,
                database="postgres",
                user="user",
                password="password",
            )

        assert connect_mock.call_args.kwargs["host"] == "db.example.com,db.example.com"
        assert connect_mock.call_args.kwargs["hostaddr"] == "2001:db8::1,203.0.113.5"

    def test_single_resolved_address_keeps_plain_host_and_hostaddr(self):
        addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("203.0.113.5", 5432))]
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.settings"
            ) as mock_settings,
            patch(
                "posthog.psycopg_helpers.socket.getaddrinfo",
                return_value=addrinfo,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect"
            ) as connect_mock,
        ):
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            _connect_to_postgres(
                host="db.example.com",
                port=5432,
                database="postgres",
                user="user",
                password="password",
            )

        assert connect_mock.call_args.kwargs["host"] == "db.example.com"
        assert connect_mock.call_args.kwargs["hostaddr"] == "203.0.113.5"


@frozen
class _ProductionCloud:
    getaddrinfo: MagicMock
    connect: MagicMock


class TestConnectToPostgresDialsOnlyValidatedAddresses:
    @contextmanager
    def _production_cloud(self, resolver_result: Any) -> Iterator[_ProductionCloud]:
        resolver_kwargs = (
            {"side_effect": resolver_result}
            if isinstance(resolver_result, BaseException) or callable(resolver_result)
            else {"return_value": resolver_result}
        )
        with (
            override_settings(CLOUD_DEPLOYMENT="US"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.settings"
            ) as mock_settings,
            patch("posthog.psycopg_helpers.socket.getaddrinfo", **resolver_kwargs) as getaddrinfo_mock,
            patch("posthog.psycopg_helpers.has_ipv6_route", return_value=True),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect"
            ) as connect_mock,
        ):
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            yield _ProductionCloud(getaddrinfo=getaddrinfo_mock, connect=connect_mock)

    @staticmethod
    def _connect(host: str = "db.example.com", **kwargs: Any) -> psycopg.Connection:
        return _connect_to_postgres(
            host=host, port=5432, database="postgres", user="user", password="password", **kwargs
        )

    @pytest.mark.parametrize(
        "addresses",
        [
            ("10.0.0.5", "52.1.2.3"),
            ("52.1.2.3", "169.254.169.254"),
            ("64:ff9b::169.254.169.254",),
        ],
    )
    def test_an_internal_address_anywhere_in_the_resolved_set_refuses_the_connect(
        self, addresses: tuple[str, ...]
    ) -> None:
        with self._production_cloud(addrinfo(5432, *addresses)) as cloud:
            with pytest.raises(Exception, match="Database host not allowed"):
                self._connect(team_id=999)

        cloud.connect.assert_not_called()

    @pytest.mark.parametrize(
        "resolver_result",
        [
            socket.gaierror(-2, "Name or service not known"),
            [],
        ],
    )
    def test_a_failed_lookup_refuses_the_connect_rather_than_letting_libpq_resolve(self, resolver_result: Any) -> None:
        with self._production_cloud(resolver_result) as cloud:
            with pytest.raises(Exception, match="Database host not allowed"):
                self._connect(team_id=999)

        cloud.connect.assert_not_called()

    def test_a_public_set_is_dialed_whole_with_the_hostname_kept_for_sni(self) -> None:
        with self._production_cloud(addrinfo(5432, "2600:1f18::1", "52.1.2.3")) as cloud:
            self._connect(team_id=999)

        assert cloud.connect.call_args.kwargs["host"] == "db.example.com,db.example.com"
        assert cloud.connect.call_args.kwargs["hostaddr"] == "2600:1f18::1,52.1.2.3"

    def test_an_allowlisted_team_dials_its_internal_addresses_pinned(self) -> None:
        with self._production_cloud(addrinfo(5432, "10.0.0.5")) as cloud:
            self._connect(team_id=2)

        assert cloud.connect.call_args.kwargs["host"] == "db.example.com"
        assert cloud.connect.call_args.kwargs["hostaddr"] == "10.0.0.5"

    def test_a_missing_team_fails_closed(self) -> None:
        with self._production_cloud(addrinfo(5432, "10.0.0.5")) as cloud:
            with pytest.raises(Exception, match="Database host not allowed"):
                self._connect()

        cloud.connect.assert_not_called()

    def test_an_exempt_host_whose_lookup_failed_is_left_for_libpq_to_resolve(self) -> None:
        with self._production_cloud(socket.gaierror(-2, "Name or service not known")) as cloud:
            self._connect(team_id=2)

        assert cloud.connect.call_args.kwargs["host"] == "db.example.com"
        assert "hostaddr" not in cloud.connect.call_args.kwargs

    def test_a_resolver_blip_stays_retryable(self) -> None:
        with self._production_cloud(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")) as cloud:
            with pytest.raises(psycopg.OperationalError, match="Temporary failure") as exc_info:
                self._connect(team_id=999)

        assert "Database host not allowed" not in str(exc_info.value)
        cloud.connect.assert_not_called()

    def test_a_comma_joined_host_is_refused_before_libpq_sees_it(self) -> None:
        with self._production_cloud(addrinfo(5432, "10.0.0.5")) as cloud:
            with pytest.raises(HostNotAllowedError, match="single hostname"):
                self._connect(host="10.0.0.5,x.postwh.com", team_id=999)

        cloud.getaddrinfo.assert_not_called()
        cloud.connect.assert_not_called()

    def test_an_ip_literal_host_is_dialed_as_is_without_a_lookup(self) -> None:
        with self._production_cloud(addrinfo(5432, "127.0.0.1")) as cloud:
            self._connect(host="127.0.0.1", team_id=999)

        cloud.getaddrinfo.assert_not_called()
        assert cloud.connect.call_args.kwargs["host"] == "127.0.0.1"
        assert "hostaddr" not in cloud.connect.call_args.kwargs

    def test_a_stalled_lookup_stays_a_retryable_timeout(self) -> None:
        release = threading.Event()
        try:
            with self._production_cloud(lambda *a, **k: release.wait()) as cloud:
                with pytest.raises(psycopg.OperationalError, match="Timed out resolving") as exc_info:
                    self._connect(team_id=999, connect_timeout=0)
        finally:
            release.set()

        assert "Database host not allowed" not in str(exc_info.value)
        cloud.connect.assert_not_called()


class TestPostgresSourceDialsOnlyValidatedAddresses:
    @staticmethod
    @contextmanager
    def _tunnel() -> Iterator[tuple[str, int]]:
        yield ("db.example.com", 5432)

    @contextmanager
    def _production_cloud(self, *addresses: str) -> Iterator[None]:
        addrinfo = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 5432)) for address in addresses
        ]
        with (
            override_settings(CLOUD_DEPLOYMENT="US"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.settings"
            ) as mock_settings,
            patch("posthog.psycopg_helpers.socket.getaddrinfo", return_value=addrinfo),
            patch("posthog.psycopg_helpers.has_ipv6_route", return_value=True),
            patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"),
        ):
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            yield

    def _call_postgres_source(self, team_id: int | None) -> SourceResponse:
        return postgres_source(
            tunnel=self._tunnel,
            user="u",
            password="p",
            database="db",
            sslmode="prefer",
            schema="public",
            table_names=["t"],
            should_use_incremental_field=False,
            logger=structlog.get_logger(),
            db_incremental_field_last_value=None,
            team_id=team_id,
        )

    def test_the_setup_connect_refuses_an_internal_address(self) -> None:
        with self._production_cloud("52.1.2.3", "10.0.0.5"):
            with patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect"
            ) as connect_mock:
                with pytest.raises(Exception, match="Database host not allowed"):
                    self._call_postgres_source(team_id=999)

        connect_mock.assert_not_called()

    def test_the_setup_connect_dials_the_validated_set(self) -> None:
        cursor = mock.MagicMock()
        cursor.execute.side_effect = psycopg.errors.InternalError_("XX000: internal error")
        cursor_cm = mock.MagicMock()
        cursor_cm.__enter__.return_value = cursor
        cursor_cm.__exit__.return_value = False
        connection = mock.MagicMock()
        connection.closed = False
        connection.cursor.return_value = cursor_cm
        connection.__enter__.return_value = connection
        connection.__exit__.return_value = False

        with self._production_cloud("2600:1f18::1", "52.1.2.3"):
            with patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
                return_value=connection,
            ) as connect_mock:
                with pytest.raises(psycopg.errors.InternalError_):
                    self._call_postgres_source(team_id=999)

        assert connect_mock.call_args.kwargs["host"] == "db.example.com,db.example.com"
        assert connect_mock.call_args.kwargs["hostaddr"] == "2600:1f18::1,52.1.2.3"


class TestOpenConnectionCursorFactory:
    @pytest.mark.parametrize(
        "caller_kwargs,expected_cursor_factory",
        [
            ({}, UserServerCursor),
            ({"cursor_factory": None}, UserServerCursor),
            ({"cursor_factory": psycopg.ServerCursor}, psycopg.ServerCursor),
        ],
        ids=["omitted", "none", "explicit"],
    )
    def test_the_default_cursor_refuses_binary_results(self, caller_kwargs, expected_cursor_factory):
        connect_mock = mock.MagicMock()

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            _open_connection(host="db", **caller_kwargs)

        assert connect_mock.call_args.kwargs["cursor_factory"] is expected_cursor_factory


# Transaction-mode poolers (Supabase Supavisor on :6543, PgBouncer transaction mode, AWS RDS Proxy,
# Neon's pooled endpoint) reject the libpq `options` startup parameter we send to pin
# client_encoding=UTF8 and, on the CDC path, server-side timeouts. When they do, we drop `options`
# and retry rather than failing the connection.
class TestConnectOptionsStartupParamFallback:
    @pytest.mark.parametrize(
        "message,expected",
        [
            (
                'connection to server at "1.2.3.4", port 6543 failed: FATAL:  unsupported startup parameter: options',
                True,
            ),
            (
                "connection failed: FATAL:  Feature not supported: RDS Proxy currently "
                "doesn’t support command-line options.",
                True,
            ),
            # Neon names the rejected setting after the colon, so a match on the exact
            # "parameter: options" wording above misses it and the connection never opens.
            (
                'connection to server at "1.2.3.4", port 5432 failed: ERROR:  unsupported startup '
                "parameter in options: statement_timeout. Please use unpooled connection or remove "
                "this parameter from the startup package.",
                True,
            ),
            (
                'connection to server at "1.2.3.4", port 5432 failed: ERROR:  unsupported startup '
                "parameter in options: idle_in_transaction_session_timeout.",
                True,
            ),
            ("password authentication failed for user", False),
            ("server closed the connection unexpectedly", False),
        ],
    )
    def test_detects_options_unsupported_message(self, message, expected):
        assert _is_options_startup_param_unsupported(psycopg.OperationalError(message)) is expected

    def test_non_operational_error_is_not_matched(self):
        assert _is_options_startup_param_unsupported(ValueError("unsupported startup parameter: options")) is False

    def test_retries_without_options_when_pooler_rejects_it(self):
        good_conn = mock.MagicMock()
        connect_mock = mock.MagicMock(
            side_effect=[
                psycopg.OperationalError("FATAL:  unsupported startup parameter: options"),
                good_conn,
            ]
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            result = _open_connection(host="db", options=FORCE_UTF8_CLIENT_ENCODING)

        assert result is good_conn
        assert connect_mock.call_count == 2
        # First attempt carries options, retry drops it entirely.
        assert connect_mock.call_args_list[0].kwargs["options"] == FORCE_UTF8_CLIENT_ENCODING
        assert "options" not in connect_mock.call_args_list[1].kwargs

    def test_does_not_retry_when_no_options_were_sent(self):
        connect_mock = mock.MagicMock(
            side_effect=psycopg.OperationalError("FATAL:  unsupported startup parameter: options")
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            with pytest.raises(psycopg.OperationalError):
                _open_connection(host="db")

        assert connect_mock.call_count == 1

    def test_unrelated_operational_error_is_not_retried(self):
        connect_mock = mock.MagicMock(side_effect=psycopg.OperationalError("password authentication failed for user"))

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            with pytest.raises(psycopg.OperationalError):
                _open_connection(host="db", options=FORCE_UTF8_CLIENT_ENCODING)

        assert connect_mock.call_count == 1

    def test_retry_failure_is_not_chained_to_options_error(self):
        # When the options-less retry fails for a real reason (wrong password), that error must not
        # carry the recovered "options unsupported" error as its context — the chained context
        # otherwise surfaces in error tracking and masks the genuine, already-classified cause.
        connect_mock = mock.MagicMock(
            side_effect=[
                psycopg.OperationalError(
                    "FATAL:  Feature not supported: RDS Proxy currently doesn’t support command-line options."
                ),
                psycopg.OperationalError("FATAL:  The password that was provided for the role postgres is wrong."),
            ]
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            with pytest.raises(psycopg.OperationalError) as exc_info:
                _open_connection(host="db", options=FORCE_UTF8_CLIENT_ENCODING)

        assert connect_mock.call_count == 2
        assert "The password that was provided for the role" in str(exc_info.value)
        assert exc_info.value.__context__ is None


class TestInvalidSSLNegotiationResponse:
    @pytest.mark.parametrize(
        "message,expected",
        [
            ("received invalid response to SSL negotiation: I", True),
            (
                'connection to server at "1.2.3.4", port 41667 failed: received invalid response to SSL negotiation: I',
                True,
            ),
            ("server does not support SSL, but SSL was required", False),
            ("SSL error: tlsv1 alert no application protocol", False),
            ("password authentication failed for user", False),
        ],
    )
    def test_detects_invalid_ssl_negotiation_message(self, message, expected):
        assert _is_invalid_ssl_negotiation_response(psycopg.OperationalError(message)) is expected

    @pytest.mark.parametrize(
        "message",
        [
            "received invalid response to SSL negotiation: I",
            "SSL error: certificate verify failed",
            "SSL error: tlsv13 alert certificate required",
        ],
    )
    def test_ssl_mentioning_errors_are_not_wrapped_as_ssl_required(self, message):
        # require_ssl=True, and the message mentions SSL, but the server does speak TLS here. It must
        # surface raw so get_non_retryable_errors can give an accurate message, not the misleading
        # SSLRequiredError "enable SSL on your server".
        connect_mock = mock.MagicMock(side_effect=psycopg.OperationalError(message))
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            with pytest.raises(psycopg.OperationalError) as exc_info:
                _connect_to_postgres(
                    host="db", port=41667, database="railway", user="postgres", password="x", require_ssl=True
                )
        assert not isinstance(exc_info.value, SSLRequiredError)
        assert message in str(exc_info.value)

    def test_tls_options_replace_the_unverified_defaults(self):
        connect_mock = mock.MagicMock()
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            _connect_to_postgres(
                host="db",
                port=5432,
                database="db",
                user="postgres",
                password="x",
                require_ssl=True,
                tls=TLSOptions(verify=True, verify_hostname=True, ca_certificate="CA PEM"),
            )

        kwargs = connect_mock.call_args.kwargs
        assert kwargs["sslmode"] == "verify-full"
        # A cancel request on the open connection reads the authority file again.
        assert Path(kwargs["sslrootcert"]).read_text() == "CA PEM"
        assert "tls" not in kwargs

    def test_genuine_unsupported_ssl_still_raises_ssl_required(self):
        connect_mock = mock.MagicMock(
            side_effect=psycopg.OperationalError("server does not support SSL, but SSL was required")
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            with pytest.raises(SSLRequiredError):
                _connect_to_postgres(
                    host="db", port=5432, database="db", user="postgres", password="x", require_ssl=True
                )

    @pytest.mark.parametrize(
        "message",
        [
            "SSL connection has been closed unexpectedly",
            "SSL SYSCALL error: EOF detected",
        ],
    )
    def test_transient_ssl_drop_is_not_wrapped_as_ssl_required(self, message):
        # require_ssl=True, but the message is a transient TLS drop (pooler/firewall idle cull,
        # failover, network blip) — it must surface raw so the connect-retry / Temporal can treat
        # it as retryable, not as the non-retryable SSLRequiredError, which would permanently stop
        # the sync with a misleading "enable SSL on your server" message.
        connect_mock = mock.MagicMock(
            side_effect=psycopg.OperationalError(
                f'connection failed: connection to server at "10.0.0.1", port 5432 failed: {message}'
            )
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            connect_mock,
        ):
            with pytest.raises(psycopg.OperationalError) as exc_info:
                _connect_to_postgres(
                    host="db", port=5432, database="db", user="postgres", password="x", require_ssl=True
                )
        assert not isinstance(exc_info.value, SSLRequiredError)


class TestStatementTimeoutAsNonRetryable:
    @pytest.mark.parametrize(
        "should_use_incremental_field,incremental_field,expected_substr",
        [
            # Incremental syncs map the timeout to a non-retryable QueryTimeoutException.
            (True, "updated_at", "updated_at"),
            # Full-table syncs stay retryable so a fresh re-sync can reorder rows; we only
            # short-circuit incremental reads.
            (False, None, None),
        ],
    )
    def test_statement_timeout_mapping(self, should_use_incremental_field, incremental_field, expected_substr):
        result = _statement_timeout_as_non_retryable(
            psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
            should_use_incremental_field=should_use_incremental_field,
            incremental_field=incremental_field,
        )
        if expected_substr is None:
            assert result is None
        else:
            assert isinstance(result, QueryTimeoutException)
            assert expected_substr in str(result)

    @pytest.mark.parametrize(
        "error",
        [
            psycopg.errors.ProtocolViolation("server conn crashed?"),
            psycopg.OperationalError("server closed the connection unexpectedly"),
            psycopg.errors.SerializationFailure("due to conflict with recovery"),
            Exception("canceling statement due to statement timeout"),
        ],
    )
    def test_non_statement_timeout_errors_are_not_mapped(self, error):
        assert (
            _statement_timeout_as_non_retryable(
                error,
                should_use_incremental_field=True,
                incremental_field="updated_at",
            )
            is None
        )


@pytest.mark.usefixtures("server_cursor_path")
class TestServerCursorStatementTimeout:
    """The main server-cursor streaming path in `get_rows` must not leak a raw,
    retryable QueryCanceled when a FETCH hits the statement_timeout — it must map
    to a non-retryable QueryTimeoutException for incremental syncs (mirroring the
    offset-chunking and windowed paths). A full-table read stays retryable so a fresh
    re-sync can reorder rows safely, but must still carry a message the customer can act
    on rather than psycopg's raw text.
    """

    class _Cursor:
        def __init__(self, fetch_error: BaseException | None):
            self._fetch_error = fetch_error
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, *args, **kwargs):
            return None

        def fetchmany(self, _n: int):
            if self._fetch_error is not None:
                raise self._fetch_error
            return []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, fetch_error: BaseException):
            self._fetch_error = fetch_error
            self.autocommit = False
            self.closed = False
            # Real psycopg connections expose `broken`; the setup path probes it via
            # `_raise_if_setup_connection_broken`, so the fake must carry it too.
            self.broken = False
            self.adapters = mock.Mock()

        def cursor(self, *args, **kwargs):
            # A named cursor (`name=...`) is the streaming server cursor that must
            # raise the timeout; the unnamed setup cursor stays benign.
            return TestServerCursorStatementTimeout._Cursor(self._fetch_error if "name" in kwargs else None)

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _run(self, *, should_use_incremental_field: bool, fetch_error: BaseException):
        from contextlib import contextmanager

        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=self._Connection(fetch_error)),
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(None)),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=should_use_incremental_field,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=datetime(2026, 6, 15, tzinfo=UTC)
                if should_use_incremental_field
                else None,
                team_id=1,
                incremental_field="updated_at" if should_use_incremental_field else None,
                incremental_field_type=IncrementalFieldType.Timestamp if should_use_incremental_field else None,
            )
            list(cast(Iterable[Any], response.items()))

    _SERVER_TIMEOUT = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    _CLIENT_DEADLINE = ClientDeadlineExceededError(660)

    @pytest.mark.parametrize(
        "should_use_incremental_field,fetch_error,expected_exception,expected_substr",
        [
            # Incremental syncs map the FETCH timeout to a non-retryable QueryTimeoutException.
            (True, _SERVER_TIMEOUT, QueryTimeoutException, "updated_at"),
            # Full-table syncs have no stable ORDER BY, so they stay retryable to let a fresh
            # re-sync reorder rows rather than giving up — with a message that names the fix.
            (False, _SERVER_TIMEOUT, Exception, "incremental replication"),
            # The client deadline reports a server that stopped answering, so it must reach the
            # activity unchanged for both sync types, and never as the permanent index advice.
            (True, _CLIENT_DEADLINE, ClientDeadlineExceededError, CLIENT_DEADLINE_ERROR),
            (False, _CLIENT_DEADLINE, ClientDeadlineExceededError, CLIENT_DEADLINE_ERROR),
        ],
    )
    def test_statement_timeout_handling(
        self, should_use_incremental_field, fetch_error, expected_exception, expected_substr
    ):
        with pytest.raises(expected_exception) as exc_info:
            self._run(should_use_incremental_field=should_use_incremental_field, fetch_error=fetch_error)
        if expected_substr is not None:
            assert expected_substr in str(exc_info.value)


@pytest.mark.usefixtures("server_cursor_path")
class TestServerCursorCloseStatementTimeout:
    """Closing the `get_rows` generator (the sync finished, or the activity was cancelled) tears
    down the open server cursor; that teardown round-trip can itself hit the statement_timeout and
    raise QueryCanceled. It must be swallowed so close() completes cleanly — re-raising it (or
    mapping it to a non-retryable QueryTimeoutException) masks the real outcome and floods error
    tracking with phantom statement timeouts.
    """

    class _Cursor:
        def __init__(self, *, named: bool):
            self._named = named
            self._yielded = False
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, *args, **kwargs):
            return None

        def fetchmany(self, _n: int):
            # Yield one chunk once so the generator suspends at the yield inside the
            # `with cursor` block, then report end-of-rows on the next call.
            if self._yielded:
                return []
            self._yielded = True
            return [(1,)]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            # Only the named server cursor's close round-trip trips the timeout, and
            # only while the generator is being closed (GeneratorExit unwinding).
            if self._named and any(isinstance(a, GeneratorExit) for a in args):
                raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
            return False

    class _Connection:
        def __init__(self):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()

        def cursor(self, *args, **kwargs):
            return TestServerCursorCloseStatementTimeout._Cursor(named="name" in kwargs)

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _open(self, *, should_use_incremental_field: bool) -> tuple[Generator[Any], Any]:
        from contextlib import contextmanager

        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        connection = self._Connection()
        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=connection),
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(named=False)),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=should_use_incremental_field,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=datetime(2026, 6, 15, tzinfo=UTC)
                if should_use_incremental_field
                else None,
                team_id=1,
                incremental_field="updated_at" if should_use_incremental_field else None,
                incremental_field_type=IncrementalFieldType.Timestamp if should_use_incremental_field else None,
            )
            gen = cast(Generator[Any], response.items())
            next(gen)  # one chunk; generator now suspended at the yield inside `with cursor`
            return gen, connection

    @pytest.mark.parametrize("should_use_incremental_field", [True, False])
    def test_close_swallows_statement_timeout(self, should_use_incremental_field):
        gen, connection = self._open(should_use_incremental_field=should_use_incremental_field)
        # close() must not raise — neither the raw QueryCanceled nor a converted
        # QueryTimeoutException should escape teardown.
        gen.close()
        assert connection.closed


class TestGetRowsSkipsServerCursorForDuckDB:
    """DuckDB/duckgres-backed Postgres-wire engines don't implement `DECLARE CURSOR`, nor the
    `pg_catalog.pg_cursors` check psycopg's ServerCursor runs before it — opening a named cursor
    against one raises a `Catalog Error: Table with name pg_cursors does not exist!`. `get_rows`
    must route these connections through the plain-cursor offset-chunking path instead.
    """

    class _Cursor:
        def __init__(self, rows: list[tuple[Any, ...]]):
            self._rows = rows
            self._fetched = False
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, *args, **kwargs):
            return None

        def fetchall(self):
            if self._fetched:
                return []
            self._fetched = True
            return self._rows

        def fetchmany(self, _n: int):
            raise AssertionError("a server-side cursor FETCH must not run against a duckdb connection")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, rows: list[tuple[Any, ...]]):
            self._rows = rows
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()

        def cursor(self, *args, **kwargs):
            if "name" in kwargs:
                raise AssertionError("get_rows must not open a named/server-side cursor against a duckdb connection")
            return TestGetRowsSkipsServerCursorForDuckDB._Cursor(self._rows)

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def test_duckdb_connection_reads_via_offset_chunking(self):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        connection = self._Connection(rows=[(1,)])

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=connection),
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(rows=[(1,)])),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=True),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            tables = list(cast(Iterable[Any], response.items()))

        assert len(tables) == 1
        assert tables[0].to_pylist() == [{"id": 1}]


class TestOffsetChunkingConnectRecoveryConflict:
    """A recovery conflict raised by the connect itself in the offset-chunking fallback — a hot
    standby cancelling the new connection's startup with "conflict with recovery" — must be retried
    in-process, not escape `get_rows`. It surfaces as a SerializationFailure when the standby cancels
    a chunk read, but as a plain OperationalError ("connection failed: ... conflict with recovery")
    when it cancels the connection's own startup — the latter bypassed the loop's SerializationFailure
    handler and failed the whole sync.
    """

    _RECOVERY_CONFLICT = "canceling statement due to conflict with recovery"
    # psycopg wraps a startup-time cancel as a plain OperationalError with no SQLSTATE-mapped subclass.
    _CONNECT_RECOVERY_CONFLICT = (
        'connection failed: connection to server at "localhost", port 5432 failed: '
        "FATAL:  canceling statement due to conflict with recovery"
    )

    class _NamedCursor:
        def __init__(self):
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, *args, **kwargs):
            # The initial server-cursor read on a read replica hits the recovery conflict, which
            # routes get_rows into the offset-chunking fallback.
            raise psycopg.errors.SerializationFailure("canceling statement due to conflict with recovery")

        def fetchmany(self, _n):
            return []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _OffsetCursor:
        # Unnamed client cursor used by the offset-chunking path; yields no rows so the loop ends.
        def __init__(self):
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, *args, **kwargs):
            return None

        def fetchall(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()

        def cursor(self, *args, **kwargs):
            if "name" in kwargs:
                return TestOffsetChunkingConnectRecoveryConflict._NamedCursor()
            # Unnamed setup cursor (metadata probes are patched out) stays benign.
            return mock.MagicMock()

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    @pytest.mark.parametrize(
        "connect_error",
        [
            psycopg.errors.SerializationFailure(_RECOVERY_CONFLICT),
            psycopg.OperationalError(_CONNECT_RECOVERY_CONFLICT),
        ],
    )
    def test_recovery_conflict_on_offset_chunking_connect_is_retried_in_process(self, connect_error):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = [PostgreSQLColumn(name="id", data_type="integer", nullable=False)]
        fake_table.__contains__ = mock.Mock(return_value=False)

        connection = self._Connection()
        connect_calls = {"n": 0}

        def connect_side_effect(*args, **kwargs):
            connect_calls["n"] += 1
            # Calls 1 (setup) and 2 (catalog re-read before streaming) succeed. The keyset read's
            # first connect hits the recovery conflict twice before succeeding.
            if connect_calls["n"] in (3, 4):
                raise connect_error
            return connection

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", side_effect=connect_side_effect) as connect_mock,
            patch(f"{module}.UserServerCursor", side_effect=lambda _conn: self._OffsetCursor()),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=True),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=1000, fetch_rows=1000)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
            patch(f"{module}.time.sleep"),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            # Before the fix the connect-time conflict escaped offset_chunking and raised here.
            list(cast(Iterable[Any], response.items()))

        # 1 setup + 1 catalog re-read + 3 keyset-read connects (2 conflicts + 1 success).
        assert connect_mock.call_count == 5


class TestOffsetChunkingConnectTimeout:
    """The reconnect that bootstraps offset-chunking recovery can time out establishing the socket
    (`ConnectionTimeout: connection timeout expired`). That's transient — the source was reachable
    moments earlier — so it must be retried in-process, not escape `get_rows` and get misclassified
    as the non-retryable "connection timeout expired" by `get_non_retryable_errors`.
    """

    def test_connect_timeout_on_offset_chunking_connect_is_retried_in_process(self):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = [PostgreSQLColumn(name="id", data_type="integer", nullable=False)]
        fake_table.__contains__ = mock.Mock(return_value=False)

        # Reuse the connect-conflict scaffolding: the named server cursor raises a recovery conflict
        # to route get_rows into offset-chunking; the unnamed cursor then yields no rows.
        connection = TestOffsetChunkingConnectRecoveryConflict._Connection()
        connect_calls = {"n": 0}

        def connect_side_effect(*args, **kwargs):
            connect_calls["n"] += 1
            # Calls 1 (setup) and 2 (catalog re-read before streaming) succeed. The keyset read's
            # first connect times out twice before succeeding.
            if connect_calls["n"] in (3, 4):
                raise psycopg.errors.ConnectionTimeout("connection timeout expired")
            return connection

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", side_effect=connect_side_effect) as connect_mock,
            patch(
                f"{module}.UserServerCursor",
                side_effect=lambda _conn: TestOffsetChunkingConnectRecoveryConflict._OffsetCursor(),
            ),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=True),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=1000, fetch_rows=1000)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
            patch(f"{module}.time.sleep"),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            # Before the fix the connect-time timeout escaped offset_chunking and raised here.
            list(cast(Iterable[Any], response.items()))

        # 1 setup + 1 catalog re-read + 3 keyset-read connects (2 timeouts + 1 success).
        assert connect_mock.call_count == 5


class TestStreamingConnectionDeadlines:
    class _PageCursor(TestOffsetChunkingConnectRecoveryConflict._OffsetCursor):
        def execute(self, *args, **kwargs):
            raise ClientDeadlineExceededError(660)

    class _Connection(TestOffsetChunkingConnectRecoveryConflict._Connection):
        def __init__(self, setup_cursor: Any):
            super().__init__()
            self._setup_cursor = setup_cursor
            self.server_cursor_factory: Any = None

        def cursor(self, *args, **kwargs):
            return self._setup_cursor

    def _source(self, page_cursor: type, *, count_error: Exception | None = None) -> SourceResponse:
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = [PostgreSQLColumn(name="id", data_type="integer", nullable=False)]
        fake_table.__contains__ = mock.Mock(return_value=False)

        def execute(query: Any, *args: Any, **kwargs: Any) -> None:
            if count_error is not None and "COUNT(*)" in str(query):
                raise count_error

        setup_cursor = mock.MagicMock()
        setup_cursor.__enter__.return_value = setup_cursor
        setup_cursor.connection.broken = False
        setup_cursor.connection.closed = False
        setup_cursor.execute.side_effect = execute
        self.connection = self._Connection(setup_cursor)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with ExitStack() as stack:
            self.connect_mock = stack.enter_context(patch(f"{module}.psycopg.connect", return_value=self.connection))
            for target, value in {
                "_get_table": fake_table,
                "_is_read_replica": False,
                "_is_duckdb_connection": False,
                "_get_primary_keys": ["id"],
                "_is_partitioned_table": False,
                "_get_table_chunk_size": _TableChunking(batch_rows=1000, fetch_rows=1000),
                "_role_subject_to_rls": False,
                "_get_partition_settings": None,
                "_explain_query": None,
                "_estimated_row_count": 4321,
            }.items():
                stack.enter_context(patch(f"{module}.{target}", return_value=value))
            stack.enter_context(patch(f"{module}.UserServerCursor", side_effect=lambda _conn: page_cursor()))
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            list(cast(Iterable[Any], response.items()))
        return response

    def test_keyset_page_deadline_ends_the_attempt_without_an_in_process_retry(self):
        with pytest.raises(ClientDeadlineExceededError):
            self._source(self._PageCursor)

        # 1 setup + 1 catalog re-read + 1 keyset read. A retry on the same silent server would hold
        # the worker for one more deadline each time.
        assert self.connect_mock.call_count == 3
        assert self.connection.closed is True

    def test_every_connection_gets_the_connect_and_tcp_limits_and_the_deadline_cursor(self):
        self._source(TestOffsetChunkingConnectRecoveryConflict._OffsetCursor)

        for call in self.connect_mock.call_args_list:
            assert call.kwargs["connect_timeout"] == 15
            assert {name: call.kwargs[name] for name in _TCP_LIVENESS_KWARGS} == _TCP_LIVENESS_KWARGS
        assert self.connection.server_cursor_factory is _STREAM_SERVER_CURSOR

    def test_full_table_count_past_its_deadline_reports_the_catalog_estimate(self):
        response = self._source(
            TestOffsetChunkingConnectRecoveryConflict._OffsetCursor,
            count_error=ClientDeadlineExceededError(UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS),
        )

        assert response.rows_to_sync == 4321


def _fake_column(name: str):
    column = mock.Mock()
    column.name = name
    return column


class TestChunkedRereadAfterRecoveryConflict:
    """A read replica cancelling the initial read with "conflict with recovery" routes `get_rows`
    into a chunked re-read. Paging by LIMIT/OFFSET is only correct when the query orders its rows:
    a full-table read has no ORDER BY, so every page is a fresh scan Postgres may return in a
    different order, which both repeats and drops rows. Such a read must page by seeking past the
    last primary key it read, and must refuse to page at all when it cannot.

    `_Scan` rotates an unordered result per statement to model that freedom deterministically.
    """

    _CONFLICT = "canceling statement due to conflict with recovery"
    _PARTITION = ChildPartition(
        oid=1, schema="public", name="companies_2026", partbound="FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')"
    )
    _ROWS: list[tuple[int, ...]] = [(1,), (2,), (3,), (4,), (5,), (6,)]
    # An xmin read projects the cursor ahead of the row. One bulk load gives every row the same
    # cursor, and the trailing row sits below the window a resumed page still has to apply.
    _XMIN_ROWS: list[tuple[int, ...]] = [(200, 1), (200, 2), (200, 3), (200, 4), (200, 5), (200, 6), (50, 7)]
    _XMIN_BOUNDS = XminBounds(lower=100, upper=300, ceiling_xid8=300, num_wraparound=0, wraparound_or_range=False)

    class _Scan:
        def __init__(self, rows: list[tuple[Any, ...]]):
            self._rows = rows
            self._statements = 0
            self.limits: list[int] = []
            self.lock_timeout_before_each_page = False
            self._lock_timeout_due = True

        def take_lock_timeout(self) -> bool:
            if not self.lock_timeout_before_each_page:
                return False
            due, self._lock_timeout_due = self._lock_timeout_due, not self._lock_timeout_due
            return due

        def rows_for(self, totally_ordered: bool) -> list[tuple[Any, ...]]:
            if totally_ordered:
                return sorted(self._rows)
            self._statements += 1
            pivot = self._statements % len(self._rows)
            return self._rows[pivot:] + self._rows[:pivot]

    class _PageCursor:
        def __init__(self, scan, column_names: list[str], column_type: str, error: BaseException | None = None):
            self.description = [_fake_column(name) for name in column_names]
            self._scan = scan
            self._column_type = column_type
            self._error = error
            self._result: list[tuple[Any, ...]] = []

        def execute(self, query, *args, **kwargs):
            if self._error is not None:
                raise self._error
            text = query.as_string()
            if "LIMIT" in text and "EXPLAIN" not in text and self._scan.take_lock_timeout():
                raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
            # Only an ORDER BY that reaches the primary key is total. Anything short of it leaves
            # rows tied, and each page is its own statement, so the pages overlap and skip.
            rows = self._scan.rows_for('"id"' in text.partition("ORDER BY")[2])
            window = re.search(r"xmin::text::bigint >= (\d+) AND xmin::text::bigint < (\d+)", text)
            if window:
                rows = [row for row in rows if int(window.group(1)) <= row[0] < int(window.group(2))]
            seek = re.search(r"\) > \(([^)]*)\)", text)
            if seek:
                raw_seek_value = seek.group(1).split(", ")[-1]
                seek_value = raw_seek_value.strip("'") if self._column_type == "text" else int(raw_seek_value)
                rows = [row for row in rows if row[-1] > seek_value]
            offset = re.search(r"OFFSET (\d+)", text)
            if offset:
                rows = rows[int(offset.group(1)) :]
            limit = re.search(r"LIMIT (\d+)", text)
            if limit:
                self._scan.limits.append(int(limit.group(1)))
            self._result = rows[: int(limit.group(1))] if limit else rows

        def fetchall(self):
            return self._result

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _NamedCursor:
        def __init__(self, rows_before_conflict: int, scan, column_names: list[str]):
            self.description = [_fake_column(name) for name in column_names]
            self._pending = scan.rows_for(True)[:rows_before_conflict]

        def execute(self, *args, **kwargs):
            return None

        def fetchmany(self, _n):
            if self._pending:
                page, self._pending = self._pending, []
                return page
            raise psycopg.errors.SerializationFailure(TestChunkedRereadAfterRecoveryConflict._CONFLICT)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, named_cursor):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()
            self._named_cursor = named_cursor

        def cursor(self, *args, **kwargs):
            if "name" in kwargs:
                return self._named_cursor
            return mock.MagicMock()

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _read_ids(
        self,
        *,
        should_use_incremental_field: bool,
        rows_before_conflict: int,
        primary_keys: list[str] | None = None,
        nullable_value: bool | str = False,
        has_id_column: bool = False,
        has_duplicate_pks: bool = False,
        is_xmin: bool = False,
        activity_attempt: int = 1,
        resumable_source_manager: Any = None,
        pages_to_take: int | None = None,
        arrow_schema: pa.Schema | None = None,
        column_type: str = "integer",
        chunking: _TableChunking | None = None,
        lock_timeout_before_each_page: bool = False,
        page_error: BaseException | None = None,
        is_duckdb: bool = False,
        child_partitions: list[ChildPartition] | None = None,
        partition_strategy: PartitionStrategy | None = None,
        parent_primary_key: list[str] | None = None,
        text_ids: list[str] | None = None,
        worker_deaths: int = 0,
    ) -> list[int | str]:
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = arrow_schema or pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        # `nullable` is annotated `bool`, but `_get_table` really does pass the
        # information_schema "YES"/"NO" string for a table. That mismatch is the bug under test,
        # so the fake has to reproduce it rather than respect the annotation.
        fake_table.columns = [
            PostgreSQLColumn(name="id", data_type=column_type, nullable=nullable_value)  # type: ignore[arg-type]
        ]
        fake_table.__contains__ = mock.Mock(return_value=has_id_column)

        rows: list[tuple[Any, ...]] = list(self._XMIN_ROWS if is_xmin else self._ROWS)
        if column_type == "text":
            rows = [(text_id,) for text_id in text_ids] if text_ids else [(str(row[0]),) for row in rows]
        # `get_rows` inserts `_ph_xmin` ahead of the discovered columns, matching the SELECT.
        column_names = [XMIN_PROJECTED_COLUMN, "id"] if is_xmin else ["id"]
        scan = self._Scan(list(rows))
        scan.lock_timeout_before_each_page = lock_timeout_before_each_page
        self.last_scan = scan
        connection = self._Connection(self._NamedCursor(rows_before_conflict, scan, column_names))

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=connection),
            patch(
                f"{module}.UserServerCursor",
                side_effect=lambda _conn: self._PageCursor(scan, column_names, column_type, page_error),
            ),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=True),
            patch(f"{module}._is_duckdb_connection", return_value=is_duckdb),
            patch(f"{module}._get_primary_keys", return_value=primary_keys),
            patch(f"{module}._has_duplicate_primary_keys", return_value=has_duplicate_pks),
            patch(f"{module}._is_partitioned_table", return_value=child_partitions is not None),
            patch(f"{module}.list_child_partitions", return_value=child_partitions or []),
            patch(f"{module}._parent_primary_key", return_value=parent_primary_key),
            patch(f"{module}.get_partition_strategy", return_value=partition_strategy),
            patch(
                f"{module}._get_table_chunk_size",
                return_value=chunking or _TableChunking(batch_rows=2, fetch_rows=2),
            ),
            patch(f"{module}._get_rows_to_sync", return_value=len(rows)),
            patch(f"{module}._capture_xmin_ceiling", return_value=self._XMIN_BOUNDS),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
            patch(f"{module}.time.sleep"),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=should_use_incremental_field,
                incremental_field="id" if should_use_incremental_field else None,
                incremental_field_type=IncrementalFieldType.Integer if should_use_incremental_field else None,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=0 if should_use_incremental_field else None,
                team_id=1,
                is_xmin=is_xmin,
                activity_attempt=activity_attempt,
                worker_deaths=worker_deaths,
                resumable_source_manager=resumable_source_manager,
            )
            self.last_response = response
            if pages_to_take == 0:
                return []
            pages = cast(Iterator[Any], iter(cast(Iterable[Any], response.items())))
            ids: list[int | str] = []
            taken = 0
            for table in pages:
                ids.extend(row["id"] for row in table.to_pylist())
                taken += 1
                if pages_to_take is not None and taken >= pages_to_take:
                    # Abandon the walk the way a draining worker does, at the yield.
                    pages.close()  # type: ignore[attr-defined]
                    break
            return ids

    @pytest.mark.parametrize(
        "should_use_incremental_field,rows_before_conflict,nullable_value,primary_keys,has_id_column",
        [
            (False, 0, False, ["id"], False),
            (False, 0, "NO", ["id"], False),
            (False, 0, "NO", None, True),
            (True, 2, False, ["id"], False),
        ],
        ids=[
            "declared_key_with_boolean_nullable",
            "declared_key_with_information_schema_nullable_string",
            "assumed_id_that_is_unique_and_not_null",
            "incremental_read_is_ordered_by_its_cursor",
        ],
    )
    def test_chunked_reread_yields_every_row_exactly_once(
        self, should_use_incremental_field, rows_before_conflict, nullable_value, primary_keys, has_id_column
    ):
        # `_get_table` reports nullability as a bool for a materialised view but as the
        # information_schema "YES"/"NO" string for a table, and "NO" is truthy. Reading it naively
        # made every real table look nullable, which disabled seeking for the whole fleet. The
        # assumed-`id` case is here so a gate that rejects every fallback key cannot pass either.
        ids = self._read_ids(
            should_use_incremental_field=should_use_incremental_field,
            rows_before_conflict=rows_before_conflict,
            primary_keys=primary_keys,
            nullable_value=nullable_value,
            has_id_column=has_id_column,
        )

        assert sorted(ids) == [row[0] for row in self._ROWS]

    def test_xmin_reread_seeks_past_the_cursor_and_the_key(self):
        # One bulk load shares a single xmin, so ordering on the cursor alone leaves the whole
        # table tied. Row 7 is below the window, so a page that drops the predicate surfaces it.
        ids = self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            is_xmin=True,
        )

        assert sorted(ids) == [1, 2, 3, 4, 5, 6]

    def test_xmin_reread_that_times_out_is_non_retryable(self):
        # The replica canceled the server cursor with a recovery conflict, and the chunked re-read
        # then hit the statement timeout as well. A whole-activity retry would re-read into the same
        # replica, so the error must be the non-retryable one that names the replica settings.
        with pytest.raises(QueryTimeoutException) as exc_info:
            self._read_ids(
                should_use_incremental_field=False,
                rows_before_conflict=0,
                primary_keys=["id"],
                is_xmin=True,
                page_error=psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
            )

        assert "max_standby_streaming_delay" in str(exc_info.value)
        assert type(exc_info.value).__name__ in PostgresSource().get_non_retryable_errors()

    def test_retried_full_refresh_seeks_instead_of_reopening_the_cursor(self):
        # The first attempt re-raised past its first row, so a second server cursor conflicts at the
        # same place. The named cursor here would raise again after two rows; the seek never opens it.
        ids = self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=2,
            primary_keys=["id"],
            activity_attempt=2,
        )

        assert sorted(ids) == [row[0] for row in self._ROWS]

    @pytest.mark.parametrize(
        "rows_before_conflict,nullable_value,has_id_column,has_duplicate_pks",
        [
            (0, False, False, False),
            (2, False, False, False),
            (0, True, True, False),
            (0, "YES", True, False),
            (0, "NO", True, True),
        ],
        ids=[
            "no_key_at_all",
            "no_key_at_all_after_rows_written",
            "assumed_id_is_nullable",
            "assumed_id_is_nullable_as_information_schema_string",
            "assumed_id_has_duplicates",
        ],
    )
    def test_full_refresh_without_a_seekable_key_fails_non_retryably(
        self, rows_before_conflict, nullable_value, has_id_column, has_duplicate_pks
    ):
        # No declared key, so the assumed `id` only qualifies once proven unique and NOT NULL.
        with pytest.raises(Exception) as exc_info:
            self._read_ids(
                should_use_incremental_field=False,
                rows_before_conflict=rows_before_conflict,
                primary_keys=None,
                nullable_value=nullable_value,
                has_id_column=has_id_column,
                has_duplicate_pks=has_duplicate_pks,
            )

        message = str(exc_info.value)
        assert "no key that can resume a canceled read" in message
        assert any(fragment in message for fragment in PostgresSource().get_non_retryable_errors())
        # The response is built before the read runs, so it exists even though draining raised. A
        # table with no seekable key has no position to hand another pod.
        assert self.last_response.supports_resume is False

    def test_an_abandoned_walk_does_not_checkpoint_the_page_it_parked_on(self):
        # The ordering rule, and the reason the checkpoint sits after the yield rather than next to
        # the `last_key` advance. A draining worker stops pulling mid-table, so the source parks at a
        # yield holding a page the consumer never took. Publishing that page's key would have the
        # next attempt seek past rows nothing wrote — and a resume appends rather than re-reading, so
        # those rows are gone for good.
        manager = MagicMock()
        manager.can_resume.return_value = False

        self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            activity_attempt=2,
            resumable_source_manager=manager,
            pages_to_take=1,
        )

        assert manager.save_state.call_count == 0
        # The walk never reached the end, so the next pod must still resume rather than start over.
        manager.clear_state.assert_not_called()

    def test_a_completed_walk_checkpoints_each_taken_page_then_clears(self):
        manager = MagicMock()
        manager.can_resume.return_value = False

        self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            activity_attempt=2,
            resumable_source_manager=manager,
        )

        assert manager.save_state.call_count > 0
        # The table is fully read, so the next scheduled sync starts at the top, not mid-table.
        manager.clear_state.assert_called_once()

    @pytest.mark.parametrize(
        "child_partitions,parent_primary_key,seeks",
        [
            (None, None, True),
            ([_PARTITION], ["id"], True),
            ([_PARTITION], None, False),
        ],
        ids=["plain_table", "partitioned_parent_with_declared_key", "partitioned_parent_with_children_only_key"],
    )
    def test_a_seeking_run_reports_that_it_can_resume(self, child_partitions, parent_primary_key, seeks):
        manager = MagicMock()
        manager.can_resume.return_value = False

        # The fake replica cancels a server cursor at once, so a run that does not seek ends there.
        with nullcontext() if seeks else pytest.raises(Exception, match="no key that can resume"):
            self._read_ids(
                should_use_incremental_field=False,
                rows_before_conflict=0,
                primary_keys=["id"],
                activity_attempt=2,
                resumable_source_manager=manager,
                child_partitions=child_partitions,
                parent_primary_key=parent_primary_key,
            )

        assert self.last_response.supports_resume is seeks

    @pytest.mark.parametrize(
        "kwargs,reason",
        [
            ({"should_use_incremental_field": True, "primary_keys": ["id"]}, "incremental_sync"),
            ({"should_use_incremental_field": False, "is_xmin": True, "primary_keys": ["id"]}, "xmin_sync"),
        ],
        ids=["incremental", "xmin"],
    )
    def test_a_run_that_cannot_seek_never_reports_resume(self, kwargs, reason):
        # `supports_resume` defaults to True on SourceResponse, so every one of these has to be set
        # down explicitly or the pipeline treats the run as resumable and suppresses its table reset.
        manager = MagicMock()
        manager.can_resume.return_value = False

        self._read_ids(
            rows_before_conflict=0,
            activity_attempt=2,
            resumable_source_manager=manager,
            **kwargs,
        )

        assert self.last_response.supports_resume is False

    @pytest.mark.parametrize(
        "kwargs,expected",
        [
            ({"should_use_incremental_field": True, "primary_keys": ["id"]}, True),
            ({"should_use_incremental_field": True, "primary_keys": ["id"], "is_duckdb": True}, False),
            ({"should_use_incremental_field": True, "primary_keys": ["id"], "child_partitions": []}, False),
            (
                {
                    "should_use_incremental_field": True,
                    "primary_keys": ["id"],
                    "child_partitions": [ChildPartition(oid=1, schema="public", name="orders_p1", partbound="")],
                    "partition_strategy": PartitionStrategy(strategy="r", key_columns=("id",)),
                },
                False,
            ),
            ({"should_use_incremental_field": False, "primary_keys": ["id"]}, False),
            ({"should_use_incremental_field": False, "primary_keys": None}, False),
            ({"should_use_incremental_field": False, "is_xmin": True, "primary_keys": ["id"]}, False),
        ],
        ids=[
            "incremental_one_server_cursor",
            "incremental_duckdb_offset_pages",
            "incremental_partitioned_windows",
            "incremental_per_child_partition",
            "full_refresh_keyset",
            "full_refresh_no_seekable_key",
            "xmin",
        ],
    )
    def test_only_one_ordered_statement_claims_ascending_for_the_whole_run(
        self, kwargs: dict[str, Any], expected: bool
    ) -> None:
        # The claim is set when the response is built, so no page is read here.
        self._read_ids(rows_before_conflict=0, pages_to_take=0, **kwargs)

        assert self.last_response.sort_mode == ("asc" if expected else None)

    def test_a_text_primary_key_seeks_but_never_checkpoints(self):
        # The collation decision. Ordering a text key is stable within one process, so the in-process
        # seek keeps working, but a checkpoint would have that ordering assumption hold across a
        # deploy instead of across minutes.
        manager = MagicMock()
        manager.can_resume.return_value = False

        self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            activity_attempt=2,
            resumable_source_manager=manager,
            arrow_schema=pa.schema([pa.field("id", pa.string())]),
            column_type="text",
        )

        assert self.last_response.supports_resume is False
        assert manager.save_state.call_count == 0

    def test_the_first_attempt_seeks_and_checkpoints(self):
        # A full load pages and checkpoints from its first attempt, so a drained worker resumes
        # rather than restarting the read.
        manager = MagicMock()
        manager.can_resume.return_value = False

        self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            activity_attempt=1,
            resumable_source_manager=manager,
        )

        assert self.last_response.supports_resume is True
        assert manager.save_state.call_count > 0

    def test_an_incremental_run_does_not_seek(self):
        # Seeking is the full-load path only. An incremental run already resumes from its watermark,
        # and seeking it would read the table twice.
        manager = MagicMock()
        manager.can_resume.return_value = False

        self._read_ids(
            should_use_incremental_field=True,
            rows_before_conflict=2,
            primary_keys=["id"],
            activity_attempt=1,
            resumable_source_manager=manager,
        )

        assert self.last_response.supports_resume is False

    def test_a_resumed_run_seeks_past_the_persisted_checkpoint(self):
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = KeysetResumeState(last_key=2, last_keys=[2])

        ids = self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            activity_attempt=1,
            resumable_source_manager=manager,
        )

        # Rows at or below the checkpoint are never re-read, which is what makes a resumed load
        # append-safe: the pipeline appends after batch 0 rather than overwriting.
        assert ids and all(isinstance(row_id, int) and row_id > 2 for row_id in ids)

    # One id column measures 16 bytes, so a 40-byte budget holds two rows per batch.
    _TWO_ROW_BUDGET = 40

    def test_a_seek_page_never_asks_for_more_than_the_measured_page_size(self):
        with patch.object(batching, "EXTRACT_BATCH_MAX_BYTES", self._TWO_ROW_BUDGET):
            ids = self._read_ids(
                should_use_incremental_field=False,
                rows_before_conflict=0,
                primary_keys=["id"],
                chunking=_TableChunking(batch_rows=6, fetch_rows=4),
            )

        assert ids == [row[0] for row in self._ROWS]
        # A page of the 6-row batch size would hold the whole table in one statement.
        assert self.last_scan.limits[0] == 4
        assert max(self.last_scan.limits) == 4
        # Once a page shows what a row weighs, a page holds no more than one batch budget.
        assert self.last_scan.limits[-1] == 2

    @parameterized.expand(
        [
            ("seek_walk_halves_its_pages", False, 2),
            # A LIMIT/OFFSET walk starts again from the first row and scans its offset on every page.
            ("offset_walk_keeps_its_pages", True, 4),
        ]
    )
    def test_page_size_after_a_worker_death(self, _name, should_use_incremental_field, expected_limit):
        ids = self._read_ids(
            should_use_incremental_field=should_use_incremental_field,
            rows_before_conflict=0,
            primary_keys=["id"],
            chunking=_TableChunking(batch_rows=6, fetch_rows=4),
            worker_deaths=1,
        )

        assert ids == [row[0] for row in self._ROWS]
        assert max(self.last_scan.limits) == expected_limit

    def test_one_wide_row_does_not_shrink_the_seek_pages(self):
        text_ids = ["a", "b", "c" + "x" * 200, "d", "e", "f"]

        with patch.object(batching, "EXTRACT_BATCH_MAX_BYTES", 300):
            ids = self._read_ids(
                should_use_incremental_field=False,
                rows_before_conflict=0,
                primary_keys=["id"],
                arrow_schema=pa.schema([pa.field("id", pa.string())]),
                column_type="text",
                text_ids=text_ids,
                chunking=_TableChunking(batch_rows=6, fetch_rows=2),
            )

        assert ids == text_ids
        assert set(self.last_scan.limits) == {2}

    def test_a_batch_that_ends_inside_a_page_checkpoints_its_own_last_row(self):
        # The first page reads rows 1 to 4, and the byte budget closes the first batch after row 2.
        # A checkpoint on the read position would resume past rows 3 and 4, which nothing wrote.
        manager = MagicMock()
        manager.can_resume.return_value = False

        with patch.object(batching, "EXTRACT_BATCH_MAX_BYTES", self._TWO_ROW_BUDGET):
            ids = self._read_ids(
                should_use_incremental_field=False,
                rows_before_conflict=0,
                primary_keys=["id"],
                resumable_source_manager=manager,
                chunking=_TableChunking(batch_rows=6, fetch_rows=4),
                pages_to_take=2,
            )

        assert ids == [1, 2, 3, 4]
        assert [saved.args[0] for saved in manager.save_state.call_args_list] == [
            KeysetResumeState(last_key=2, last_keys=[2])
        ]

    def test_a_lock_timeout_on_every_page_does_not_exhaust_the_retries_of_a_long_walk(self):
        ids = self._read_ids(
            should_use_incremental_field=False,
            rows_before_conflict=0,
            primary_keys=["id"],
            chunking=_TableChunking(batch_rows=1, fetch_rows=1),
            lock_timeout_before_each_page=True,
        )

        assert ids == [row[0] for row in self._ROWS]


class TestCheckKeysetPagePlan:
    """The signal that says whether widening the seek is safe for a table."""

    @pytest.mark.parametrize(
        "plan,warns,estimated_rows",
        [
            ("Limit  (cost=0.29..8.31 rows=2)\n  ->  Index Scan using companies_pkey on companies", False, None),
            ("Limit\n  ->  Index Only Scan using companies_pkey on companies", False, None),
            # A row filter pulled the planner onto another index, so the page cannot read in key
            # order and sorts the matched set — once per page, not once per load.
            ("Limit\n  ->  Sort  (cost=1.0..2.0)\n        ->  Index Scan using idx_status", True, None),
            ("Limit\n  ->  Incremental Sort\n        ->  Index Scan using idx_status", True, None),
            # The key's index was not used at all.
            ("Limit\n  ->  Seq Scan on companies  (cost=0.00..1.00)", True, None),
            # On a small table a seq scan and a sort are the planner's correct choice, not a trap.
            (
                "Limit  (cost=1.1..1.1 rows=4)\n  ->  Sort  (cost=1.1..1.1 rows=4)\n"
                "        ->  Seq Scan on companies  (cost=0.00..1.05 rows=4)",
                False,
                None,
            ),
            ("Limit  (rows=1000)\n  ->  Seq Scan on companies  (rows=99999)", False, None),
            ("Limit  (rows=1000)\n  ->  Seq Scan on companies  (rows=100000)", True, 100000),
            # The page limit sits on the outer node, so the table size has to come from the largest estimate.
            (
                "Limit  (cost=90.0..90.1 rows=1000)\n  ->  Sort  (cost=90.0..95.0 rows=2500000)\n"
                "        ->  Seq Scan on companies  (cost=0.00..40.0 rows=2500000)",
                True,
                2500000,
            ),
            (
                "Limit  (cost=0.57..72.17 rows=300)\n  ->  Merge Append  (cost=0.57..242.84 rows=2500000)\n"
                "        Sort Key: sb.id, sb.created_at\n"
                "        ->  Index Only Scan using sb_1_pkey on sb_1  (cost=0.28..128.15 rows=1250000)\n"
                "        ->  Index Only Scan using sb_2_pkey on sb_2  (cost=0.28..104.53 rows=1250000)",
                False,
                None,
            ),
        ],
        ids=[
            "index_scan",
            "index_only_scan",
            "sort",
            "incremental_sort",
            "seq_scan",
            "small_table_seq_scan_and_sort",
            "just_below_threshold",
            "at_threshold",
            "large_table_sort",
            "partitioned_parent_merge_append",
        ],
    )
    def test_warns_only_when_the_page_is_not_an_index_scan_in_key_order(self, plan, warns, estimated_rows):
        cursor = mock.MagicMock()
        cursor.fetchall.return_value = [(line,) for line in plan.split("\n")]
        logger = mock.MagicMock()

        _check_keyset_page_plan(cursor, sql.SQL("SELECT 1"), logger)  # type: ignore[arg-type]

        assert logger.warning.called is warns
        if warns:
            assert f"estimated_rows={estimated_rows}" in logger.warning.call_args.args[0]

    def test_swallows_an_explain_failure(self):
        # Diagnostics must never fail the page that follows.
        cursor = mock.MagicMock()
        cursor.execute.side_effect = psycopg.errors.InsufficientPrivilege("nope")
        logger = mock.MagicMock()

        _check_keyset_page_plan(cursor, sql.SQL("SELECT 1"), logger)  # type: ignore[arg-type]

        assert logger.warning.called is False


class TestSafeCloseConnection:
    def test_none_is_a_noop(self):
        # The offset-chunking path can reach a teardown handler with no connection (a connect that
        # raised before assigning), so closing None must not raise.
        _safe_close_connection(None)

    def test_already_closed_is_a_noop(self):
        connection = mock.Mock()
        connection.closed = True
        _safe_close_connection(connection)
        connection.close.assert_not_called()

    def test_open_connection_is_closed(self):
        connection = mock.Mock()
        connection.closed = False
        _safe_close_connection(connection)
        connection.close.assert_called_once()


class TestPostgresSourceForPipelineSchemaResolution:
    @pytest.fixture
    def source(self):
        return PostgresSource()

    def _make_inputs(self, schema_name: str):
        return mock.MagicMock(
            schema_id="00000000-0000-0000-0000-000000000000",
            schema_name=schema_name,
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            team_id=1,
            logger=mock.MagicMock(),
        )

    def _make_config(self, schema: str | None = None):
        return mock.MagicMock(
            user="u",
            password="p",
            database="db",
            schema=schema,
        )

    def _make_schema_model(
        self,
        name: str,
        schema_metadata: dict | None = None,
        source_model=None,
        sync_type_config: dict | None = None,
        s3_folder_name: str | None = None,
    ):
        schema = mock.MagicMock()
        schema.name = name
        schema.id = "00000000-0000-0000-0000-000000000000"
        schema.is_cdc = False
        schema.cdc_mode = None
        schema.initial_sync_complete = True
        schema.enabled_columns = None
        schema.chunk_size_override = None
        schema.schema_metadata = schema_metadata
        schema.sync_type_config = sync_type_config or {}
        schema.s3_folder_name = s3_folder_name
        # MagicMock auto-attrs are truthy; pin the property to what the real model would resolve
        # (resolution itself is covered by warehouse_sources test_models).
        schema.resolved_s3_folder_name = s3_folder_name
        schema.source = source_model or mock.MagicMock()
        return schema

    def test_dotted_schema_name_without_metadata_routes_to_correct_source_schema(self, source):
        # Repro: row created before this PR has name="poblic.example_table" and no schema_metadata.
        # source_for_pipeline must not fall through to config.schema or "public" — that produces
        # `SELECT FROM "public"."poblic.example_table"`, an undefined relation.
        schema_model = self._make_schema_model("poblic.example_table", schema_metadata=None)
        inputs = self._make_inputs("poblic.example_table")
        config = self._make_config(schema=None)

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source"
            ) as postgres_source_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            objects_mock.select_related.return_value.get.return_value = schema_model
            postgres_source_mock.return_value = mock.MagicMock()

            source.source_for_pipeline(config, MagicMock(), inputs)

            assert postgres_source_mock.called, "postgres_source was not invoked"
            kwargs = postgres_source_mock.call_args.kwargs
            assert kwargs["schema"] == "poblic", f"expected schema='poblic', got {kwargs['schema']!r}"
            assert kwargs["table_names"] == ["example_table"], (
                f"expected table_names=['example_table'], got {kwargs['table_names']!r}"
            )

    @pytest.mark.parametrize(
        "reset_pipeline,delta_revive_required,cleared",
        [(False, None, False), (True, None, True), (False, "corrupt-log", True)],
        ids=["steady_state_keeps_it", "reset_clears_it", "delta_revive_clears_it"],
    )
    def test_a_rebuild_of_the_table_clears_the_checkpoint(self, source, reset_pipeline, delta_revive_required, cleared):
        # Both rebuilds empty the Delta table, and the pipeline skips its own reset whenever it can
        # resume. A checkpoint surviving either one has the read restart mid-table and append into an
        # empty table, losing every row below the checkpoint with no error. The revive case has no
        # MySQL equivalent, which only clears on a reset.
        schema_model = self._make_schema_model("public.example_table")
        schema_model.delta_revive_required = delta_revive_required
        inputs = self._make_inputs("public.example_table")
        inputs.reset_pipeline = reset_pipeline
        config = self._make_config(schema=None)
        manager = MagicMock()

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source"
            ) as postgres_source_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            objects_mock.select_related.return_value.get.return_value = schema_model
            postgres_source_mock.return_value = mock.MagicMock()

            source.source_for_pipeline(config, manager, inputs)

        assert manager.clear_state.called is cleared

    def test_schema_metadata_wins_over_dotted_name_inference(self, source):
        # Metadata is the source of truth — explicit pin always beats name-splitting.
        schema_model = self._make_schema_model(
            "weird.name",
            schema_metadata={"source_schema": "real_schema", "source_table_name": "real_table"},
        )
        inputs = self._make_inputs("weird.name")
        config = self._make_config(schema=None)

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source"
            ) as postgres_source_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            objects_mock.select_related.return_value.get.return_value = schema_model
            postgres_source_mock.return_value = mock.MagicMock()

            source.source_for_pipeline(config, MagicMock(), inputs)
            kwargs = postgres_source_mock.call_args.kwargs
            assert kwargs["schema"] == "real_schema"
            assert kwargs["table_names"] == ["real_table"]

    def test_s3_folder_name_drives_response_name_so_delta_writes_to_legacy_path(self, source):
        # After `consolidate_postgres_legacy_rows` renames `example_table` → `public.example_table`,
        # the row carries `s3_folder_name="example_table"`. `validate_schema_and_update_table` uses
        # that key for `url_pattern`, so `SourceResponse.name` MUST also derive from the storage key
        # — otherwise Delta files land at `.../public__example_table/` while `DataWarehouseTable.url_pattern`
        # points at `.../example_table/` and HogQL reads from an empty location.
        from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention

        schema_model = self._make_schema_model(
            "public.example_table",
            schema_metadata={"source_schema": "public", "source_table_name": "example_table"},
            s3_folder_name="example_table",
        )
        inputs = self._make_inputs("public.example_table")
        config = self._make_config(schema=None)

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source"
            ) as postgres_source_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            response = mock.MagicMock()
            objects_mock.select_related.return_value.get.return_value = schema_model
            postgres_source_mock.return_value = response

            source.source_for_pipeline(config, MagicMock(), inputs)

            assert response.name == NamingConvention.normalize_identifier("example_table"), (
                f"response.name must derive from s3_folder_name to keep Delta writes anchored to the "
                f"legacy folder; got {response.name!r}"
            )

    def test_response_name_uses_schema_name_when_no_storage_key(self, source):
        # New (non-migrated) rows have no s3_folder_name — response.name falls back to the row's
        # current name so the Delta path matches `url_pattern` (also derived from the row's name).
        from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention

        schema_model = self._make_schema_model(
            "poblic.new_table",
            schema_metadata={"source_schema": "poblic", "source_table_name": "new_table"},
            sync_type_config={},
        )
        inputs = self._make_inputs("poblic.new_table")
        config = self._make_config(schema=None)

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source"
            ) as postgres_source_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            response = mock.MagicMock()
            objects_mock.select_related.return_value.get.return_value = schema_model
            postgres_source_mock.return_value = response

            source.source_for_pipeline(config, MagicMock(), inputs)

            assert response.name == NamingConvention.normalize_identifier("poblic.new_table")

    def test_unqualified_name_falls_back_to_config_schema(self, source):
        # Legacy row "example_table" with no metadata + config.schema="public" → ("public", "example_table").
        schema_model = self._make_schema_model("example_table", schema_metadata=None)
        inputs = self._make_inputs("example_table")
        config = self._make_config(schema="public")

        with (
            mock.patch(
                "products.warehouse_sources.backend.models.external_data_schema.ExternalDataSchema.objects"
            ) as objects_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.postgres_source"
            ) as postgres_source_mock,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.source_requires_ssl",
                return_value=False,
            ),
            mock.patch.object(source, "make_ssh_tunnel_func", return_value=lambda: None),
        ):
            objects_mock.select_related.return_value.get.return_value = schema_model
            postgres_source_mock.return_value = mock.MagicMock()

            source.source_for_pipeline(config, MagicMock(), inputs)
            kwargs = postgres_source_mock.call_args.kwargs
            assert kwargs["schema"] == "public"
            assert kwargs["table_names"] == ["example_table"]

    def test_validate_credentials_for_access_method_allows_blank_schema_for_warehouse_imports(self, source):
        # Multi-schema parity: warehouse mode now accepts blank `schema` (browse-all) just like
        # direct mode. Each `ExternalDataSchema` row pins its own `(schema, table)` in metadata.
        config = source.parse_config(
            {
                "host": "localhost",
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "",
            }
        )

        with mock.patch.object(source, "validate_credentials", return_value=(True, None)) as validate_credentials:
            valid, error = source.validate_credentials_for_access_method(config, team_id=1, access_method="warehouse")

        assert valid is True
        assert error is None
        validate_credentials.assert_called_once_with(config, 1, schema_name=None, api_version=None, require_ssl=False)

    def test_validate_credentials_for_access_method_allows_blank_schema_for_direct_queries(self, source):
        config = source.parse_config(
            {
                "host": "localhost",
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "",
            }
        )

        with mock.patch.object(source, "validate_credentials", return_value=(True, None)) as validate_credentials:
            valid, error = source.validate_credentials_for_access_method(config, team_id=1, access_method="direct")

        assert valid is True
        assert error is None
        validate_credentials.assert_called_once_with(config, 1, schema_name=None, api_version=None, require_ssl=False)


class TestNewSourceRequiresSSL:
    def _config(self, ssh_tunnel: dict | None = None):
        return PostgresSource().parse_config(
            {
                "host": "localhost",
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
                **({"ssh_tunnel": ssh_tunnel} if ssh_tunnel else {}),
            }
        )

    def test_plain_connection_requires_ssl(self):
        assert new_source_requires_ssl(self._config()) is True

    @pytest.mark.parametrize("require_tls,expected", [(True, True), (False, False)])
    def test_ssh_tunnel_can_opt_out_of_ssl(self, require_tls, expected):
        config = self._config(
            {
                "enabled": True,
                "host": "bastion.example.com",
                "port": "22",
                "auth": {"selection": "password", "username": "tunnel", "password": "tunnel"},
                "require_tls": {"enabled": require_tls},
            }
        )
        assert new_source_requires_ssl(config) is expected


class TestValidateCredentialsErrorMapping:
    @pytest.fixture
    def source(self):
        return PostgresSource()

    @pytest.fixture
    def config(self, source):
        return source.parse_config(
            {
                "host": "db.example.com",
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
            }
        )

    @pytest.mark.parametrize(
        "error_msg, expected",
        [
            (
                'connection failed: connection to server at "1.2.3.4", port 5432 failed: '
                "error received from server in SCRAM exchange: Wrong password",
                "The database rejected the username or password. Check the user and password for this source and try again.",
            ),
            (
                'connection failed: connection to server at "1.2.3.4", port 5432 failed: '
                "FATAL:  the database system is starting up",
                "Your database is starting up or recovering. Wait a moment and try again.",
            ),
            (
                'connection failed: connection to server at "1.2.3.4", port 5432 failed: '
                "server does not support SSL, but SSL was required",
                "Your database doesn't support encrypted connections, but your certificate settings need one. "
                "Enable SSL/TLS on your database, or clear this source's certificate settings.",
            ),
            (
                "consuming input failed: SSL connection has been closed unexpectedly",
                "The SSL/TLS connection to your database was closed unexpectedly. "
                "Check your database's SSL configuration and that the port is correct.",
            ),
            (
                'connection failed: connection to server at "127.0.0.1", port 43185 failed: '
                "server closed the connection unexpectedly\n\tThis probably means the server terminated abnormally\n"
                "\tbefore or while processing the request.",
                "Your database closed the connection unexpectedly while connecting. This usually means the host "
                "or port is wrong, the server requires SSL/TLS, or a connection pooler, firewall, or SSH tunnel "
                "dropped the connection. Check your host, port, and SSL settings.",
            ),
            # Supabase/Supavisor session-mode pooler with no free client slots. The pool_size number
            # is volatile, so the match is on the stable "max clients reached in session mode" phrase.
            (
                'connection failed: connection to server at "52.45.94.125", port 5432 failed: '
                "FATAL:  (EMAXCONNSESSION) max clients reached in session mode - max clients are "
                "limited to pool_size: 15",
                "Your database's connection pooler has no free client connections (\"max clients "
                "reached in session mode\"). Raise the pooler's client limit (for example increase "
                "pool_size, or switch it to transaction mode) or reduce the number of concurrent "
                "connections to your database, then try again.",
            ),
            # Supabase/Supavisor pooler reports a missing tenant/user with a volatile username/host.
            (
                'connection failed: connection to server at "44.216.29.125", port 5432 failed: '
                "FATAL:  (ENOTFOUND) tenant/user postgres.icjrfprdtrgjpxfpbrvx not found",
                "Your database connection pooler couldn't find the tenant or user. This usually means the "
                "database project is paused or deleted, or the pooler username/host is wrong. Check that "
                "your database is active and the connection details are correct.",
            ),
            # Supabase's transaction pooler (port 6543) rejects bad credentials during the
            # SASL/SCRAM exchange rather than with libpq's "password authentication failed".
            (
                'connection failed: connection to server at "10.0.0.1", port 6543 failed: '
                "FATAL:  SASL authentication failed",
                'Your database rejected the credentials during authentication ("SASL '
                'authentication failed"). This usually means the username or password is wrong. '
                "Some connection poolers (for example Supabase's transaction pooler) also require a "
                "pooler-specific username such as postgres.<project-ref>. Check your credentials "
                "and try again.",
            ),
            # Supabase/Supavisor's shared pooler rejects a connection whose username carries no
            # project ref with "(ENOIDENTIFIER) no tenant identifier provided".
            (
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname required)",
                "Your connection pooler couldn't identify your project (\"no tenant identifier "
                'provided"). On the shared pooler host the username must include your project ref '
                '(for example "postgres.<project-ref>"). Update the username to the pooler username '
                "shown in your Supabase dashboard and try again.",
            ),
            # Supavisor rejects a user or database name it can't parse, for example a pasted connection string.
            (
                'connection failed: connection to server at "203.0.113.20", port 5432 failed: FATAL:  '
                '(EINVALIDUSERINFO) Authentication error, reason: "Invalid format for user or db_name"',
                "Your connection pooler rejected the user or database name. Enter only the pooler user, such as "
                "<role>.<project-ref>, and the database name, such as postgres.",
            ),
            # Invalid SSL-negotiation response — the host/port isn't a Postgres server speaking SSL.
            (
                'connection failed: connection to server at "66.33.22.254", port 41667 failed: '
                "received invalid response to SSL negotiation: I",
                "PostHog reached the host and port you configured, but the server didn't respond like a "
                "PostgreSQL server speaking SSL. Check that the host and port point at your PostgreSQL server "
                "(not an HTTP, proxy, or edge endpoint) and that the database is running.",
            ),
            # DNS-resolution failure surfaced as the raw socket wording (no libpq "could not
            # translate host name" prefix) — e.g. through an SSH tunnel or psycopg's Python-side
            # resolution. Must map to the actionable host message instead of being captured.
            (
                "[Errno -2] Name or service not known",
                "Could not resolve the database host. Check that the host is spelled correctly and reachable from the public internet.",
            ),
            (
                "[Errno -5] No address associated with hostname",
                "Could not resolve the database host. Check that the host is spelled correctly and reachable from the public internet.",
            ),
            # A resolved-but-unroutable host (IPv6-only, or a firewall dropping our IPs) surfaces as
            # ENETUNREACH/EHOSTUNREACH, which the generic fallback couldn't explain.
            (
                'connection failed: connection to server at "2600:1f18::1", port 5432 failed: Network is unreachable',
                "PostHog reached the network but couldn't open a connection to the database host. This usually "
                "means the host only accepts IPv6 connections (PostHog connects over IPv4), or a firewall is "
                "blocking PostHog's IP addresses. Use a host that's reachable over IPv4 (for example a "
                "connection pooler), enable your provider's IPv4 add-on, or add PostHog's IP addresses to your "
                "firewall allowlist, then try again.",
            ),
            # libpq can append the "Is the server running..." hint to a routing failure; the more
            # specific unreachable-host message must still win over that generic entry.
            (
                'connection to server at "203.0.113.7", port 5432 failed: No route to host\n\t'
                "Is the server running on that host and accepting TCP/IP connections?",
                "PostHog reached the network but couldn't open a connection to the database host. This usually "
                "means the host only accepts IPv6 connections (PostHog connects over IPv4), or a firewall is "
                "blocking PostHog's IP addresses. Use a host that's reachable over IPv4 (for example a "
                "connection pooler), enable your provider's IPv4 add-on, or add PostHog's IP addresses to your "
                "firewall allowlist, then try again.",
            ),
            # Supavisor trips its own circuit breaker after repeated authentication failures against
            # a tenant. Distinct from the "(ECIRCUITBREAKER) failed to retrieve database credentials"
            # pooler-bookkeeping wording (kept retryable elsewhere) — this one means the credentials
            # themselves keep being rejected, so it must surface actionable credential guidance
            # instead of falling through to the generic fallback message below.
            (
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                "FATAL:  (ECIRCUITBREAKER) too many authentication failures, new connections are "
                "temporarily blocked",
                "Your database's connection pooler has temporarily blocked new connections after "
                'repeated authentication failures ("too many authentication failures"). This usually '
                "means the username or password is wrong. Check your credentials and try again.",
            ),
            # Supavisor rejects a client IP outside the project's network restrictions.
            (
                'connection failed: connection to server at "203.0.113.10", port 5432 failed: '
                "FATAL:  (EADDRNOTALLOWED) address not in tenant allow_list: {192, 0, 2, 1}",
                "Your database provider rejected the connection because PostHog's IP address isn't on its IP "
                "allow list. Add PostHog's IP addresses to that allow list, then try again.",
            ),
            (
                'connection failed: connection to server at "203.0.113.20", port 5432 failed: '
                "FATAL:  (EAUTHQUERY) user not found in the database",
                "Your database doesn't have a user with the username you entered. Check the user for this "
                "source and try again.",
            ),
            (
                'connection failed: connection to server at "203.0.113.20", port 5432 failed: '
                "FATAL:  (EAUTHQUERY) unsupported or invalid secret format",
                "Your connection pooler can't check this user's password because of how your database "
                "stores it. Reset the user's password in your database, then try again.",
            ),
            # A proxy/pooler in front of some providers rejects bad credentials during its own
            # database-identification step, wrapping the rejection in its own sentence instead of
            # libpq's "password authentication failed for user".
            (
                'connection failed: connection to server at "66.135.14.99", port 5432 failed: '
                "Failed to identify your database: Your Postgres credentials are incorrect. "
                "Please check your username and password and try again.",
                "The database rejected the username or password. Check the user and password for this source and try again.",
            ),
            (
                'connection failed: connection to server at "203.0.113.20", port 5432 failed: '
                "FATAL:  password authentication failed",
                "The database rejected the username or password. Check the user and password for this source and try again.",
            ),
            (
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                'FATAL:  PAM authentication failed for user "example_user"',
                "The database rejected the username or password. Check the user and password for this source and try again.",
            ),
            (
                'connection failed: connection to server at "10.0.0.1", port 6543 failed: FATAL:  no such user',
                "Your connection pooler doesn't recognize this username. Use the username your pooler "
                "expects, such as postgres.<project-ref> for Supabase, then try again.",
            ),
            (
                'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                'FATAL:  role "example_user" is not permitted to log in',
                "Your database user isn't allowed to sign in. Grant it the LOGIN privilege or use a "
                "different user, then try again.",
            ),
            (
                f"{HOST_RESOLUTION_TIMEOUT_ERROR} after 15.0s",
                "PostHog couldn't resolve your database host right now. Check the host name, then try "
                "again in a moment.",
            ),
            (
                TEMPORARY_HOST_RESOLUTION_ERROR,
                "PostHog couldn't resolve your database host right now. Check the host name, then try "
                "again in a moment.",
            ),
            # A provider that routes by TLS SNI refuses a connection carrying none, and the
            # sslmode=prefer fallback then draws a second, plaintext refusal. Both wordings arrive
            # in one message and the host guidance must be the one selected.
            (
                'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  '
                "this server requires connecting via org123.dw.us.example.com\n"
                'connection to server at "203.0.113.10", port 5432 failed: FATAL:  SSL/TLS connection '
                "required. Connect with sslmode=require or higher.",
                "Your database provider requires connecting through a specific hostname for routing "
                '("requires connecting via ..."). This usually happens when the host is configured as an '
                "IP address instead of a hostname. Update the host to the hostname your database "
                "provider gave you and try again.",
            ),
            # The plaintext refusal on its own, without the host line.
            (
                'connection failed: connection to server at "203.0.113.10", port 5432 failed: FATAL:  '
                "SSL/TLS connection required. Connect with sslmode=require or higher.",
                'Your database refused an unencrypted connection ("SSL/TLS connection required"). PostHog '
                "only tries an unencrypted connection after an encrypted one fails, so check that the host "
                "is the hostname your database provider gave you rather than an IP address, then try again.",
            ),
            # libpq's own DNS wording, which reaches validation without the socket-level suffix the
            # entries above match on.
            (
                'could not translate host name "db.example.com" to address: Unknown host',
                "Could not resolve the database host. Check that the host is spelled correctly and reachable "
                "from the public internet.",
            ),
            # A firewall that drops our packets shows up as a connect timeout carrying libpq's
            # "Is the server running..." hint, so that entry has to name the firewall as a cause.
            (
                'connection to server at "203.0.113.10", port 5432 failed: Connection timed out\n\t'
                "Is the server running on that host and accepting TCP/IP connections?",
                "Could not connect to the database on the host and port given. Check the host and port are "
                "correct, and that PostHog's IP addresses are allowed through your firewall.",
            ),
            # Neon's proxy routes by the "endpoint ID" carried in the TLS SNI extension, which is
            # dropped whenever the host is dialed as a bare IP literal — exactly what an SSH tunnel
            # does, since it always connects through its own loopback bind address.
            (
                'connection failed: connection to server at "127.0.0.1", port 35975 failed: ERROR:  '
                "Endpoint ID is not specified. Either please upgrade the postgres client library "
                "(libpq) for SNI support or pass the endpoint ID (first part of the domain name) as "
                "a parameter: '?options=endpoint%3D<endpoint-id>'. See more at https://neon.com/sni\n"
                'connection to server at "127.0.0.1", port 35975 failed: ERROR:  connection is '
                "insecure (try using `sslmode=require`)",
                "Your database provider (Neon) couldn't route the connection because it didn't "
                'receive routing information ("Endpoint ID is not specified"). This happens when '
                "the host is configured as an IP address instead of a hostname, or when connecting "
                "through an SSH tunnel, which can't carry that information to Neon. Update the "
                "host to the hostname your database provider gave you, or connect directly instead "
                "of through an SSH tunnel, then try again.",
            ),
            # A truncated certificate authority. Host and temp path are invented, not real values.
            (
                'connection failed: connection to server at "203.0.113.7", port 5432 failed: could not read '
                'root certificate file "/tmp/source-tls-xxxxxxxx/ca.crt": bad end line',
                "The certificate authority you configured isn't a valid PEM certificate. Paste the complete "
                "certificate (including the BEGIN/END lines), or remove it and turn off certificate "
                "verification instead.",
            ),
            # A client key that OpenSSL can't decode. Host and temp path are invented, not real values.
            (
                'connection failed: connection to server at "203.0.113.7", port 5432 failed: could not load '
                'private key file "/tmp/source-tls-xxxxxxxx/client.key": unsupported',
                "PostHog can't read the client key you configured. Paste the complete key in PEM format "
                "(PKCS#8 or PKCS#1), or clear the client certificate.",
            ),
            # A valid key for a different certificate fails at the same libpq step with another reason.
            (
                'connection failed: connection to server at "203.0.113.7", port 5432 failed: could not load '
                'private key file "/tmp/source-tls-xxxxxxxx/client.key": key values mismatch',
                "The client key you configured doesn't match the client certificate. Paste the key that "
                "belongs to this certificate.",
            ),
            # A key of another algorithm than the certificate fails libpq's separate key check instead.
            (
                'connection failed: connection to server at "203.0.113.7", port 5432 failed: certificate does '
                'not match private key file "/tmp/source-tls-xxxxxxxx/client.key": key type mismatch',
                "The client key you configured doesn't match the client certificate. Paste the key that "
                "belongs to this certificate.",
            ),
            # Unmapped errors fall back to the generic message.
            (
                "some brand new failure",
                "Could not connect to Postgres. Please check all connection details are valid.",
            ),
        ],
    )
    def test_operational_errors_map_to_friendly_messages(self, source, config, error_msg, expected):
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", side_effect=psycopg.OperationalError(error_msg)),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert error == expected

    def test_a_resolver_blip_during_validation_is_not_captured(self, source, config):
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", side_effect=TemporaryHostResolutionError("db.example.com")),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.capture_exception"
            ) as mock_capture,
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert error is not None and "Try again in a moment" in error
        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "require_ssl,expects_ssl_guidance",
        [
            # The wizard now probes with the same SSL requirement the sync will use, so a server
            # built without SSL support is rejected during setup instead of at the first sync or
            # direct query.
            (True, True),
            # Sources predating the SSL cutoff still connect permissively, so the same server keeps
            # validating and the generic mapping applies.
            (False, False),
        ],
    )
    def test_unsupported_ssl_is_reported_while_setting_the_source_up(
        self, source, config, require_ssl, expects_ssl_guidance
    ):
        connect_mock = mock.MagicMock(
            side_effect=psycopg.OperationalError("server does not support SSL, but SSL was required")
        )
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
                connect_mock,
            ),
        ):
            valid, error = source.validate_credentials(config, team_id=1, require_ssl=require_ssl)

        assert valid is False
        assert error is not None
        assert ("SSH tunnel" in error) is expects_ssl_guidance
        # The raw libpq wording is debugging detail, not something the wizard should show.
        assert "server does not support SSL" not in error

    @pytest.mark.parametrize(
        ("err", "expected_fragments"),
        [
            # sshtunnel's raw "Could not establish session to SSH gateway" is meaningless to the user;
            # it must be replaced with concrete guidance rather than surfaced verbatim.
            (BaseSSHTunnelForwarderError("Could not establish session to SSH gateway"), ("SSH gateway", "firewall")),
            # A server that closed before its banner is a customer-side condition, not a bug to report.
            (SSHGatewayClosedBeforeBannerError(), ("IP addresses", "MaxStartups")),
        ],
    )
    def test_ssh_gateway_session_error_maps_to_actionable_message(self, source, config, err, expected_fragments):
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", side_effect=err),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.capture_exception"
            ) as capture,
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert error is not None
        assert "Could not establish session to SSH gateway" not in error
        assert all(fragment in error for fragment in expected_fragments)
        capture.assert_not_called()

    def test_ssh_forward_failure_maps_to_actionable_message(self, source, config):
        err = BaseSSHTunnelForwarderError("An error occurred while opening tunnels.")
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", side_effect=err),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert error is not None
        assert "opening tunnels" not in error
        assert "port forwarding" in error

    def test_unmapped_ssh_tunnel_error_is_not_echoed_and_is_captured(self, source, config):
        # An unmapped sshtunnel message can name the host it was dialing, so it must not reach the
        # wizard. It still has to reach error tracking, or the condition goes unnoticed.
        err = BaseSSHTunnelForwarderError("Problem setting SSH Forwarder up: some internal detail")
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", side_effect=err),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.capture_exception"
            ) as mock_capture,
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert (
            error == "Could not connect to Postgres via the SSH tunnel. Please check all connection details are valid."
        )
        mock_capture.assert_called_once()

    @pytest.mark.parametrize(
        "host",
        [
            "https://db.example.com/",
            "postgres://user:secret@db.example.com:5432/mydb",
        ],
    )
    def test_url_in_host_field_rejected_without_echoing_input(self, source, host):
        config = source.parse_config(
            {
                "host": host,
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
            }
        )
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", side_effect=AssertionError("should not resolve")),
            mock.patch.object(source, "get_schemas", side_effect=AssertionError("should not connect")),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        # The raw host may embed credentials, so it must never be reflected back.
        assert host not in (error or "")
        assert "hostname" in (error or "")

    @pytest.mark.parametrize("host", [None, "", "   "])
    def test_missing_host_rejected_before_connecting(self, source, host):
        payload = {
            "host": host,
            "port": 5432,
            "database": "postgres",
            "user": "postgres",
            "password": "postgres",
            "schema": "public",
        }
        # `validate_config` rejects a null host, but a stored config or another caller can skip it.
        config = source.parse_config(payload)
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", side_effect=AssertionError("should not resolve")),
            mock.patch.object(source, "get_schemas", side_effect=AssertionError("should not connect")),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert error == "Enter your database's hostname in the host field (for example, db.example.com)."

    @pytest.mark.parametrize(
        "host",
        [
            "db.example.com:5432",  # host:port pasted into the host field
            "db.example.com:",  # trailing colon with an empty port
        ],
    )
    def test_port_in_host_field_rejected_before_dns(self, source, host):
        config = source.parse_config(
            {
                "host": host,
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
            }
        )
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", side_effect=AssertionError("should not resolve")),
            mock.patch.object(source, "get_schemas", side_effect=AssertionError("should not connect")),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert host not in (error or "")
        assert "port field" in (error or "")

    @pytest.mark.parametrize("port", [-5432, 0, 65536])
    @pytest.mark.parametrize("ssh_tunnel_enabled", [False, True])
    def test_out_of_range_port_rejected_before_connecting(self, source, port, ssh_tunnel_enabled):
        config = source.parse_config(
            {
                "host": "db.example.com",
                "port": port,
                "database": "postgres",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": ssh_tunnel_enabled,
                    "host": "bastion.example.com",
                    "port": "22",
                    "auth": {"selection": "password", "username": "tunnel", "password": "tunnel"},
                },
            }
        )
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", side_effect=AssertionError("should not connect")),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert "between 1 and 65535" in (error or "")

    def test_railway_private_host_named_as_such_instead_of_a_spelling_error(self, source):
        config = source.parse_config(
            {
                "host": "postgres.railway.internal",
                "port": 5432,
                "database": "railway",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
            }
        )
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", side_effect=AssertionError("should not resolve")),
            mock.patch.object(source, "get_schemas", side_effect=AssertionError("should not connect")),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert valid is False
        assert "private network" in (error or "")
        # The host is spelled correctly, so the generic DNS guidance would send the user in circles.
        assert "spelled correctly" not in (error or "")

    def test_railway_private_host_still_allowed_through_an_ssh_tunnel(self, source):
        config = source.parse_config(
            {
                "host": "postgres.railway.internal",
                "port": 5432,
                "database": "railway",
                "user": "postgres",
                "password": "postgres",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": True,
                    "host": "bastion.example.com",
                    "port": "22",
                    "auth": {"selection": "password", "username": "tunnel", "password": "tunnel"},
                },
            }
        )
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", return_value=[mock.MagicMock()]),
        ):
            valid, error = source.validate_credentials(config, team_id=1)

        assert (valid, error) == (True, None)

    @pytest.mark.parametrize(
        "schema, table_name, discovered, expected",
        [
            ("public", None, [], (False, "Your database has no tables in the schema you entered.")),
            ("  analytics  ", None, [], (False, "Your database has no tables in the schema you entered.")),
            ("", None, [], (False, "Your database has no tables to import.")),
            ("   ", None, [], (False, "Your database has no tables to import.")),
            (None, None, [], (False, "Your database has no tables to import.")),
            ("public", None, [mock.sentinel.table], (True, None)),
            # A table-scoped check must not start failing for a table that has since been dropped.
            ("public", "orders", [], (True, None)),
        ],
    )
    def test_empty_discovery_is_rejected_with_a_field_specific_message(
        self, source, schema, table_name, discovered, expected
    ):
        job_inputs = {
            "host": "db.example.com",
            "port": 5432,
            "database": "postgres",
            "user": "postgres",
            "password": "postgres",
        }
        if schema is not None:
            job_inputs["schema"] = schema
        config = source.parse_config(job_inputs)
        with (
            mock.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None)),
            mock.patch.object(source, "is_database_host_valid", return_value=(True, None)),
            mock.patch.object(source, "get_schemas", return_value=discovered),
        ):
            valid, error = source.validate_credentials(config, team_id=1, schema_name=table_name)

        expected_valid, expected_prefix = expected
        assert valid is expected_valid
        if expected_prefix is None:
            assert error is None
        else:
            assert error is not None and error.startswith(expected_prefix)


class TestPostgresSchemaDiscovery:
    def _mock_connection(self, *fetchall_results: list[tuple[object, ...]]):
        cursor = mock.MagicMock()
        cursor.fetchall.side_effect = list(fetchall_results)
        cursor.fetchone.return_value = ("PostgreSQL 15.0",)

        cursor_context = mock.MagicMock()
        cursor_context.__enter__.return_value = cursor
        cursor_context.__exit__.return_value = None

        connection = mock.MagicMock()
        connection.cursor.return_value = cursor_context
        return connection

    @pytest.mark.parametrize("n_drops", [1, 2, 3])
    def test_get_schemas_retries_repeated_pooler_drops_during_discovery_query(self, n_drops: int):
        # `n_drops` successive Supavisor pooler drops on the first discovery query
        # ("(EDBHANDLEREXITED) DbHandler exited", XX000 InternalError_), then a healthy connection.
        # Each drop must reconnect and rerun the whole connect-and-discover cycle on a fresh
        # connection, recovering once the pooler stops dropping the upstream backend — so connect is
        # called once per dropped attempt plus once for the successful one.
        dropping_connections = [
            self._drop_on_execute_connection(
                psycopg.errors.InternalError_("(EDBHANDLEREXITED) DbHandler exited. Check logs for more information")
            )
            for _ in range(n_drops)
        ]
        good_connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[*dropping_connections, good_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        assert connect_mock.call_count == n_drops + 1
        assert set(schemas.keys()) == {"public.users"}
        for dropped in dropping_connections:
            dropped.close.assert_called_once()
        good_connection.close.assert_called_once()

    def test_get_schemas_reraises_after_exhausting_retries_on_sustained_discovery_drop(self):
        # When every attempt hits the pooler drop on the discovery query, discovery exhausts its
        # bounded in-process retries and re-raises the original error for Temporal to retry the whole
        # activity — it does not loop forever. With _MAX_SETUP_CONNECTION_DROPPED_RETRIES attempts,
        # connect is called once per attempt and each connection is closed before the next reconnect.
        dropping_connections = [
            self._drop_on_execute_connection(
                psycopg.errors.InternalError_("(EDBHANDLEREXITED) DbHandler exited. Check logs for more information")
            )
            for _ in range(_MAX_SETUP_CONNECTION_DROPPED_RETRIES)
        ]

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=dropping_connections,
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                with pytest.raises(psycopg.errors.InternalError_):
                    get_schemas(
                        host="localhost",
                        port=5432,
                        database="postgres",
                        user="postgres",
                        password="postgres",
                        schema="",
                    )

        assert connect_mock.call_count == _MAX_SETUP_CONNECTION_DROPPED_RETRIES
        for dropped in dropping_connections:
            dropped.close.assert_called_once()

    @pytest.mark.parametrize(
        "drop_message",
        [
            "server closed the connection unexpectedly",
            # The SSL-flavoured sibling, exactly as it reached discovery in production. Before the
            # fix it wasn't in `_CONNECTION_DROPPED_ERROR_SUBSTRINGS`, so the retry didn't catch it
            # and the first blip surfaced as captured error-tracking noise.
            "SSL connection has been closed unexpectedly",
        ],
    )
    def test_get_schemas_retries_transient_connection_drop_on_connect(self, drop_message):
        # A transient drop on the discovery connect is the same class of error the import read path
        # already recovers from. Discovery must retry the connect in-process and recover instead of
        # failing the whole run — and surfacing as captured error-tracking noise — on the first blip.
        drop = psycopg.OperationalError(
            f'connection failed: connection to server at "66.33.22.246", port 11212 failed: {drop_message}'
        )
        connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[drop, connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        # First connect dropped, second succeeded — before the fix the drop escaped on the first
        # connect (call_count == 1) and failed the discovery activity.
        assert connect_mock.call_count == 2
        assert set(schemas.keys()) == {"public.users"}
        connection.close.assert_called_once()

    def _drop_on_execute_connection(self, error):
        cursor = mock.MagicMock()
        cursor.execute.side_effect = error

        cursor_context = mock.MagicMock()
        cursor_context.__enter__.return_value = cursor
        cursor_context.__exit__.return_value = None

        connection = mock.MagicMock()
        connection.cursor.return_value = cursor_context
        return connection

    def test_get_schemas_retries_pooler_drop_during_discovery_query(self):
        # The connect can succeed and the pooler then drop the upstream backend on the first
        # discovery query — Supavisor surfaces this as "(EDBHANDLEREXITED) connection to database
        # closed" (XX000 InternalError_). The retry must span the discovery queries, not just the
        # connect, so a fresh connection reruns discovery instead of escaping as captured error noise.
        drop = psycopg.errors.InternalError_(
            "(EDBHANDLEREXITED) connection to database closed. Check logs for more information"
        )
        dropped_connection = self._drop_on_execute_connection(drop)
        good_connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[dropped_connection, good_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        # Drop on the first query reconnected and reran discovery — before the fix the retry only
        # wrapped the connect, so the query-time drop escaped on the first attempt (call_count == 1).
        assert connect_mock.call_count == 2
        assert set(schemas.keys()) == {"public.users"}
        dropped_connection.close.assert_called_once()
        good_connection.close.assert_called_once()

    def test_get_schemas_retries_pooler_connection_limit_on_discovery_query(self):
        # A pooler can accept the connect and then reveal, on the first discovery query, that the
        # customer database is out of connection slots — caching the upstream login failure as a
        # ProtocolViolation ("server login has been failing, cached error: remaining connection slots
        # are reserved ..."). It's a transient capacity condition (a slot frees as connections close),
        # so discovery must retry on a fresh connection. Before the fix the SET-timeout `except` rolled
        # the refused connection back — raising a misleading "the connection is lost" — and the
        # discovery retry didn't cover connection-limit refusals, so it surfaced as captured noise.
        refusal = psycopg.errors.ProtocolViolation(
            "server login has been failing, cached error: remaining connection slots are reserved "
            "for roles with the SUPERUSER attribute (server_login_retry)"
        )
        refused_connection = self._drop_on_execute_connection(refusal)
        good_connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[refused_connection, good_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        assert connect_mock.call_count == 2
        assert set(schemas.keys()) == {"public.users"}
        refused_connection.close.assert_called_once()
        good_connection.close.assert_called_once()
        # The refused connection was never rolled back — that's what masked the real cause before.
        refused_connection.rollback.assert_not_called()

    def test_get_schemas_retries_recovery_conflict_during_discovery_query(self):
        # A hot-standby (read replica) can cancel the discovery catalog scan with a
        # SerializationFailure ("canceling statement due to conflict with recovery") once WAL replay
        # needs to remove row versions the query is still reading — the same transient condition the
        # import read path already retries mid-stream. Before the fix, `_is_dropped_or_connection_limit`
        # didn't recognize it, so the conflict escaped on the first attempt and surfaced as captured
        # error-tracking noise instead of retrying discovery on a fresh connection.
        conflict = psycopg.errors.SerializationFailure(
            "canceling statement due to conflict with recovery\n"
            "DETAIL:  User query might have needed to see row versions that must be removed."
        )
        conflicted_connection = self._drop_on_execute_connection(conflict)
        good_connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[conflicted_connection, good_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        assert connect_mock.call_count == 2
        assert set(schemas.keys()) == {"public.users"}
        conflicted_connection.close.assert_called_once()
        good_connection.close.assert_called_once()

    def test_get_schemas_retries_supavisor_generic_timeout_on_discovery_query(self):
        # Supavisor reports a pool checkout or backend-connect timeout as a ConnectionFailure
        # carrying "{:error, :timeout}", the generic Erlang GenServer call-timeout atom. Discovery
        # must retry on a fresh connection; the failed connection must not be rolled back (rollback
        # on a dead connection raises a misleading secondary exception that buries the real cause).
        drop = psycopg.errors.ConnectionFailure("Failed to connect to database: {:error, :timeout}")
        dropped_connection = self._drop_on_execute_connection(drop)
        good_connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[dropped_connection, good_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        assert connect_mock.call_count == 2
        assert set(schemas.keys()) == {"public.users"}
        dropped_connection.close.assert_called_once()
        good_connection.close.assert_called_once()
        dropped_connection.rollback.assert_not_called()

    def test_get_schemas_retries_connection_limit_refused_on_connect(self):
        # The customer database can refuse the discovery connect outright once it's out of slots
        # ("remaining connection slots are reserved for roles with the SUPERUSER attribute"). It's the
        # same transient capacity class as a dropped connection, so discovery must retry on a fresh
        # connect rather than fail the activity on the first blip — before the fix the discovery retry
        # only covered drops, so a connection-limit refusal escaped on the first attempt.
        refusal = psycopg.OperationalError(
            'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
            "FATAL:  remaining connection slots are reserved for roles with the SUPERUSER attribute"
        )
        good_connection = self._mock_connection(
            [("public", "users")],
            [("public", "users", "id", "integer", "NO", 1)],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[refusal, good_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                schemas = get_schemas(
                    host="localhost",
                    port=5432,
                    database="postgres",
                    user="postgres",
                    password="postgres",
                    schema="",
                )

        assert connect_mock.call_count == 2
        assert set(schemas.keys()) == {"public.users"}
        good_connection.close.assert_called_once()

    def test_get_schemas_does_not_retry_non_drop_error_during_discovery_query(self):
        # A genuine XX000 internal error that isn't the pooler drop must propagate on the first
        # discovery attempt — the discovery retry is scoped strictly to transient drops.
        err = psycopg.errors.InternalError_("XX000: internal error: something went wrong")
        dropped_connection = self._drop_on_execute_connection(err)

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=[dropped_connection],
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                with pytest.raises(psycopg.errors.InternalError_):
                    get_schemas(
                        host="localhost",
                        port=5432,
                        database="postgres",
                        user="postgres",
                        password="postgres",
                        schema="",
                    )

        assert connect_mock.call_count == 1
        dropped_connection.close.assert_called_once()

    def test_get_schemas_does_not_retry_permanent_connect_error(self):
        # A permanent connect failure (bad password) must propagate on the first attempt — the
        # dropped-connection retry is scoped strictly to transient drops.
        err = psycopg.OperationalError(
            'connection to server at "10.0.0.1" failed: FATAL: password authentication failed for user "postgres"'
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
            side_effect=err,
        ) as connect_mock:
            with mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"
            ):
                with pytest.raises(psycopg.OperationalError):
                    get_schemas(
                        host="localhost",
                        port=5432,
                        database="postgres",
                        user="postgres",
                        password="postgres",
                        schema="",
                    )

        assert connect_mock.call_count == 1

    def test_get_schemas_qualifies_table_names_when_schema_is_blank(self):
        connection = self._mock_connection(
            [("public", "users"), ("analytics", "events")],
            [
                ("analytics", "events", "id", "integer", "NO", 1),
                ("public", "users", "id", "integer", "NO", 1),
            ],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._connect_to_postgres",
            return_value=connection,
        ):
            schemas = get_schemas(
                host="localhost",
                port=5432,
                database="postgres",
                user="postgres",
                password="postgres",
                schema="",
            )

        cursor = connection.cursor.return_value.__enter__.return_value
        executed_queries = [
            call.args[0]
            for call in cursor.execute.call_args_list
            if "SELECT version()" not in str(call.args[0]) and "statement_timeout" not in str(call.args[0])
        ]
        first_query = executed_queries[0]
        second_query = executed_queries[1]

        assert "NOT IN" in first_query
        assert "ALL(" not in first_query
        assert " IN (" in second_query
        assert "ANY(" not in second_query
        assert set(schemas.keys()) == {"public.users", "analytics.events"}
        assert schemas["public.users"].source_schema == "public"
        assert schemas["public.users"].source_table_name == "users"
        assert schemas["analytics.events"].source_schema == "analytics"
        assert schemas["analytics.events"].source_table_name == "events"

    @pytest.mark.parametrize(
        "selected_schema,requested_name,fetchall_results,expected_keys",
        [
            # Qualified lookup against a schema that's keyed unqualified (config.schema set).
            # This is the multi-schema migration scenario: row name was rewritten to
            # `public.tracking_link` while the source still has `schema="public"` configured.
            (
                "public",
                "public.tracking_link",
                (
                    [("public", "tracking_link")],
                    [("public", "tracking_link", "id", "integer", "NO", 1)],
                ),
                {"public.tracking_link"},
            ),
            # Unqualified lookup against an unqualified keyspace — the legacy path.
            (
                "public",
                "tracking_link",
                (
                    [("public", "tracking_link")],
                    [("public", "tracking_link", "id", "integer", "NO", 1)],
                ),
                {"tracking_link"},
            ),
            # Qualified lookup against a qualified keyspace (no config.schema, multi-schema mode).
            (
                "",
                "public.tracking_link",
                (
                    [("public", "tracking_link")],
                    [("public", "tracking_link", "id", "integer", "NO", 1)],
                ),
                {"public.tracking_link"},
            ),
        ],
    )
    def test_get_schemas_accepts_qualified_and_unqualified_names(
        self, selected_schema, requested_name, fetchall_results, expected_keys
    ):
        connection = self._mock_connection(*fetchall_results)

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._connect_to_postgres",
            return_value=connection,
        ):
            schemas = get_schemas(
                host="localhost",
                port=5432,
                database="postgres",
                user="postgres",
                password="postgres",
                schema=selected_schema,
                names=[requested_name],
            )

        assert set(schemas.keys()) == expected_keys

    def test_get_foreign_keys_qualifies_target_table_names_when_schema_is_blank(self):
        connection = self._mock_connection(
            [("public", "users"), ("analytics", "events")],
            [("analytics", "events", "user_id", "public", "users", "id")],
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._connect_to_postgres",
            return_value=connection,
        ):
            foreign_keys = get_foreign_keys(
                host="localhost",
                port=5432,
                database="postgres",
                user="postgres",
                password="postgres",
                schema="",
            )

        cursor = connection.cursor.return_value.__enter__.return_value
        executed_queries = [
            call.args[0]
            for call in cursor.execute.call_args_list
            if "SELECT version()" not in str(call.args[0]) and "statement_timeout" not in str(call.args[0])
        ]
        first_query = executed_queries[0]
        second_query = executed_queries[1]

        assert "NOT IN" in first_query
        assert "ALL(" not in first_query
        assert " IN (" in second_query
        assert "ANY(" not in second_query
        assert foreign_keys == {"analytics.events": [("user_id", "public.users", "id")]}

    def test_get_schemas_for_duckdb_uses_current_catalog_only(self):
        connection = self._mock_connection(
            [("ducklake", "system", "query_log")],
            [
                ("system", "query_log", "query_id", "varchar", "NO", 1),
            ],
        )
        connection.cursor.return_value.__enter__.return_value.fetchone.side_effect = [
            ("DuckDB 1.4 (Duckgres)",),
            ("ducklake",),
        ]

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._connect_to_postgres",
            return_value=connection,
        ):
            schemas = get_schemas(
                host="localhost",
                port=5432,
                database="postgres",
                user="postgres",
                password="postgres",
                schema="",
            )

        cursor = connection.cursor.return_value.__enter__.return_value
        information_schema_call = next(
            call for call in cursor.execute.call_args_list if "FROM information_schema.tables" in str(call.args[0])
        )
        information_schema_query = str(information_schema_call.args[0])
        information_schema_params = information_schema_call.args[1]

        assert "table_catalog = %(current_database)s" in information_schema_query
        assert information_schema_params["current_database"] == "ducklake"
        assert schemas["system.query_log"].source_catalog == "ducklake"
        assert "public.ducklake_view" not in schemas

    def test_get_postgres_row_count_skips_blank_schema_browse(self):
        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._connect_to_postgres"
        ) as patch_connect_to_postgres:
            row_counts = get_postgres_row_count(
                host="localhost",
                port=5432,
                database="postgres",
                user="postgres",
                password="postgres",
                schema="   ",
            )

        assert row_counts == {}
        patch_connect_to_postgres.assert_not_called()


class TestPostgresSourceGetSchemasDegradesGracefully:
    @pytest.fixture
    def source(self):
        return PostgresSource()

    def _config(self):
        return mock.MagicMock(user="u", password="p", database="db", schema="", ssh_tunnel=None)

    def test_required_ssl_is_used_for_every_schema_discovery_connection(self, source):
        tunnel_cm = mock.MagicMock()
        tunnel_cm.__enter__.return_value = ("localhost", 5432)
        tunnel_cm.__exit__.return_value = None
        metadata_connection = mock.MagicMock()
        metadata_connection.__enter__.return_value = mock.MagicMock()
        metadata_connection.__exit__.return_value = None

        with (
            mock.patch.object(source, "with_ssh_tunnel", return_value=tunnel_cm),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_schemas",
                return_value={},
            ) as get_schemas,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_foreign_keys",
                return_value={},
            ) as get_foreign_keys,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_row_count",
                return_value={},
            ) as get_row_count,
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.pg_connection",
                return_value=metadata_connection,
            ) as pg_connection,
        ):
            source.get_schemas(self._config(), team_id=1, with_counts=True, require_ssl=True)

        assert get_schemas.call_args.kwargs["require_ssl"] is True
        assert get_foreign_keys.call_args.kwargs["require_ssl"] is True
        assert get_row_count.call_args.kwargs["require_ssl"] is True
        assert pg_connection.call_args.kwargs["require_ssl"] is True

    @pytest.mark.parametrize(
        "exc",
        [
            psycopg.errors.OutOfMemory(
                'out of memory\nDETAIL:  Failed on request of size 2048 in memory context "ExecutorState".'
            ),
            psycopg.OperationalError("connection refused"),
            Exception("unexpected error"),
        ],
    )
    def test_foreign_key_discovery_failure_does_not_break_schema_listing(self, source, exc):
        # A failing foreign-key lookup (e.g. the source DB OOMs on the information_schema join)
        # must degrade to empty foreign keys, not take down the whole schema listing.
        discovered = {
            "public.users": PostgresDiscoveredSchema(
                source_catalog=None,
                source_schema="public",
                source_table_name="users",
                columns=[("id", "integer", False)],
            )
        }

        tunnel_cm = mock.MagicMock()
        tunnel_cm.__enter__.return_value = ("localhost", 5432)
        tunnel_cm.__exit__.return_value = None

        with (
            mock.patch.object(source, "with_ssh_tunnel", return_value=tunnel_cm),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_schemas",
                return_value=discovered,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_foreign_keys",
                side_effect=exc,
            ),
            # PK/index discovery opens its own connection; let it fail so the test needs no real DB.
            # That path is already guarded and defaults gracefully.
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.pg_connection",
                side_effect=psycopg.OperationalError("no db in test"),
            ),
        ):
            schemas = source.get_schemas(self._config(), team_id=1)

        assert len(schemas) == 1
        assert schemas[0].name == "public.users"
        assert schemas[0].foreign_keys == []

    def test_metadata_connection_failure_degrades_quietly_without_capturing(self, source):
        # The PK/index/RLS metadata connection is opened separately from schema discovery and is
        # prone to transient drops (commonly an SSH-tunnel hiccup raising "server closed the
        # connection unexpectedly"). Schema discovery already succeeded, so this must degrade quietly:
        # surface the schema listing and DON'T flood error tracking with a captured exception.
        discovered = {
            "public.users": PostgresDiscoveredSchema(
                source_catalog=None,
                source_schema="public",
                source_table_name="users",
                columns=[("id", "integer", False)],
            )
        }

        tunnel_cm = mock.MagicMock()
        tunnel_cm.__enter__.return_value = ("localhost", 5432)
        tunnel_cm.__exit__.return_value = None

        connection_dropped = psycopg.OperationalError(
            'connection failed: connection to server at "127.0.0.1", port 37761 failed: '
            "server closed the connection unexpectedly\n\tThis probably means the server terminated "
            "abnormally\n\tbefore or while processing the request."
        )

        with (
            mock.patch.object(source, "with_ssh_tunnel", return_value=tunnel_cm),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_schemas",
                return_value=discovered,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_foreign_keys",
                return_value={},
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.pg_connection",
                side_effect=connection_dropped,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.capture_exception"
            ) as mock_capture,
        ):
            schemas = source.get_schemas(self._config(), team_id=1)

        assert len(schemas) == 1
        assert schemas[0].name == "public.users"
        # Best-effort metadata is dropped, but the listing survives and nothing is captured.
        assert schemas[0].supports_cdc is False
        mock_capture.assert_not_called()

    def test_primary_key_discovery_failure_degrades_without_capturing_exception(self, source):
        # Some Postgres-wire-compatible engines reject our pg_catalog PK query (e.g. a
        # DuckDB/DuckLake backend can't bind `ANY(indkey)` and raises the binder error
        # below). PK discovery is best-effort and already falls back to no-CDC, so the
        # failure must be logged, not flooded into error tracking as a captured exception.
        discovered = {
            "public.users": PostgresDiscoveredSchema(
                source_catalog=None,
                source_schema="public",
                source_table_name="users",
                columns=[("id", "integer", False)],
            )
        }

        tunnel_cm = mock.MagicMock()
        tunnel_cm.__enter__.return_value = ("localhost", 5432)
        tunnel_cm.__exit__.return_value = None

        conn_cm = mock.MagicMock()
        conn_cm.__enter__.return_value = mock.MagicMock()
        conn_cm.__exit__.return_value = None

        unnest_error = psycopg.errors.InternalError_(
            "flight execute: rpc error: code = InvalidArgument desc = failed to prepare query: "
            "Binder Error: UNNEST not supported here"
        )

        with (
            mock.patch.object(source, "with_ssh_tunnel", return_value=tunnel_cm),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_schemas",
                return_value=discovered,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_foreign_keys",
                return_value={},
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.pg_connection",
                return_value=conn_cm,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_primary_key_columns",
                side_effect=unnest_error,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_leading_index_columns",
                return_value={"users": set()},
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source._rls_active_from_conn",
                return_value={},
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.capture_exception"
            ) as mock_capture,
        ):
            schemas = source.get_schemas(self._config(), team_id=1)

        assert len(schemas) == 1
        assert schemas[0].name == "public.users"
        # PK discovery failed, so CDC must not be advertised — but the listing still succeeds.
        assert schemas[0].supports_cdc is False
        # The handled, best-effort failure must not be captured as an exception.
        mock_capture.assert_not_called()


class TestGetSslmode:
    @pytest.mark.parametrize(
        "require_ssl,expected",
        [
            (True, "prefer"),
            (False, "prefer"),
        ],
    )
    def test_returns_prefer_in_test_mode(self, require_ssl, expected):
        """In TEST mode (our default for pytest), always returns 'prefer'."""
        assert _get_sslmode(require_ssl) == expected

    def test_returns_require_when_ssl_required_outside_test(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.settings"
        ) as mock_settings:
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            assert _get_sslmode(True) == "require"

    def test_returns_prefer_when_ssl_not_required_outside_test(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.settings"
        ) as mock_settings:
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            assert _get_sslmode(False) == "prefer"

    def test_returns_prefer_in_debug_mode(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.settings"
        ) as mock_settings:
            mock_settings.TEST = False
            mock_settings.DEBUG = True
            mock_settings.E2E_TESTING = False
            assert _get_sslmode(True) == "prefer"

    def test_returns_prefer_in_e2e_mode(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.settings"
        ) as mock_settings:
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = True
            assert _get_sslmode(True) == "prefer"


class TestPostgresConnectionMetadata:
    @pytest.mark.django_db
    @pytest.mark.parametrize("table_functions", [False, True])
    def test_failed_function_probe_does_not_block_extension_discovery(self, autocommit_pg_connection, table_functions):
        connection = autocommit_pg_connection
        connection.autocommit = False
        execute = psycopg.Cursor.execute

        def execute_with_failed_probe(cursor, query, *args, **kwargs):
            if "FROM pg_proc" in query and ("proretset" in query) == table_functions:
                return execute(cursor, "SELECT 1 / 0")
            return execute(cursor, query, *args, **kwargs)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.pg_connection") as connect,
            patch(f"{module}.capture_exception"),
            patch.object(psycopg.Cursor, "execute", execute_with_failed_probe),
        ):
            connect.return_value.__enter__.return_value = connection
            metadata = get_connection_metadata(
                host="db.example.com", port=5432, database="analytics", user="reader", password="test"
            )

        assert "pgcrypto_schema" in metadata
        assert metadata["available_table_functions" if table_functions else "available_functions"] == []

    @pytest.mark.parametrize(
        "version,extension,expected",
        [
            ("PostgreSQL 15.12", ("crypto",), {"pgcrypto_schema": "crypto"}),
            ("PostgreSQL 15.12", None, {"pgcrypto_schema": None}),
            ("PostgreSQL 15.0 (Duckgres/DuckDB)", ("crypto",), {}),
            ("PostgreSQL 15.12", psycopg.errors.InsufficientPrivilege("catalog access denied"), {}),
        ],
    )
    def test_discovers_pgcrypto_without_losing_other_metadata(self, version, extension, expected):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [("analytics", version), extension]
        cursor.fetchall.side_effect = [[("count",)], []]
        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with patch(f"{module}.pg_connection") as connect, patch(f"{module}.capture_exception"):
            connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
            metadata = get_connection_metadata(
                host="db.example.com", port=5432, database="analytics", user="reader", password="test"
            )

        assert metadata == {
            "database": "analytics",
            "version": version,
            "engine": "duckdb" if "DuckDB" in version else "postgres",
            "function_source": "duckdb_functions" if "DuckDB" in version else "pg_proc",
            "available_functions": ["count"],
            "available_table_functions": [],
            **expected,
        }


class TestNormalizeFunctionNames:
    def test_valid_identifiers(self):
        result = _normalize_function_names(["foo", "bar_baz", "_private", "CamelCase"])
        assert result == ["_private", "bar_baz", "camelcase", "foo"]

    def test_filters_invalid_identifiers(self):
        result = _normalize_function_names(["valid", "123invalid", "has-dash", "also valid", "ok_name"])
        assert result == ["ok_name", "valid"]

    def test_filters_non_string_values(self):
        result = _normalize_function_names(["valid", 123, None, True, "another"])
        assert result == ["another", "valid"]

    def test_deduplicates_case_insensitive(self):
        result = _normalize_function_names(["Foo", "foo", "FOO"])
        assert result == ["foo"]

    def test_empty_list(self):
        assert _normalize_function_names([]) == []

    def test_all_invalid(self):
        assert _normalize_function_names([123, None, "1bad", "has space"]) == []

    def test_rejects_empty_string(self):
        assert _normalize_function_names([""]) == []


class TestFilterPostgresIncrementalFields:
    @pytest.mark.parametrize(
        "type_name,expected_type",
        [
            ("timestamp", IncrementalFieldType.Timestamp),
            ("timestamp without time zone", IncrementalFieldType.Timestamp),
            ("timestamp with time zone", IncrementalFieldType.Timestamp),
            ("timestamptz", IncrementalFieldType.Timestamp),
            ("TIMESTAMP", IncrementalFieldType.Timestamp),
            ("date", IncrementalFieldType.Date),
            ("DATE", IncrementalFieldType.Date),
            ("integer", IncrementalFieldType.Integer),
            ("smallint", IncrementalFieldType.Integer),
            ("bigint", IncrementalFieldType.Integer),
            ("INTEGER", IncrementalFieldType.Integer),
        ],
    )
    def test_supported_types(self, type_name, expected_type):
        result = filter_postgres_incremental_fields([("col", type_name, False)])
        assert result == [("col", expected_type, False)]

    @pytest.mark.parametrize(
        "type_name",
        ["text", "varchar", "boolean", "real", "numeric", "serial", "bigserial", "uuid", "json", "bytea"],
    )
    def test_unsupported_types_excluded(self, type_name):
        result = filter_postgres_incremental_fields([("col", type_name, False)])
        assert result == []

    def test_preserves_nullable_flag(self):
        result = filter_postgres_incremental_fields([("col", "integer", True)])
        assert result == [("col", IncrementalFieldType.Integer, True)]

    def test_multiple_columns(self):
        columns = [
            ("id", "integer", False),
            ("name", "text", False),
            ("created_at", "timestamp", True),
            ("is_active", "boolean", False),
            ("updated_at", "date", False),
        ]
        result = filter_postgres_incremental_fields(columns)
        assert result == [
            ("id", IncrementalFieldType.Integer, False),
            ("created_at", IncrementalFieldType.Timestamp, True),
            ("updated_at", IncrementalFieldType.Date, False),
        ]

    def test_empty_list(self):
        assert filter_postgres_incremental_fields([]) == []


class TestBuildQuery:
    def _render(self, composed: sql.Composed) -> str:
        """Render a psycopg sql.Composed to string without a connection."""
        return composed.as_string()

    def test_full_refresh(self):
        query = _build_query("public", "users", False, "table", None, None, None)
        rendered = self._render(query)
        assert '"public"."users"' in rendered
        assert "SELECT *" in rendered
        assert "WHERE" not in rendered

    def test_incremental(self):
        query = _build_query(
            "public", "events", True, "table", "created_at", IncrementalFieldType.Timestamp, "2024-01-01"
        )
        rendered = self._render(query)
        assert '"created_at"' in rendered
        assert "'2024-01-01'" in rendered
        assert "ORDER BY" in rendered

    # Offset paging re-evaluates the ORDER BY once per chunk, so anything short of a total order
    # lets tied rows come back in a different sequence per chunk and the pages overlap and skip.
    @pytest.mark.parametrize(
        "offset_paging_keys,expected_suffix",
        [
            # The healthy server-cursor read streams one consistent snapshot and must stay unordered.
            (None, None),
            (["id"], 'ORDER BY "id" ASC'),
            (["tenant_id", "id"], 'ORDER BY "tenant_id" ASC, "id" ASC'),
        ],
    )
    def test_full_scan_offset_paging_order(self, offset_paging_keys, expected_suffix):
        query = _build_query("public", "users", False, "table", None, None, None, offset_paging_keys=offset_paging_keys)
        rendered = self._render(query).rstrip()
        if expected_suffix is None:
            assert "ORDER BY" not in rendered
        else:
            assert rendered.endswith(expected_suffix)

    @pytest.mark.parametrize(
        "offset_paging_keys,expected_suffix",
        [
            (None, 'ORDER BY "created_at" ASC'),
            (["id"], 'ORDER BY "created_at" ASC, "id" ASC'),
            # A cursor that is itself the primary key is already total, so it must not repeat.
            (["created_at"], 'ORDER BY "created_at" ASC'),
        ],
    )
    def test_incremental_offset_paging_order(self, offset_paging_keys, expected_suffix):
        query = _build_query(
            "public",
            "events",
            True,
            "table",
            "created_at",
            IncrementalFieldType.Timestamp,
            "2024-01-01",
            offset_paging_keys=offset_paging_keys,
        )
        assert self._render(query).rstrip().endswith(expected_suffix)

    def test_incremental_raises_without_field(self):
        with pytest.raises(ValueError, match="incremental_field and incremental_field_type can't be None"):
            _build_query("public", "events", True, "table", None, None, None)

    def test_incremental_raises_without_field_type(self):
        with pytest.raises(ValueError):
            _build_query("public", "events", True, "table", "id", None, None)

    @pytest.mark.parametrize(
        "field_type",
        [IncrementalFieldType.Numeric, IncrementalFieldType.Integer],
    )
    def test_empty_string_last_value_falls_back_to_initial_value(self, field_type):
        # Regression: a stored watermark of "" used to become a literal `''` in the WHERE
        # clause, which Postgres rejects for a numeric/integer column with "invalid input
        # syntax for type numeric" instead of falling back like a missing (None) watermark.
        query = _build_query("public", "events", True, "table", "cursor", field_type, "")
        rendered = self._render(query)
        assert "''" not in rendered
        assert '"cursor" > 0' in rendered

    def test_sampling_table(self):
        query = _build_query("public", "users", False, "table", None, None, None, add_sampling=True)
        rendered = self._render(query)
        assert "TABLESAMPLE SYSTEM (1)" in rendered
        assert "LIMIT 1000" in rendered

    def test_sampling_view(self):
        query = _build_query("public", "users", False, "view", None, None, None, add_sampling=True)
        rendered = self._render(query)
        assert "random() < 0.01" in rendered
        assert "LIMIT 1000" in rendered

    def test_incremental_with_sampling_table(self):
        query = _build_query(
            "myschema", "events", True, "table", "id", IncrementalFieldType.Integer, 100, add_sampling=True
        )
        rendered = self._render(query)
        assert "TABLESAMPLE SYSTEM (1)" in rendered
        assert '"id"' in rendered
        assert "LIMIT 1000" in rendered

    def test_incremental_with_sampling_view(self):
        query = _build_query(
            "myschema", "events", True, "view", "id", IncrementalFieldType.Integer, 100, add_sampling=True
        )
        rendered = self._render(query)
        assert "random() < 0.01" in rendered
        assert '"id"' in rendered
        assert "LIMIT 1000" in rendered

    @pytest.mark.parametrize(
        "case_name,enabled_columns,primary_keys,should_use_incremental,incremental_field,incremental_type,last_value,must_contain,must_not_contain,ordered",
        [
            (
                "explicit_list_includes_pk",
                ["email", "name"],
                ["id"],
                False,
                None,
                None,
                None,
                ['"email"', '"name"', '"id"'],
                ["SELECT *"],
                None,
            ),
            (
                "preserves_user_order_pk_appended",
                ["zeta", "alpha"],
                ["id"],
                False,
                None,
                None,
                None,
                [],
                None,
                ['"zeta"', '"alpha"', '"id"'],
            ),
            (
                "includes_incremental_field",
                ["payload"],
                ["id"],
                True,
                "updated_at",
                IncrementalFieldType.Timestamp,
                "2024-01-01",
                ['"payload"', '"updated_at"', '"id"'],
                None,
                None,
            ),
            (
                "none_is_select_star",
                None,
                ["id"],
                False,
                None,
                None,
                None,
                ["SELECT *"],
                None,
                None,
            ),
            (
                "empty_keeps_only_pks_and_incremental",
                [],
                ["id"],
                False,
                None,
                None,
                None,
                ['"id"'],
                ["SELECT *"],
                None,
            ),
            # Guard against an invalid `SELECT  FROM` when no columns can be retained.
            (
                "empty_with_no_pks_or_incremental_falls_back_to_star",
                [],
                None,
                False,
                None,
                None,
                None,
                ["SELECT *"],
                None,
                None,
            ),
        ],
    )
    def test_enabled_columns_projection(
        self,
        case_name,
        enabled_columns,
        primary_keys,
        should_use_incremental,
        incremental_field,
        incremental_type,
        last_value,
        must_contain,
        must_not_contain,
        ordered,
    ):
        query = _build_query(
            "public",
            "events" if should_use_incremental else "users",
            should_use_incremental,
            "table",
            incremental_field,
            incremental_type,
            last_value,
            enabled_columns=enabled_columns,
            primary_keys=primary_keys,
        )
        rendered = self._render(query)
        for substring in must_contain or []:
            assert substring in rendered, f"[{case_name}] expected {substring!r} in {rendered!r}"
        for substring in must_not_contain or []:
            assert substring not in rendered, f"[{case_name}] expected {substring!r} NOT in {rendered!r}"
        if ordered:
            positions = [rendered.index(s) for s in ordered]
            assert positions == sorted(positions), f"[{case_name}] expected {ordered} in order in {rendered!r}"

    @pytest.mark.parametrize(
        "field_type,last_value,expected_operator",
        [
            # Date cursors must be inclusive — saving cursor='2026-05-13' and re-querying with
            # `>` skips every row that lands on 2026-05-13 after the cursor advanced.
            (IncrementalFieldType.Date, date(2026, 5, 13), ">="),
            (IncrementalFieldType.DateTime, datetime(2026, 5, 13, 1, 36, tzinfo=UTC), ">"),
            (IncrementalFieldType.Timestamp, datetime(2026, 5, 13, 1, 36, tzinfo=UTC), ">"),
            (IncrementalFieldType.Integer, 100, ">"),
        ],
    )
    def test_operator_matches_field_type(self, field_type, last_value, expected_operator):
        query = _build_query("public", "events", True, "table", "cursor", field_type, last_value)
        rendered = self._render(query)
        assert f'"cursor" {expected_operator} ' in rendered
        # The other operator never appears for the cursor column.
        wrong = ">" if expected_operator == ">=" else ">="
        assert f'"cursor" {wrong} ' not in rendered

    @pytest.mark.parametrize(
        "field_type,last_value,expected_operator",
        [
            (IncrementalFieldType.Date, date(2026, 5, 13), ">="),
            (IncrementalFieldType.DateTime, datetime(2026, 5, 13, 1, 36, tzinfo=UTC), ">"),
            (IncrementalFieldType.Integer, 100, ">"),
        ],
    )
    def test_count_query_operator_matches_field_type(self, field_type, last_value, expected_operator):
        query = _build_count_query("public", "events", True, "cursor", field_type, last_value)
        rendered = self._render(query)
        assert f'"cursor" {expected_operator} ' in rendered

    def test_windowed_mode_keeps_exclusive_lower_bound_for_date(self):
        # iterate_date_windows feeds previous_hi as next_lo; `>=` would re-fetch every
        # boundary date inside one run, so the upper_bound_inclusive path must stay `>`.
        query = _build_query(
            "public",
            "events",
            True,
            "table",
            "cursor",
            IncrementalFieldType.Date,
            date(2026, 5, 13),
            upper_bound_inclusive=date(2026, 5, 14),
        )
        rendered = self._render(query)
        assert '"cursor" > ' in rendered
        assert '"cursor" >= ' not in rendered

    def test_row_filter_full_refresh(self):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        assert 'WHERE "age" > 21' in rendered

    def test_row_filter_composes_with_incremental(self):
        query = _build_query(
            "public",
            "events",
            True,
            "table",
            "created_at",
            IncrementalFieldType.Timestamp,
            "2024-01-01",
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        assert '"created_at"' in rendered
        assert 'AND "age" > 21' in rendered
        assert rendered.rstrip().endswith('ORDER BY "created_at" ASC')

    def test_row_filter_in_list_renders_parenthesized(self):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            row_filters=[
                ValidatedRowFilter(column="age", operator="IN", value=[21, 30, 40], category=ColumnTypeCategory.INTEGER)
            ],
        )
        rendered = self._render(query)
        assert 'WHERE "age" IN (21, 30, 40)' in rendered

    def test_row_filter_composes_with_windowed_upper_bound(self):
        query = _build_query(
            "public",
            "events",
            True,
            "table",
            "cursor",
            IncrementalFieldType.Date,
            date(2026, 5, 13),
            upper_bound_inclusive=date(2026, 5, 14),
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        # Row filter is ANDed after the window's upper bound, before ORDER BY.
        assert '"cursor" <= ' in rendered
        assert 'AND "age" > 21' in rendered
        assert rendered.index('"cursor" <= ') < rendered.index('"age" > 21')

    def test_row_filter_not_applied_to_sampling(self):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            add_sampling=True,
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        assert '"age"' not in rendered

    def test_row_filter_string_value_is_escaped_literal(self):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            row_filters=[
                ValidatedRowFilter(
                    column="name", operator="=", value="x'; DROP TABLE y; --", category=ColumnTypeCategory.STRING
                )
            ],
        )
        rendered = self._render(query)
        assert "'x''; DROP TABLE y; --'" in rendered


class TestBuildXminQuery:
    def _render(self, composed: sql.Composed) -> str:
        return composed.as_string()

    def _bounds(
        self, *, lower=0, upper=5000, num_wraparound=0, wraparound_or_range=False, full_scan=False
    ) -> XminBounds:
        return XminBounds(
            lower=lower,
            upper=upper,
            ceiling_xid8=(num_wraparound << 32) | upper,
            num_wraparound=num_wraparound,
            wraparound_or_range=wraparound_or_range,
            full_scan=full_scan,
        )

    def test_full_scan_drops_the_xmin_window(self):
        query = _build_query(
            "public", "users", False, "table", None, None, None, xmin_bounds=self._bounds(full_scan=True)
        )
        rendered = self._render(query)
        assert f'xmin::text::bigint AS "{XMIN_PROJECTED_COLUMN}"' in rendered
        assert "xmin::text::bigint >=" not in rendered
        assert "xmin::text::bigint <" not in rendered
        assert rendered.rstrip().endswith("ORDER BY xmin::text::bigint ASC")

    def test_full_scan_count_query_counts_every_row(self):
        query = _build_count_query("public", "users", False, None, None, None, xmin_bounds=self._bounds(full_scan=True))
        rendered = self._render(query)
        assert "xmin::text::bigint >=" not in rendered
        assert "xmin::text::bigint <" not in rendered

    def test_steady_state_single_range(self):
        query = _build_query(
            "public", "users", False, "table", None, None, None, xmin_bounds=self._bounds(lower=100, upper=5000)
        )
        rendered = self._render(query)
        assert "xmin::text::bigint >= 100 AND xmin::text::bigint < 5000" in rendered

    def test_wraparound_or_range(self):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            xmin_bounds=self._bounds(lower=4000000000, upper=500, num_wraparound=1, wraparound_or_range=True),
        )
        rendered = self._render(query)
        assert "xmin::text::bigint >= 4000000000 OR xmin::text::bigint < 500" in rendered

    def test_projects_ph_xmin_alias(self):
        query = _build_query("public", "users", False, "table", None, None, None, xmin_bounds=self._bounds())
        rendered = self._render(query)
        # `*` is kept so the user's columns come back alongside the synthetic cursor.
        assert f'SELECT xmin::text::bigint AS "{XMIN_PROJECTED_COLUMN}", *' in rendered

    def test_row_filter_anded_into_predicate(self):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            xmin_bounds=self._bounds(lower=100, upper=5000),
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        assert 'AND "age" > 21' in rendered
        assert rendered.index("xmin::text::bigint < 5000") < rendered.index('"age" > 21')

    def test_sampling_appends_limit(self):
        query = _build_query(
            "public", "users", False, "table", None, None, None, add_sampling=True, xmin_bounds=self._bounds()
        )
        rendered = self._render(query)
        assert rendered.rstrip().endswith("LIMIT 1000")

    def test_count_query_uses_bounded_predicate(self):
        query = _build_count_query("public", "users", False, None, None, None, xmin_bounds=self._bounds(lower=100))
        rendered = self._render(query)
        assert "SELECT COUNT(*)" in rendered
        assert "xmin::text::bigint >= 100 AND xmin::text::bigint < 5000" in rendered

    # Every row one transaction wrote shares an xmin, so the cursor alone leaves huge ties — a
    # bulk-loaded table can be a single group. Offset paging needs the primary key to break them.
    @pytest.mark.parametrize(
        "offset_paging_keys,expected_suffix",
        [
            (None, "ORDER BY xmin::text::bigint ASC"),
            (["id"], 'ORDER BY xmin::text::bigint ASC, "id" ASC'),
        ],
    )
    def test_offset_paging_breaks_xmin_ties(self, offset_paging_keys, expected_suffix):
        query = _build_query(
            "public",
            "users",
            False,
            "table",
            None,
            None,
            None,
            xmin_bounds=self._bounds(),
            offset_paging_keys=offset_paging_keys,
        )
        assert self._render(query).rstrip().endswith(expected_suffix)


class TestCaptureXminCeiling:
    def _cursor(self, *, server_version: int, ceiling_xid8: int, ceiling_xid: int) -> MagicMock:
        cursor = MagicMock()
        cursor.connection.info.server_version = server_version
        cursor.fetchone.return_value = (ceiling_xid8, ceiling_xid)
        return cursor

    def test_requires_pg13(self):
        cursor = self._cursor(server_version=120000, ceiling_xid8=5000, ceiling_xid=5000)
        with pytest.raises(XminUnsupportedError, match="PostgreSQL 13"):
            _capture_xmin_ceiling(cursor, None, None, MagicMock())

    @parameterized.expand(
        [
            ("first_run", None, None),
            ("multi_wrap", 4000000000, 0),
        ]
    )
    def test_reads_whole_table_when_no_window_is_safe(self, _name, stored_last_value, stored_num_wraparound):
        # Backfills and multi-wrap re-reads can't use a 32-bit window: `ceiling_xid` is only the low
        # half of the ceiling, so tuples written in earlier epochs sit above it.
        cursor = self._cursor(server_version=150000, ceiling_xid8=(12 << 32) | 500, ceiling_xid=500)
        bounds = _capture_xmin_ceiling(cursor, stored_last_value, stored_num_wraparound, MagicMock())
        assert bounds.full_scan is True
        assert bounds.ceiling_xid8 == (12 << 32) | 500
        assert bounds.num_wraparound == 12

    def test_steady_state_uses_stored_lower_bound(self):
        cursor = self._cursor(server_version=150000, ceiling_xid8=5000, ceiling_xid=5000)
        bounds = _capture_xmin_ceiling(cursor, 100, 0, MagicMock())
        assert bounds.lower == 100
        assert bounds.wraparound_or_range is False
        assert bounds.full_scan is False

    def test_single_wrap_sets_or_range(self):
        # Epoch advanced by exactly 1 since last sync.
        cursor = self._cursor(server_version=150000, ceiling_xid8=(1 << 32) | 500, ceiling_xid=500)
        bounds = _capture_xmin_ceiling(cursor, 4000000000, 0, MagicMock())
        assert bounds.num_wraparound == 1
        assert bounds.wraparound_or_range is True
        assert bounds.lower == 4000000000
        assert bounds.full_scan is False


class TestXminBackfillAgainstPostgres:
    @pytest.mark.django_db
    def test_backfill_reads_tuples_above_the_ceiling_remainder(self):
        # Reproduces the reported silent data loss. On a cluster past a wraparound the ceiling's
        # low 32 bits are a small remainder while every tuple written in an earlier epoch keeps a
        # much larger raw `xmin`, so the old `[0, remainder)` backfill window matched no rows and
        # the run still completed and advanced the cursor.
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE xmin_wraparound_probe (id int PRIMARY KEY)")
            dj_cursor.execute("INSERT INTO xmin_wraparound_probe SELECT generate_series(1, 10)")
            dj_cursor.execute("SELECT MIN(xmin::text::bigint) FROM xmin_wraparound_probe")
            lowest_tuple_xmin = dj_cursor.fetchone()[0]

            snapshot_cursor = MagicMock()
            snapshot_cursor.connection.info.server_version = 150000
            snapshot_cursor.fetchone.return_value = ((12 << 32) | lowest_tuple_xmin,)
            bounds = _capture_xmin_ceiling(snapshot_cursor, None, None, MagicMock())

            dj_cursor.execute(
                _build_query("public", "xmin_wraparound_probe", False, "table", None, None, None, xmin_bounds=bounds)
            )
            assert len(dj_cursor.fetchall()) == 10

            dj_cursor.execute(
                _build_count_query("public", "xmin_wraparound_probe", False, None, None, None, xmin_bounds=bounds)
            )
            assert dj_cursor.fetchone()[0] == 10


_ABORTED_TRANSACTION_ERRORS = [
    psycopg.errors.InFailedSqlTransaction(
        "current transaction is aborted, commands ignored until end of transaction block"
    ),
    # A DuckDB-backed Postgres-wire engine reports the same state as a generic InternalError.
    psycopg.errors.InternalError("TransactionContext Error: Current transaction is aborted (please ROLLBACK)"),
]


class TestXminCapableTablesFromConn:
    def test_pg12_is_never_xmin_capable(self):
        # The PG13 guard short-circuits before any catalog query runs.
        connection = MagicMock()
        connection.info.server_version = 120000
        assert _xmin_capable_tables_from_conn(connection, "public", None) == set()
        connection.cursor.assert_not_called()

    @pytest.mark.parametrize("exc", _ABORTED_TRANSACTION_ERRORS)
    def test_aborted_transaction_is_not_logged(self, exc):
        connection = MagicMock()
        connection.closed = False
        connection.broken = False
        connection.info.server_version = 150000
        connection.cursor.return_value.__enter__.return_value.execute.side_effect = exc
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.structlog.get_logger"
        ) as get_logger_mock:
            result = _xmin_capable_tables_from_conn(connection, "public", ["t"])
        assert result == set()
        get_logger_mock.return_value.warning.assert_not_called()


class TestBuildPartitionQuery:
    def _render(self, composed: sql.Composed) -> str:
        return composed.as_string()

    def test_full_refresh_targets_child_relation(self):
        query = build_partition_query(
            "public",
            "events_2026_01",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
        )
        rendered = self._render(query)
        assert '"public"."events_2026_01"' in rendered
        assert "WHERE" not in rendered

    def test_incremental_applies_cursor_filter(self):
        query = build_partition_query(
            "public",
            "events_2026_01",
            should_use_incremental_field=True,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2026-01-15",
        )
        rendered = self._render(query)
        assert '"public"."events_2026_01"' in rendered
        assert '"created_at" > ' in rendered
        assert "'2026-01-15'" in rendered
        assert "ORDER BY" in rendered

    def test_incremental_raises_without_field(self):
        with pytest.raises(ValueError, match="incremental_field and incremental_field_type can't be None"):
            build_partition_query(
                "public",
                "events_2026_01",
                should_use_incremental_field=True,
                incremental_field=None,
                incremental_field_type=None,
                db_incremental_field_last_value=None,
            )

    @pytest.mark.parametrize(
        "field_type,last_value,expected_operator",
        [
            (IncrementalFieldType.Date, date(2026, 5, 13), ">="),
            (IncrementalFieldType.DateTime, datetime(2026, 5, 13, 1, 36, tzinfo=UTC), ">"),
            (IncrementalFieldType.Integer, 100, ">"),
        ],
    )
    def test_operator_matches_field_type(self, field_type, last_value, expected_operator):
        query = build_partition_query(
            "public",
            "events_2026_01",
            should_use_incremental_field=True,
            incremental_field="cursor",
            incremental_field_type=field_type,
            db_incremental_field_last_value=last_value,
        )
        rendered = self._render(query)
        assert f'"cursor" {expected_operator} ' in rendered

    def test_empty_string_last_value_falls_back_to_initial_value(self):
        query = build_partition_query(
            "public",
            "events_2026_01",
            should_use_incremental_field=True,
            incremental_field="cursor",
            incremental_field_type=IncrementalFieldType.Numeric,
            db_incremental_field_last_value="",
        )
        rendered = self._render(query)
        assert "''" not in rendered
        assert '"cursor" > 0' in rendered

    def test_row_filter_full_refresh(self):
        query = build_partition_query(
            "public",
            "events_2026_01",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        assert 'WHERE "age" > 21' in rendered

    def test_row_filter_composes_with_incremental(self):
        query = build_partition_query(
            "public",
            "events_2026_01",
            should_use_incremental_field=True,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2026-01-15",
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        rendered = self._render(query)
        assert '"created_at" > ' in rendered
        assert 'AND "age" > 21' in rendered
        assert rendered.rstrip().endswith('ORDER BY "created_at" ASC')


class TestBuildCountQuery:
    def _render(self, composed: sql.Composed) -> str:
        return composed.as_string()

    def test_full_refresh_count_query(self):
        query = _build_count_query("public", "users", False, None, None, None)
        rendered = self._render(query)
        assert "SELECT COUNT(*)" in rendered
        assert '"public"."users"' in rendered
        assert "WHERE" not in rendered
        assert "ORDER BY" not in rendered
        assert "FROM (" not in rendered

    def test_incremental_count_query(self):
        query = _build_count_query("public", "events", True, "created_at", IncrementalFieldType.Timestamp, "2024-01-01")
        rendered = self._render(query)
        assert "SELECT COUNT(*)" in rendered
        assert '"public"."events"' in rendered
        assert '"created_at"' in rendered
        assert "'2024-01-01'" in rendered
        assert "ORDER BY" not in rendered
        assert "FROM (" not in rendered

    def test_empty_string_last_value_falls_back_to_initial_value(self):
        query = _build_count_query("public", "events", True, "cursor", IncrementalFieldType.Numeric, "")
        rendered = self._render(query)
        assert "''" not in rendered
        assert '"cursor" > 0' in rendered


class TestIsPartitionedTable:
    @pytest.mark.parametrize(
        "setup_ddl, table_name, expected",
        [
            (
                [
                    "CREATE TABLE test_is_part (id INTEGER, created_at DATE NOT NULL, PRIMARY KEY (id, created_at)) PARTITION BY RANGE (created_at)",
                    "CREATE TABLE test_is_part_2026 PARTITION OF test_is_part FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')",
                ],
                "test_is_part",
                True,
            ),
            (
                ["CREATE TABLE test_is_regular (id SERIAL PRIMARY KEY, data TEXT)"],
                "test_is_regular",
                False,
            ),
            ([], "does_not_exist_xyz", False),
        ],
    )
    @pytest.mark.django_db
    def test_is_partitioned_table(self, setup_ddl, table_name, expected):
        with django_connection.cursor() as dj_cursor:
            for stmt in setup_ddl:
                dj_cursor.execute(stmt)
            assert _is_partitioned_table(cast(Any, dj_cursor), "public", table_name) is expected


@pytest.fixture
def autocommit_pg_connection():
    # Raw autocommit connection to the test DB — mirrors how discovery connects in production
    # (no shared transaction). The default django_db cursor runs inside a transaction and can't
    # exercise the isolation path.
    sd = django_connection.settings_dict
    conn = psycopg.connect(
        host=sd["HOST"] or None,
        port=sd["PORT"] or None,
        dbname=sd["NAME"],
        user=sd["USER"] or None,
        password=sd["PASSWORD"] or None,
        autocommit=True,
    )
    try:
        yield conn
    finally:
        conn.close()


class TestGetTableChunkSize:
    @pytest.mark.django_db
    def test_failing_probe_isolated_by_autocommit(self, autocommit_pg_connection):
        # A failing probe falls back to DEFAULT_CHUNK_SIZE and, under autocommit, doesn't poison
        # the connection for later probes.
        logger = structlog.get_logger()
        with autocommit_pg_connection.cursor() as cursor:
            inner_query = sql.SQL("SELECT * FROM does_not_exist_chunk_probe").format()

            chunk_size = _get_table_chunk_size(cast(Any, cursor), inner_query, logger).batch_rows
            assert chunk_size == DEFAULT_CHUNK_SIZE

            cursor.execute("SELECT 1")
            assert cursor.fetchone()[0] == 1

    @pytest.mark.django_db
    def test_common_wide_rows_shrink_the_fetch_without_shrinking_the_batch(self):
        # Wide rows sitting between the p95 and the p99: too rare to move the batch, common
        # enough to fill a FETCH.
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TEMP TABLE wide_rows (id int, payload text)")
            dj_cursor.execute("INSERT INTO wide_rows SELECT g, 'x' FROM generate_series(1, 200) g")
            dj_cursor.execute(
                "INSERT INTO wide_rows SELECT g, repeat('x', 1024 * 1024) FROM generate_series(201, 206) g"
            )

            chunking = _get_table_chunk_size(cast(Any, dj_cursor), sql.SQL("SELECT * FROM wide_rows").format(), logger)

        # The p95 still sees a narrow row, so the batch stays large; the FETCH does not.
        assert chunking.batch_rows > 100_000
        assert chunking.fetch_rows < 200

    @pytest.mark.django_db
    def test_a_lone_wide_row_does_not_shrink_the_fetch(self):
        # One outlier among two hundred cannot fill a page, and the FETCH cap is a ceiling the
        # reader can never grow back above — so pricing the whole table off it would strand every
        # later fetch at a handful of rows for one row's sake.
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TEMP TABLE lone_wide_row (id int, payload text)")
            dj_cursor.execute("INSERT INTO lone_wide_row SELECT g, 'x' FROM generate_series(1, 200) g")
            dj_cursor.execute("INSERT INTO lone_wide_row VALUES (201, repeat('x', 1024 * 1024))")

            chunking = _get_table_chunk_size(
                cast(Any, dj_cursor), sql.SQL("SELECT * FROM lone_wide_row").format(), logger
            )

        assert chunking.fetch_rows == chunking.batch_rows

    @pytest.mark.django_db
    def test_statement_timeout_falls_back_without_poisoning_transaction(self):
        # The estimation query wraps the sample in octet_length(t::text), which can exceed the
        # source's statement_timeout on tables whose rows trigger slow validator functions. A
        # cancelled probe must degrade to DEFAULT_CHUNK_SIZE, not crash the whole import — the
        # streaming read loop has its own dedicated QueryCanceled handling.
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            # Tight timeout + a deliberately slow probe reproduces a real QueryCanceled.
            dj_cursor.execute("SET LOCAL statement_timeout = '100ms'")
            inner_query = sql.SQL("SELECT pg_sleep(3) AS c").format()

            chunk_size = _get_table_chunk_size(cast(Any, dj_cursor), inner_query, logger).batch_rows
            assert chunk_size == DEFAULT_CHUNK_SIZE

            # Savepoint rollback leaves the connection usable for the rest of setup.
            dj_cursor.execute("SELECT 1")
            assert dj_cursor.fetchone()[0] == 1

    class _ProbeCursor:
        def __init__(self, row):
            self._row = row
            self.connection = mock.Mock(autocommit=True)

        def execute(self, *args, **kwargs):
            return None

        def fetchall(self):
            return []

        def fetchone(self):
            return self._row

    def test_a_row_wider_than_the_budget_still_reads_one_row_at_a_time(self):
        # Flooring the division to zero reads `FETCH FORWARD 0`, and an empty page is
        # indistinguishable from the end of the result set — the table would sync as empty.
        wider_than_the_budget = float(DEFAULT_TABLE_SIZE_BYTES * 2)
        cursor = self._ProbeCursor((wider_than_the_budget, wider_than_the_budget, int(wider_than_the_budget)))

        chunking = _get_table_chunk_size(cast(Any, cursor), sql.SQL("SELECT 1").format(), structlog.get_logger())

        assert chunking.batch_rows == 1
        assert chunking.fetch_rows == 1

    @parameterized.expand(
        [
            ("cap_binds_hard", 400.0, 3.0 * 1024 * 1024, "info"),
            ("cap_at_exactly_ten_times", 1024.0, 10240, "info"),
            ("cap_just_short_of_ten_times", 1024.0, 10239, "debug"),
            ("cap_barely_moves", 400.0, 420.0, "debug"),
            ("no_cap_at_all", 400.0, 400.0, "debug"),
        ]
    )
    def test_the_probe_reports_at_info_only_when_the_page_cap_binds(self, _name, p95, p99, expected_level):
        cursor = self._ProbeCursor((p95, p99, int(p99)))
        logger = mock.Mock()

        _get_table_chunk_size(cast(Any, cursor), sql.SQL("SELECT 1").format(), logger)

        levels = [
            level
            for level in ("info", "debug")
            if any("CHUNK_SIZE" in str(call) for call in getattr(logger, level).call_args_list)
        ]
        assert levels == [expected_level]

    def test_a_sample_that_measured_nothing_falls_back(self):
        # NULL percentiles mean no row was measured, not that rows are one byte wide. Reading
        # that as a size derives a 150-million-row chunk, and with no page cap in play the chunk
        # is what sizes the FETCH, so the read asks for the whole table in one page.
        cursor = self._ProbeCursor((None, None, None))

        chunking = _get_table_chunk_size(cast(Any, cursor), sql.SQL("SELECT 1").format(), structlog.get_logger())

        assert chunking == _TableChunking(batch_rows=DEFAULT_CHUNK_SIZE, fetch_rows=DEFAULT_CHUNK_SIZE)


class TestSizeSamplePercent:
    @parameterized.expand(
        [
            ("no_estimate", None, None),
            ("zero_estimate", 0, None),
            ("smaller_than_the_target", 400, 100.0),
            ("large_table", 2_000_000, 0.05),
            ("beyond_the_floor", 10_000_000_000, MIN_SIZE_SAMPLE_PERCENT),
        ]
    )
    def test_scales_the_sample_to_the_table(self, _name, row_estimate, expected):
        assert _size_sample_percent(row_estimate) == expected


class TestFetchRowsFor:
    @parameterized.expand(
        [
            # Nothing measured has to leave the whole-batch FETCH alone, or every table pays
            # round trips for a risk only some of them carry.
            ("unmeasured", None, 100_000, 100_000),
            ("zero", 0, 100_000, 100_000),
            # A uniform table's p99 is close to its p95, so the FETCH barely moves.
            ("uniform_rows", 2 * 1024, 100_000, 76_800),
            # Wide rows common enough to fill a page are what the cap exists for.
            ("wide_rows", 3 * 1024 * 1024, 100_000, 50),
            ("wider_than_the_budget", 400 * 1024 * 1024, 100_000, 1),
        ]
    )
    def test_derives_the_fetch_from_the_p99_row(self, _name, wide_row_bytes, batch_rows, expected):
        assert _fetch_rows_for(batch_rows, wide_row_bytes) == expected


class TestSamplingQuery:
    def _sampling_query(self, sample_percent):
        return _build_query(
            "public",
            "events",
            False,
            "table",
            None,
            None,
            None,
            add_sampling=True,
            sample_percent=sample_percent,
        ).as_string()

    def test_a_sized_sample_is_not_truncated_to_the_head_of_the_table(self):
        # A sample scan reads blocks in physical order, so a target-sized LIMIT over a fixed 1%
        # only ever measures the front of the table — blind to a region that widens later.
        query = self._sampling_query(0.05)

        assert "TABLESAMPLE SYSTEM (0.05)" in query
        assert f"LIMIT {SIZE_SAMPLE_MAX_ROWS}" in query

    def test_falls_back_to_the_fixed_sample_without_an_estimate(self):
        query = self._sampling_query(None)

        assert "TABLESAMPLE SYSTEM (1)" in query
        assert f"LIMIT {SIZE_SAMPLE_TARGET_ROWS}" in query

    def _incremental_sampling_query(self, sample_percent):
        return _build_query(
            "public",
            "events",
            True,
            "table",
            "id",
            IncrementalFieldType.Integer,
            0,
            add_sampling=True,
            sample_percent=sample_percent,
        ).as_string()

    @parameterized.expand(
        [
            # A small table is one page, and a 1% page sample misses it ~99 times in 100, so the
            # sync measures nothing and has to guess at its row size.
            ("small_table_is_measured_whole", 100.0, "TABLESAMPLE SYSTEM (100.0)"),
            # Below the floor the sample stays what it has always been, because the estimate
            # describes the table and the query reads a slice of it.
            ("large_table_keeps_the_fixed_sample", 0.05, "TABLESAMPLE SYSTEM (1.0)"),
            ("no_estimate_keeps_the_fixed_sample", None, "TABLESAMPLE SYSTEM (1)"),
        ]
    )
    def test_the_incremental_sample_never_draws_fewer_pages_than_before(self, _name, sample_percent, expected):
        assert expected in self._incremental_sampling_query(sample_percent)


class TestGetRowsToSync:
    # Mirrors a misconfigured incremental field: COUNT(*) over a column that doesn't exist.
    _FAILING_COUNT_QUERY = sql.SQL("SELECT COUNT(*) FROM {table} WHERE {col} > 0").format(
        table=sql.Identifier("information_schema", "tables"),
        col=sql.Identifier("does_not_exist_count_col"),
    )

    @pytest.mark.django_db
    def test_failing_count_query_falls_back_to_zero_without_capturing(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            with patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
            ) as mock_capture:
                rows = _get_rows_to_sync(cast(Any, dj_cursor), self._FAILING_COUNT_QUERY, logger)

        # Best-effort estimate falls back to 0 and never reports the handled failure.
        assert rows == 0
        mock_capture.assert_not_called()

    @pytest.mark.django_db
    def test_failing_count_isolated_by_autocommit(self, autocommit_pg_connection):
        # Regression for the reported incident: a read-replica recovery conflict cancels the
        # rows-to-sync COUNT(*). Under autocommit the failure stays contained — returns 0 and
        # leaves the connection usable — instead of poisoning a shared transaction.
        logger = structlog.get_logger()
        with autocommit_pg_connection.cursor() as cursor:
            assert _get_rows_to_sync(cast(Any, cursor), self._FAILING_COUNT_QUERY, logger) == 0

            cursor.execute("SELECT 1")
            assert cursor.fetchone()[0] == 1

    def test_temp_file_limit_error_still_raises(self):
        logger = structlog.get_logger()

        cursor = mock.MagicMock()
        cursor.execute.side_effect = Exception("temporary file size exceeds temp_file_limit (1048576kB)")
        count_query = _build_count_query("public", "users", False, None, None, None)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as mock_capture:
            with pytest.raises(TemporaryFileSizeExceedsLimitException):
                _get_rows_to_sync(cast(Any, cursor), count_query, logger)

        # The temp-file signal is actionable, so it propagates rather than being swallowed.
        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "should_use_incremental_field,expect_raise",
        [
            # Full-table sync: the COUNT is a full scan while extraction streams sequentially via a
            # server cursor, so a statement_timeout here says nothing about whether extraction will
            # succeed. It must degrade to an unknown total (0), not fail setup with a raw, retryable
            # QueryCanceled that floods error tracking and Temporal re-attempts forever.
            (False, False),
            # Incremental sync: the COUNT shares its WHERE with the chunked read, so the timeout is
            # predictive — re-raise so the caller surfaces the "add an index" guidance.
            (True, True),
        ],
    )
    def test_statement_timeout_degrades_for_full_table_but_re_raises_for_incremental(
        self, should_use_incremental_field, expect_raise
    ):
        logger = structlog.get_logger()

        cursor = mock.MagicMock()
        cursor.execute.side_effect = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        count_query = _build_count_query("public", "users", False, None, None, None)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as mock_capture:
            if expect_raise:
                with pytest.raises(psycopg.errors.QueryCanceled):
                    _get_rows_to_sync(
                        cast(Any, cursor),
                        count_query,
                        logger,
                        should_use_incremental_field=should_use_incremental_field,
                    )
            else:
                assert (
                    _get_rows_to_sync(
                        cast(Any, cursor),
                        count_query,
                        logger,
                        should_use_incremental_field=should_use_incremental_field,
                    )
                    == 0
                )

        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "estimate_on_timeout,expected",
        [
            (lambda: 1234, 1234),
            # No statistics yet for the table, and a view has none at all.
            (lambda: None, 0),
            # An xmin count has no catalog estimate, so it stays unknown.
            (None, 0),
        ],
        ids=["catalog_estimate", "no_statistics", "no_estimator"],
    )
    def test_unfiltered_count_past_its_deadline_gives_the_estimate(self, estimate_on_timeout, expected):
        cursor = self._cursor_past_the_count_deadline(connection_lost=False)
        count_query = _build_count_query("public", "users", False, None, None, None)

        rows = _get_rows_to_sync(
            cast(Any, cursor), count_query, structlog.get_logger(), estimate_on_timeout=estimate_on_timeout
        )

        assert rows == expected

    @staticmethod
    def _cursor_past_the_count_deadline(*, connection_lost: bool) -> mock.MagicMock:
        cursor = mock.MagicMock()
        cursor.connection.broken = connection_lost
        cursor.connection.closed = connection_lost
        cursor.execute.side_effect = [None, ClientDeadlineExceededError(UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS)]
        return cursor

    def test_unfiltered_count_deadline_that_cost_the_connection_ends_the_attempt(self):
        # After the socket shutdown no statement can run, so an estimate of 0 here would send the
        # setup into its reconnect loop, which runs the same count again.
        cursor = self._cursor_past_the_count_deadline(connection_lost=True)
        count_query = _build_count_query("public", "users", False, None, None, None)

        with pytest.raises(ClientDeadlineExceededError):
            _get_rows_to_sync(cast(Any, cursor), count_query, structlog.get_logger(), estimate_on_timeout=lambda: 1234)

    def test_incremental_count_past_the_client_deadline_stays_retryable(self):
        # The incremental handlers read `QueryCanceled` as "add an index", which stops the sync.
        cursor = mock.MagicMock()
        cursor.execute.side_effect = [None, ClientDeadlineExceededError(660)]
        count_query = _build_count_query("public", "users", False, None, None, None)

        with pytest.raises(ClientDeadlineExceededError):
            _get_rows_to_sync(
                cast(Any, cursor),
                count_query,
                structlog.get_logger(),
                should_use_incremental_field=True,
                estimate_on_timeout=lambda: 1234,
            )

    @pytest.mark.parametrize(
        "should_use_incremental_field,expected_deadlines",
        [
            # The `EXPLAIN` has its own limit for both. Only the unfiltered count gets the short one.
            (False, [EXPLAIN_CLIENT_DEADLINE_SECONDS, UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS]),
            (True, [EXPLAIN_CLIENT_DEADLINE_SECONDS]),
        ],
        ids=["full_table", "incremental"],
    )
    def test_only_the_unfiltered_count_gets_the_short_deadline(self, should_use_incremental_field, expected_deadlines):
        deadlines: list[float] = []

        @contextmanager
        def record_deadline(_connection: Any, timeout_seconds: float, **_kwargs: Any) -> Iterator[None]:
            deadlines.append(timeout_seconds)
            yield

        cursor = mock.MagicMock()
        cursor.fetchone.return_value = (7,)
        count_query = _build_count_query("public", "users", False, None, None, None)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.client_side_deadline",
            record_deadline,
        ):
            rows = _get_rows_to_sync(
                cast(Any, cursor),
                count_query,
                structlog.get_logger(),
                should_use_incremental_field=should_use_incremental_field,
            )

        assert rows == 7
        assert deadlines == expected_deadlines


class TestPartitionedTableChunkSizing:
    """Incremental reads use per-child partition queries; no parent FETCH chunk cap."""

    def test_no_partitioned_fetch_cap_exported(self) -> None:
        assert not hasattr(partitioned_tables_pkg, "PARTITIONED_TABLE_MAX_CHUNK_SIZE")
        assert "PARTITIONED_TABLE_MAX_CHUNK_SIZE" not in partitioned_tables_pkg.__all__


class TestGetEstimatedRowCountForPartitionedTable:
    @pytest.mark.django_db
    def test_returns_estimate_for_partitioned_table(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_est_count_partitioned (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_est_count_partitioned_q1
                PARTITION OF test_est_count_partitioned
                FOR VALUES FROM ('2026-01-01') TO ('2026-04-01')
            """)
            dj_cursor.execute("""
                CREATE TABLE test_est_count_partitioned_q2
                PARTITION OF test_est_count_partitioned
                FOR VALUES FROM ('2026-04-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("""
                INSERT INTO test_est_count_partitioned (created_at)
                SELECT '2026-01-15'::date + (g % 2) * interval '3 months'
                FROM generate_series(1, 200) g
            """)
            dj_cursor.execute("ANALYZE test_est_count_partitioned")

            result = _get_estimated_row_count_for_partitioned_table(
                cast(Any, dj_cursor), "public", "test_est_count_partitioned", logger
            )
            assert result is not None
            # reltuples is approximate; 200 rows should be close
            assert 150 <= result <= 250

    @pytest.mark.django_db
    def test_returns_none_for_non_partitioned_table(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_est_count_regular (id SERIAL PRIMARY KEY, data TEXT)")
            dj_cursor.execute("INSERT INTO test_est_count_regular (data) SELECT 'x' FROM generate_series(1, 50)")
            dj_cursor.execute("ANALYZE test_est_count_regular")

            result = _get_estimated_row_count_for_partitioned_table(
                cast(Any, dj_cursor), "public", "test_est_count_regular", logger
            )
            # No child partitions → partition_count == 0 → function returns None
            assert result is None

    @pytest.mark.django_db
    def test_returns_none_when_partitions_partially_analyzed(self):
        """Mixed analyzed + unanalyzed partitions must not sum reltuples naively.

        reltuples = -1 on never-analyzed partitions would under-count if summed.
        We require all partitions analyzed before trusting reltuples.
        """
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_est_count_partial (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_est_count_partial_q1
                PARTITION OF test_est_count_partial
                FOR VALUES FROM ('2026-01-01') TO ('2026-04-01')
            """)
            dj_cursor.execute("""
                CREATE TABLE test_est_count_partial_q2
                PARTITION OF test_est_count_partial
                FOR VALUES FROM ('2026-04-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("""
                INSERT INTO test_est_count_partial (created_at)
                SELECT '2026-01-15'::date + (g % 2) * interval '3 months'
                FROM generate_series(1, 200) g
            """)
            # Analyze only the first partition — second remains reltuples=-1.
            dj_cursor.execute("ANALYZE test_est_count_partial_q1")

            # reltuples unreliable; n_live_tup is 0 inside test transaction →
            # function returns None, forcing exact COUNT(*) fallback.
            result = _get_estimated_row_count_for_partitioned_table(
                cast(Any, dj_cursor), "public", "test_est_count_partial", logger
            )
            assert result is None

    @pytest.mark.django_db
    def test_returns_none_without_analyze(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_est_count_no_analyze (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_est_count_no_analyze_p1
                PARTITION OF test_est_count_no_analyze
                FOR VALUES FROM ('2026-01-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("""
                INSERT INTO test_est_count_no_analyze (created_at)
                SELECT '2026-03-01'::date FROM generate_series(1, 300)
            """)
            # Without ANALYZE, reltuples is -1 (PG14+). The stats collector
            # n_live_tup fallback also can't see rows inside a test transaction.
            # In production, committed inserts would be visible via n_live_tup.
            # Here the function returns None, causing a fallback to exact COUNT(*).
            result = _get_estimated_row_count_for_partitioned_table(
                cast(Any, dj_cursor), "public", "test_est_count_no_analyze", logger
            )
            assert result is None

    @pytest.mark.django_db
    def test_returns_none_for_empty_partitioned_table(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_est_count_empty (
                    id INTEGER,
                    created_at DATE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_est_count_empty_p1
                PARTITION OF test_est_count_empty
                FOR VALUES FROM ('2026-01-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("ANALYZE test_est_count_empty")

            # Both reltuples and n_live_tup are 0 — falls back to exact COUNT(*)
            result = _get_estimated_row_count_for_partitioned_table(
                cast(Any, dj_cursor), "public", "test_est_count_empty", logger
            )
            assert result is None


class TestGetPartitionSettings:
    @pytest.mark.django_db
    def test_partitioned_table_uses_catalog_fast_path(self):
        """On a partitioned parent, settings come from pg_inherits/reltuples,
        not a COUNT(*) + pg_table_size on the parent.
        """
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_ps_partitioned (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    payload TEXT,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_ps_partitioned_q1
                PARTITION OF test_ps_partitioned
                FOR VALUES FROM ('2026-01-01') TO ('2026-04-01')
            """)
            dj_cursor.execute("""
                CREATE TABLE test_ps_partitioned_q2
                PARTITION OF test_ps_partitioned
                FOR VALUES FROM ('2026-04-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("""
                INSERT INTO test_ps_partitioned (created_at, payload)
                SELECT '2026-01-15'::date + (g % 2) * interval '3 months',
                       repeat('x', 256)
                FROM generate_series(1, 500) g
            """)
            dj_cursor.execute("ANALYZE test_ps_partitioned")

            result = _get_partition_settings(cast(Any, dj_cursor), "public", "test_ps_partitioned", logger)
            assert result is not None
            assert result.partition_count >= 1
            assert result.partition_size > 0

    @pytest.mark.django_db
    def test_partitioned_table_returns_none_when_any_partition_unanalyzed(self):
        """Mixed analyzed + unanalyzed partitions must not produce a setting —
        the catalog numbers are stale, so fall through to exact scan.
        """
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_ps_partial (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_ps_partial_q1
                PARTITION OF test_ps_partial
                FOR VALUES FROM ('2026-01-01') TO ('2026-04-01')
            """)
            dj_cursor.execute("""
                CREATE TABLE test_ps_partial_q2
                PARTITION OF test_ps_partial
                FOR VALUES FROM ('2026-04-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("""
                INSERT INTO test_ps_partial (created_at)
                SELECT '2026-01-15'::date + (g % 2) * interval '3 months'
                FROM generate_series(1, 200) g
            """)
            dj_cursor.execute("ANALYZE test_ps_partial_q1")

            result = _get_partition_settings_for_partitioned_table(
                cast(Any, dj_cursor), "public", "test_ps_partial", logger
            )
            assert result is None

    @pytest.mark.django_db
    def test_non_partitioned_table_still_uses_legacy_query(self):
        """Regular tables must skip the catalog fast path and go through the
        original COUNT(*) + pg_table_size query.
        """
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_ps_regular (id SERIAL PRIMARY KEY, data TEXT)")
            dj_cursor.execute("INSERT INTO test_ps_regular (data) SELECT repeat('x', 128) FROM generate_series(1, 200)")
            dj_cursor.execute("ANALYZE test_ps_regular")

            result = _get_partition_settings(cast(Any, dj_cursor), "public", "test_ps_regular", logger)
            assert result is not None
            assert result.partition_size > 0

    def test_missing_table_falls_back_to_none_without_capturing(self):
        # The selected table was dropped/renamed before this best-effort probe, so psycopg raises
        # UndefinedTable (42P01). The real extraction query surfaces "does not exist" through the
        # non-retryable path, so this helper must degrade quietly (None) instead of flooding error
        # tracking with a handled duplicate.
        logger = structlog.get_logger()

        cursor = mock.MagicMock()
        cursor.execute.side_effect = psycopg.errors.UndefinedTable('relation "public.store_source" does not exist')

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as mock_capture:
            result = _get_partition_settings(cast(Any, cursor), "public", "store_source", logger, is_partitioned=False)

        assert result is None
        mock_capture.assert_not_called()

    def test_reuses_passed_is_partitioned_flag(self):
        # When the caller already knows the table is partitioned, skip re-detecting it.
        logger = structlog.get_logger()
        cursor = mock.MagicMock()
        sentinel = object()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._is_partitioned_table"
            ) as mock_detect,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._get_partition_settings_for_partitioned_table",
                return_value=sentinel,
            ) as mock_partitioned,
        ):
            result = _get_partition_settings(cast(Any, cursor), "public", "t", logger, is_partitioned=True)

        mock_detect.assert_not_called()
        mock_partitioned.assert_called_once()
        assert result is sentinel

    def test_recovery_conflict_returns_none_without_capturing(self):
        # Regression: a read-replica recovery conflict cancels the best-effort sizing query.
        # It's transient and the row-streaming reader retries it in-process, so degrade to None
        # without flooding error tracking with a handled condition.
        logger = structlog.get_logger()
        cursor = mock.MagicMock()
        cursor.execute.side_effect = psycopg.errors.SerializationFailure(
            "canceling statement due to conflict with recovery"
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _get_partition_settings(cast(Any, cursor), "public", "t", logger, is_partitioned=False)

        assert result is None
        capture_mock.assert_not_called()

    @pytest.mark.django_db
    def test_failing_sizing_query_falls_back_to_none_without_capturing(self):
        logger = structlog.get_logger()

        # The sizing query runs against a table that doesn't exist — stands in for an
        # upstream/source-side failure (e.g. a misbehaving extension index on the source DB)
        # that is already tolerated by falling back to default partition settings.
        with django_connection.cursor() as dj_cursor:
            with patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
            ) as mock_capture:
                result = _get_partition_settings(cast(Any, dj_cursor), "public", "does_not_exist_ps_table", logger)

        # Best-effort sizing falls back to None and never reports the handled failure.
        assert result is None
        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "exc",
        [
            # Direct read-replica recovery conflict on the sizing query.
            psycopg.errors.SerializationFailure("canceling statement due to conflict with recovery"),
            # Downstream symptom: an earlier best-effort query in this transaction hit the transient
            # condition above and left it in INERROR, so the sizing query fails with this instead.
            psycopg.errors.InFailedSqlTransaction(
                "current transaction is aborted, commands ignored until end of transaction block"
            ),
        ],
    )
    def test_handled_transient_errors_return_none_without_capturing(self, exc):
        # Both are handled, transient conditions that resurface (and are classified) via the real
        # extraction query, so partition sizing must degrade to None without flooding error tracking.
        logger = structlog.get_logger()
        cursor = mock.MagicMock()
        cursor.execute.side_effect = exc

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _get_partition_settings(cast(Any, cursor), "public", "t", logger, is_partitioned=False)

        assert result is None
        capture_mock.assert_not_called()

    def test_temp_file_limit_error_still_raises(self):
        logger = structlog.get_logger()

        cursor = mock.MagicMock()
        cursor.execute.side_effect = Exception("temporary file size exceeds temp_file_limit (1048576kB)")

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as mock_capture:
            with pytest.raises(TemporaryFileSizeExceedsLimitException):
                _get_partition_settings(cast(Any, cursor), "public", "users", logger)

        # The temp-file signal is actionable, so it propagates rather than being swallowed.
        mock_capture.assert_not_called()


class TestPostgreSQLColumnToArrowField:
    @pytest.mark.parametrize(
        "data_type,expected_arrow_type",
        [
            ("bigint", pa.int64()),
            ("integer", pa.int32()),
            ("smallint", pa.int16()),
            ("real", pa.float32()),
            ("double precision", pa.float64()),
            ("text", pa.string()),
            ("varchar", pa.string()),
            ("character varying", pa.string()),
            ("date", pa.date32()),
            ("time", pa.time64("us")),
            ("time without time zone", pa.time64("us")),
            ("timestamp", pa.timestamp("us")),
            ("timestamp without time zone", pa.timestamp("us")),
            ("timestamptz", pa.timestamp("us", tz="UTC")),
            ("timestamp with time zone", pa.timestamp("us", tz="UTC")),
            ("interval", pa.duration("us")),
            ("boolean", pa.bool_()),
            ("bytea", pa.binary()),
            ("uuid", pa.string()),
            ("json", pa.string()),
            ("jsonb", pa.string()),
        ],
    )
    def test_type_mappings(self, data_type, expected_arrow_type):
        col = PostgreSQLColumn("test_col", data_type, nullable=True)
        field = col.to_arrow_field()
        assert field.type == expected_arrow_type
        assert field.name == "test_col"
        assert field.nullable is True

    def test_numeric_with_precision_and_scale(self):
        col = PostgreSQLColumn("price", "numeric", nullable=False, numeric_precision=10, numeric_scale=2)
        field = col.to_arrow_field()
        assert isinstance(field.type, pa.Decimal128Type)
        assert field.nullable is False

    def test_decimal_alias(self):
        col = PostgreSQLColumn("amount", "decimal", nullable=True, numeric_precision=18, numeric_scale=4)
        field = col.to_arrow_field()
        assert isinstance(field.type, pa.Decimal128Type)

    def test_numeric_raises_without_precision(self):
        col = PostgreSQLColumn("val", "numeric", nullable=True, numeric_precision=None, numeric_scale=None)
        with pytest.raises(TypeError, match="expected `numeric_precision` and `numeric_scale` to be `int`"):
            col.to_arrow_field()

    def test_numeric_raises_with_zero_precision(self):
        col = PostgreSQLColumn("val", "numeric", nullable=True, numeric_precision=0, numeric_scale=2)
        with pytest.raises(TypeError):
            col.to_arrow_field()

    def test_array_types_map_to_string(self):
        col = PostgreSQLColumn("tags", "text[]", nullable=True)
        field = col.to_arrow_field()
        assert field.type == pa.string()

    def test_integer_array(self):
        col = PostgreSQLColumn("ids", "integer[]", nullable=False)
        field = col.to_arrow_field()
        assert field.type == pa.string()

    def test_unknown_type_maps_to_string(self):
        col = PostgreSQLColumn("mystery", "citext", nullable=True)
        field = col.to_arrow_field()
        assert field.type == pa.string()

    def test_nullable_false(self):
        col = PostgreSQLColumn("id", "integer", nullable=False)
        field = col.to_arrow_field()
        assert field.nullable is False


class TestJsonAsStringLoader:
    @pytest.fixture
    def loader(self):
        return JsonAsStringLoader(oid=114)

    def test_loads_json_bytes(self, loader):
        assert loader.load(b'{"key": "value"}') == '{"key": "value"}'

    def test_loads_empty_object(self, loader):
        assert loader.load(b"{}") == "{}"

    def test_loads_array(self, loader):
        assert loader.load(b"[1, 2, 3]") == "[1, 2, 3]"

    def test_none_returns_none(self, loader):
        assert loader.load(None) is None

    def test_loads_unicode(self, loader):
        result = loader.load("héllo".encode())
        assert result == "héllo"


class TestRangeAsStringLoader:
    @pytest.fixture
    def loader(self):
        return RangeAsStringLoader(oid=3904)

    def test_loads_range_bytes(self, loader):
        assert loader.load(b"[4,6)") == "[4,6)"

    def test_loads_empty_range(self, loader):
        assert loader.load(b"empty") == "empty"

    def test_none_returns_none(self, loader):
        assert loader.load(None) is None

    def test_loads_unbounded_range(self, loader):
        assert loader.load(b"[,10)") == "[,10)"


class TestNetworkAsStringLoader:
    @pytest.fixture
    def loader(self):
        return NetworkAsStringLoader(oid=869)

    def test_loads_inet_address(self, loader):
        assert loader.load(b"192.168.1.1") == "192.168.1.1"

    def test_loads_cidr_network(self, loader):
        assert loader.load(b"192.168.1.0/24") == "192.168.1.0/24"

    def test_loads_ipv6(self, loader):
        assert loader.load(b"::1") == "::1"

    def test_none_returns_none(self, loader):
        assert loader.load(None) is None


class TestLenientTextLoader:
    @pytest.mark.parametrize(
        "encoding,data,expected",
        [
            (None, b"plain text", "plain text"),
            (None, "café 日本".encode(), "café 日本"),
            (None, b"\xff\xd8\xffbinary", "\ufffd\ufffd\ufffdbinary"),
            (None, memoryview(b"ok\xfe"), "ok\ufffd"),
            (None, None, None),
            ("utf-8", b"ok\xff", "ok\ufffd"),
            ("iso8859-1", "café".encode("latin-1"), "café"),
            ("ascii", b"caf\xc3\xa9\xff", "café\ufffd"),
        ],
    )
    def test_load(self, encoding, data, expected):
        context = (
            SimpleNamespace(connection=SimpleNamespace(info=SimpleNamespace(encoding=encoding))) if encoding else None
        )
        assert LenientTextLoader(oid=25, context=context).load(data) == expected


class TestSSLRequiredAfterDate:
    def test_date_value(self):
        assert SSL_REQUIRED_AFTER_DATE == datetime(2026, 2, 18, tzinfo=UTC)

    def test_timezone_aware(self):
        assert SSL_REQUIRED_AFTER_DATE.tzinfo is not None


class TestGetPrimaryKeys:
    @pytest.mark.django_db
    def test_returns_primary_keys_for_table(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_pk_table (
                    id INTEGER PRIMARY KEY,
                    name TEXT
                )
            """)
            result = _get_primary_keys(cast(Any, dj_cursor), "public", "test_pk_table", logger)
            assert result is not None
            assert "id" in result

    @pytest.mark.django_db
    def test_returns_none_for_table_without_primary_key(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_no_pk_table (
                    id INTEGER,
                    name TEXT
                )
            """)
            result = _get_primary_keys(cast(Any, dj_cursor), "public", "test_no_pk_table", logger)
            assert result is None

    @pytest.mark.django_db
    def test_returns_composite_primary_keys(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_composite_pk_table (
                    org_id INTEGER,
                    user_id INTEGER,
                    name TEXT,
                    PRIMARY KEY (org_id, user_id)
                )
            """)
            result = _get_primary_keys(cast(Any, dj_cursor), "public", "test_composite_pk_table", logger)
            assert result is not None
            assert len(result) == 2
            assert "org_id" in result
            assert "user_id" in result

    @pytest.mark.django_db
    def test_returns_primary_keys_for_partitioned_parent_table(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_parent_pk (
                    id INTEGER,
                    created_at DATE,
                    name TEXT,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_parent_pk_2026
                PARTITION OF test_partitioned_parent_pk
                FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')
            """)

            result = _get_primary_keys(cast(Any, dj_cursor), "public", "test_partitioned_parent_pk", logger)
            assert result is not None
            assert result == ["id", "created_at"]

    @pytest.mark.django_db
    def test_returns_primary_keys_for_partitioned_parent_when_only_children_have_pk(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_parent_no_pk (
                    order_id INTEGER NOT NULL,
                    created_at DATE NOT NULL,
                    updated_at DATE NOT NULL
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_parent_no_pk_2026_q1
                PARTITION OF test_partitioned_parent_no_pk
                FOR VALUES FROM ('2026-01-01') TO ('2026-04-01')
            """)
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_parent_no_pk_2026_q2
                PARTITION OF test_partitioned_parent_no_pk
                FOR VALUES FROM ('2026-04-01') TO ('2026-07-01')
            """)

            dj_cursor.execute("""
                ALTER TABLE ONLY test_partitioned_parent_no_pk_2026_q1
                ADD CONSTRAINT test_partitioned_parent_no_pk_2026_q1_pkey PRIMARY KEY (order_id)
            """)
            dj_cursor.execute("""
                ALTER TABLE ONLY test_partitioned_parent_no_pk_2026_q2
                ADD CONSTRAINT test_partitioned_parent_no_pk_2026_q2_pkey PRIMARY KEY (order_id)
            """)

            result = _get_primary_keys(cast(Any, dj_cursor), "public", "test_partitioned_parent_no_pk", logger)
            assert result is not None
            assert result == ["order_id"]

    @pytest.mark.django_db
    def test_returns_none_for_partitioned_parent_with_inconsistent_child_pks(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_inconsistent_pk (
                    col_a INTEGER NOT NULL,
                    col_b INTEGER NOT NULL,
                    created_at DATE NOT NULL
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_inconsistent_pk_q1
                PARTITION OF test_partitioned_inconsistent_pk
                FOR VALUES FROM ('2026-01-01') TO ('2026-04-01')
            """)
            dj_cursor.execute("""
                CREATE TABLE test_partitioned_inconsistent_pk_q2
                PARTITION OF test_partitioned_inconsistent_pk
                FOR VALUES FROM ('2026-04-01') TO ('2026-07-01')
            """)
            dj_cursor.execute("""
                ALTER TABLE ONLY test_partitioned_inconsistent_pk_q1
                ADD CONSTRAINT test_partitioned_inconsistent_pk_q1_pkey PRIMARY KEY (col_a)
            """)
            dj_cursor.execute("""
                ALTER TABLE ONLY test_partitioned_inconsistent_pk_q2
                ADD CONSTRAINT test_partitioned_inconsistent_pk_q2_pkey PRIMARY KEY (col_b)
            """)

            result = _get_primary_keys(cast(Any, dj_cursor), "public", "test_partitioned_inconsistent_pk", logger)
            assert result is None

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "key_clause,ddl,expected",
        [
            ("PRIMARY KEY (id, created_at)", [], ["id", "created_at"]),
            ("PRIMARY KEY (id, created_at) INCLUDE (note)", [], ["id", "created_at"]),
            ("", ["ALTER TABLE ONLY {t} ADD PRIMARY KEY (created_at, id)"], None),
            (
                "",
                [
                    "ALTER TABLE ONLY {t} ADD PRIMARY KEY (created_at, id)",
                    "ALTER TABLE ONLY {t}_2026 ADD CONSTRAINT {t}_2026_pkey PRIMARY KEY (created_at, id)",
                    "ALTER INDEX {t}_pkey ATTACH PARTITION {t}_2026_pkey",
                ],
                ["created_at", "id"],
            ),
            ("", ["ALTER TABLE ONLY {t}_2026 ADD PRIMARY KEY (id)"], None),
            (
                "PRIMARY KEY (id, created_at)",
                [
                    "CREATE FUNCTION public.unnest(smallint[]) RETURNS SETOF smallint "
                    "LANGUAGE sql AS 'SELECT NULL::smallint WHERE false'"
                ],
                ["id", "created_at"],
            ),
        ],
        ids=[
            "declared",
            "include_column_left_out",
            "staged_parent_key_not_yet_valid",
            "staged_parent_key_once_attached",
            "children_only",
            "search_path_function_cannot_shadow_catalog_lookup",
        ],
    )
    def test_parent_primary_key_counts_only_a_valid_key_the_parent_declares(self, key_clause, ddl, expected):
        table = "test_parent_primary_key"
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute(f"""
                CREATE TABLE {table} (
                    id INTEGER NOT NULL,
                    created_at DATE NOT NULL,
                    note TEXT{"," if key_clause else ""}
                    {key_clause}
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute(f"""
                CREATE TABLE {table}_2026 PARTITION OF {table}
                FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')
            """)
            for statement in ddl:
                dj_cursor.execute(statement.format(t=table))

            assert _parent_primary_key(cast(Any, dj_cursor), "public", table) == expected

    @parameterized.expand(
        [
            (
                "connection_drop",
                psycopg.OperationalError("the connection is lost"),
                "the connection is lost",
            ),
            (
                "recovery_conflict",
                psycopg.errors.SerializationFailure("canceling statement due to conflict with recovery"),
                "conflict with recovery",
            ),
        ]
    )
    def test_reraises_transient_error_during_child_partition_fallback(self, _name, error, match):
        logger = structlog.get_logger()
        cursor = MagicMock()
        # Primary PK query returns no rows, so the child-partition fallback runs.
        cursor.fetchall.return_value = []
        # The fallback query then hits a transient error. It must propagate to the setup retry
        # loop (stays retryable), not be swallowed as "no primary key" + captured as noise.
        cursor.execute.side_effect = [None, error]
        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}._explain_query"),
            patch(f"{module}.capture_exception") as mock_capture,
        ):
            with pytest.raises(type(error), match=match):
                _get_primary_keys(cast(Any, cursor), "public", "events", logger)
        mock_capture.assert_not_called()

    def test_captures_and_degrades_on_non_connection_error_in_child_partition_fallback(self):
        logger = structlog.get_logger()
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        # A genuine query-incompatibility error in the best-effort fallback still degrades to
        # "no primary key" and is captured — only transient drops are re-raised.
        cursor.execute.side_effect = [None, psycopg.errors.UndefinedColumn("boom")]
        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}._explain_query"),
            patch(f"{module}.capture_exception") as mock_capture,
        ):
            result = _get_primary_keys(cast(Any, cursor), "public", "events", logger)
        assert result is None
        mock_capture.assert_called_once()


class TestGetLeadingIndexColumns:
    """Unit tests for the leading-index-column helper used to flag unindexed
    incremental fields in the source-setup wizard. The helper queries
    ``pg_index``/``pg_attribute``; we mock the cursor to verify that:
    - rows are bucketed by table
    - tables in the input list with no rows return empty sets (so the UI
      warning fires for tables without any indexes)
    - empty input is short-circuited
    """

    def _mock_connection(self, fetched_rows: list[tuple[str, str]]):
        cursor = mock.MagicMock()
        cursor.__iter__.return_value = iter(fetched_rows)

        cursor_context = mock.MagicMock()
        cursor_context.__enter__.return_value = cursor
        cursor_context.__exit__.return_value = None

        connection = mock.MagicMock()
        connection.cursor.return_value = cursor_context
        return connection, cursor

    def test_groups_columns_by_table(self):
        connection, _ = self._mock_connection(
            [
                ("orders", "created_at"),
                ("orders", "id"),
                ("users", "id"),
            ]
        )
        result = get_leading_index_columns(connection, "public", ["orders", "users", "logs"])
        assert result == {
            "orders": {"created_at", "id"},
            "users": {"id"},
        }
        assert "logs" not in result  # caller distinguishes "no index" via missing key

    def test_returns_empty_dict_for_empty_input(self):
        # No connection cursor should be opened when there are no tables.
        connection = mock.MagicMock()
        result = get_leading_index_columns(connection, "public", [])
        assert result == {}
        connection.cursor.assert_not_called()

    def test_returns_none_when_query_raises(self):
        # Permission errors on system catalogs (rare, but possible with
        # restricted roles) must not leak out — the caller defaults to
        # `is_indexed=True` and skips the warning when discovery fails.
        connection = mock.MagicMock()
        cursor = mock.MagicMock()
        cursor.execute.side_effect = Exception("permission denied for table pg_index")

        cursor_context = mock.MagicMock()
        cursor_context.__enter__.return_value = cursor
        cursor_context.__exit__.return_value = None
        connection.cursor.return_value = cursor_context

        result = get_leading_index_columns(connection, "public", ["orders"])
        assert result is None


class TestGetEnforcedUniqueKeys:
    @pytest.mark.django_db
    def test_returns_only_the_unique_indexes_postgres_checks_on_every_row(self) -> None:
        with django_connection.cursor() as cursor:
            for ddl in (
                "CREATE TABLE uk_plain_pk (id int PRIMARY KEY, v text)",
                "CREATE TABLE uk_deferrable_pk (id int PRIMARY KEY DEFERRABLE, v text)",
                "CREATE TABLE uk_pk_and_deferrable_unique (id int PRIMARY KEY, pos int UNIQUE DEFERRABLE)",
                "CREATE TABLE uk_no_key (id int, v text)",
                "CREATE TABLE uk_partial (id int, active bool)",
                "CREATE UNIQUE INDEX ON uk_partial (id) WHERE active",
                "CREATE TABLE uk_expression (email text)",
                "CREATE UNIQUE INDEX ON uk_expression (lower(email))",
                "CREATE TABLE uk_covering (a int NOT NULL, b int NOT NULL, c int)",
                "CREATE UNIQUE INDEX ON uk_covering (a, b) INCLUDE (c)",
                "CREATE TABLE uk_nullable (id int PRIMARY KEY, code text UNIQUE)",
            ):
                cursor.execute(ddl)
            django_connection.ensure_connection()
            result = get_enforced_unique_keys(
                cast(Any, django_connection.connection),
                "public",
                [
                    "uk_plain_pk",
                    "uk_deferrable_pk",
                    "uk_pk_and_deferrable_unique",
                    "uk_no_key",
                    "uk_partial",
                    "uk_expression",
                    "uk_covering",
                    "uk_nullable",
                ],
            )

        assert result == {
            "uk_plain_pk": [frozenset({"id"})],
            "uk_pk_and_deferrable_unique": [frozenset({"id"})],
            "uk_covering": [frozenset({"a", "b"})],
            "uk_nullable": [frozenset({"id"})],
        }


class TestHasDuplicatePrimaryKeys:
    @pytest.mark.django_db
    def test_returns_false_when_no_primary_keys(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            assert _has_duplicate_primary_keys(cast(Any, dj_cursor), "public", "any_table", None, logger) is False
            assert _has_duplicate_primary_keys(cast(Any, dj_cursor), "public", "any_table", [], logger) is False

    @pytest.mark.django_db
    def test_returns_false_when_no_duplicates(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_no_dup_table (
                    id INTEGER,
                    name TEXT
                )
            """)
            dj_cursor.execute("INSERT INTO test_no_dup_table VALUES (1, 'a'), (2, 'b'), (3, 'c')")
            result = _has_duplicate_primary_keys(cast(Any, dj_cursor), "public", "test_no_dup_table", ["id"], logger)
            assert result is False

    @pytest.mark.django_db
    def test_returns_true_when_duplicates_exist(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_dup_table (
                    id INTEGER,
                    name TEXT
                )
            """)
            dj_cursor.execute("INSERT INTO test_dup_table VALUES (1, 'a'), (1, 'b'), (2, 'c')")
            result = _has_duplicate_primary_keys(cast(Any, dj_cursor), "public", "test_dup_table", ["id"], logger)
            assert result is True

    @parameterized.expand(
        [
            # postgres_fdw surfaces a saturated foreign server while executing the probe query: the
            # remote connection couldn't be established, so the probe never ran. Transient, stays
            # retryable — re-raised as its OperationalError base.
            (
                "connection_error",
                psycopg.errors.SqlclientUnableToEstablishSqlconnection(
                    'could not connect to server "posthog_fdw_payment"\n'
                    'DETAIL:  connection to server at "10.0.0.1", port 5432 failed: '
                    'FATAL:  too many connections for role "posthog_fdw_reader"'
                ),
                psycopg.OperationalError,
            ),
            # The sync role lacks SELECT on the table (SQLSTATE 42501). Already non-retryable via
            # get_non_retryable_errors, so the probe must propagate it rather than capture it.
            (
                "permission_denied",
                psycopg.errors.InsufficientPrivilege("permission denied for table orders"),
                psycopg.errors.InsufficientPrivilege,
            ),
            # A row-level security policy (or other PL/pgSQL function) blocked the read with a
            # custom RAISE (SQLSTATE P0001). Already non-retryable via get_non_retryable_errors,
            # so the probe must propagate it rather than capture it.
            (
                "raise_exception",
                psycopg.errors.RaiseException("Access denied: No user ID provided"),
                psycopg.errors.RaiseException,
            ),
            # A postgres_fdw foreign table whose remote table was dropped (SQLSTATE 42P01), or whose
            # remote view lost the `id` column the foreign table still lists (SQLSTATE 42703). The
            # read that follows fails on the same error, which is non-retryable.
            (
                "undefined_table",
                psycopg.errors.UndefinedTable('relation "public.orders" does not exist'),
                psycopg.errors.UndefinedTable,
            ),
            (
                "undefined_column",
                psycopg.errors.UndefinedColumn('column "id" does not exist'),
                psycopg.errors.UndefinedColumn,
            ),
        ]
    )
    def test_reraises_without_capturing(self, _name, side_effect, expected_exception):
        # A probe failure that means the query never ran, or that is already non-retryable, must
        # propagate — not be swallowed as "no duplicate keys" and captured as error-tracking noise.
        logger = structlog.get_logger()
        cursor = MagicMock()
        cursor.execute.side_effect = side_effect
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as mock_capture:
            with pytest.raises(expected_exception):
                _has_duplicate_primary_keys(cast(Any, cursor), "public", "orders", ["id"], logger)
        mock_capture.assert_not_called()

    def test_captures_and_returns_false_on_non_connection_error(self):
        logger = structlog.get_logger()
        cursor = MagicMock()
        cursor.execute.side_effect = psycopg.errors.InvalidTextRepresentation("invalid input syntax for type uuid")
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as mock_capture:
            result = _has_duplicate_primary_keys(cast(Any, cursor), "public", "orders", ["id"], logger)
        assert result is False
        mock_capture.assert_called_once()


class TestIsReadReplica:
    @pytest.mark.django_db
    def test_primary_is_not_read_replica(self):
        with django_connection.cursor() as dj_cursor:
            result = _is_read_replica(cast(Any, dj_cursor))
            assert result is False

    def test_unsupported_function_error_returns_false(self):
        # A DuckDB/Flight-SQL-backed Postgres-wire engine accepts the connection but doesn't
        # implement `pg_is_in_recovery` (a Postgres-only replication concept), surfacing a generic
        # InternalError instead of UndefinedFunction. Such an engine is never a physical hot-standby,
        # so this must degrade to False rather than crashing table setup.
        cursor = MagicMock()
        cursor.execute.side_effect = psycopg.errors.InternalError(
            "Catalog Error: Scalar Function with name pg_is_in_recovery does not exist!"
        )
        assert _is_read_replica(cast(Any, cursor)) is False

    def test_reraises_other_errors(self):
        # A failure unrelated to the missing-function shape (e.g. a connection drop) must propagate
        # so the caller's retry/reconnect handling still runs, instead of being swallowed here.
        cursor = MagicMock()
        cursor.execute.side_effect = psycopg.errors.InternalError_(
            "(EDBHANDLEREXITED) DbHandler exited. Check logs for more information"
        )
        with pytest.raises(psycopg.errors.InternalError_):
            _is_read_replica(cast(Any, cursor))


class _RecordingCursor:
    """Wraps a real cursor, recording executed SQL as text while delegating everything else."""

    def __init__(self, inner: Any, sink: list[str] | None = None):
        self._inner = inner
        self.executed: list[str] = sink if sink is not None else []

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            self.executed.append(query.as_string())
        except Exception:
            self.executed.append(str(query))
        return self._inner.execute(query, *args, **kwargs)

    def __enter__(self) -> "_RecordingCursor":
        self._inner.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._inner.__exit__(*args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _RecordingConnection:
    """Wraps a real connection so `_schemas_from_conn` runs against a recording cursor."""

    def __init__(self, inner: Any):
        self._inner = inner
        self.executed: list[str] = []

    def cursor(self, *args: Any, **kwargs: Any) -> _RecordingCursor:
        return _RecordingCursor(self._inner.cursor(*args, **kwargs), self.executed)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class TestGetTable:
    def teardown_method(self):
        # `_get_table` and `_schemas_from_conn` raise a session-level `statement_timeout` on the
        # connection (production opens and closes its own, so the GUC is discarded with it). Here
        # they run against the shared `django_connection`, which Postgres does not reset on
        # transaction rollback — reset it after every test so a raised timeout can't leak onto
        # later tests reusing the connection.
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("RESET statement_timeout")

    @pytest.mark.django_db
    def test_schema_discovery_raises_statement_timeout_before_any_probe(self):
        """`_get_table` raises a generous session-level `statement_timeout` before issuing any
        discovery query, so a short role/server default can't cancel discovery with QueryCanceled.
        The protection must precede every probe — the `pg_matviews`/`pg_views` lookups and the
        transaction `BEGIN` that scopes the metadata query both ran under the inherited short
        default before, which canceled the statement against pooled Postgres. Pin that the timeout
        is the first statement issued, ahead of the metadata SELECT it ultimately protects."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute(
                "CREATE TABLE test_get_table_timeout_scope (id INTEGER PRIMARY KEY, amount NUMERIC(10, 2))"
            )
            spy = _RecordingCursor(dj_cursor)
            table = _get_table(cast(Any, spy), "public", "test_get_table_timeout_scope", logger)

            # Real execution still succeeds and returns the expected columns.
            assert {c.name for c in table.columns} >= {"id", "amount"}

            set_timeout_idx = next(
                i
                for i, q in enumerate(spy.executed)
                if "statement_timeout" in q and str(METADATA_STATEMENT_TIMEOUT_MS) in q
            )
            # The protective timeout must come before the first discovery probe (the
            # `pg_matviews` lookup) and the metadata SELECT — not midway through, where a
            # short default would already have canceled an earlier statement.
            first_probe_idx = next(i for i, q in enumerate(spy.executed) if "pg_matviews" in q)
            info_schema_idx = next(
                i for i, q in enumerate(spy.executed) if "information_schema.columns" in q and "EXPLAIN" not in q
            )
            assert set_timeout_idx < first_probe_idx < info_schema_idx

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "drop_error",
        [
            psycopg.OperationalError("server closed the connection unexpectedly"),
            psycopg.OperationalError("connection socket closed"),
            psycopg.OperationalError(
                "odyssey: c0a1b2c3d4e5f: too many active clients for user (pool_size for user "
                "reader.analytics reached 15)"
            ),
        ],
    )
    def test_dropped_connection_on_statement_timeout_reraises_without_rollback(self, drop_error):
        # Before the fix, any `psycopg.Error` on the protective `SET statement_timeout` triggered a
        # blind `cursor.connection.rollback()`. When the error meant the connection itself was
        # dropped, rolling back a dead socket raised a fresh, misleading "the connection is lost"
        # that buried the real cause instead of letting the caller retry on a fresh connection
        # (mirrors the same fix already applied to `_schemas_from_conn`).
        logger = structlog.get_logger()
        cursor = mock.MagicMock()
        cursor.execute.side_effect = drop_error

        with pytest.raises(psycopg.OperationalError) as exc_info:
            _get_table(cast(Any, cursor), "public", "test_get_table_dropped_conn", logger)

        assert exc_info.value is drop_error
        cursor.connection.rollback.assert_not_called()

    @pytest.mark.django_db
    def test_failed_numeric_probe_clears_aborted_transaction(self):
        # `with cursor.connection.transaction():` rolls back the BEGIN it opened when the probe
        # query raises, but psycopg only logs and swallows a rollback that itself fails (e.g. the
        # probe's client-side deadline canceled it mid-flight) instead of raising — silently
        # leaving the session `InFailedSqlTransaction`. Without a defensive rollback here, every
        # later statement on this connection (the read-replica check, primary key lookup, the
        # actual read) fails as a downstream symptom of this best-effort probe.
        logger = structlog.get_logger()
        cursor = MagicMock()
        probe_error = psycopg.errors.InFailedSqlTransaction(
            "current transaction is aborted, commands ignored until end of transaction block"
        )

        def execute_side_effect(query: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                text = query.as_string(None)
            except Exception:
                text = str(query)
            if "MAX(scale(" in text:
                raise probe_error
            return cursor

        def fetchone_side_effect() -> Any:
            return (False,)  # is_mat_view / is_view checks: neither

        cursor.execute.side_effect = execute_side_effect
        cursor.fetchone.side_effect = fetchone_side_effect
        cursor.fetchall.return_value = [("val", "numeric", True, None, None)]

        table = _get_table(
            cast(Any, cursor),
            "public",
            "test_get_table_probe_rollback",
            logger,
            probe_unconstrained_numeric_scale=True,
        )

        # The probe's failure is tolerated (falls back to the default scale)...
        val_col = next(c for c in table.columns if c.name == "val")
        assert val_col.numeric_scale == DEFAULT_NUMERIC_SCALE
        # ...and the connection is defensively cleared so later statements aren't left poisoned.
        cursor.connection.rollback.assert_called_once()

    @pytest.mark.django_db
    def test_schemas_from_conn_runs_under_scoped_statement_timeout(self):
        """`_schemas_from_conn` (the discovery path `sync_new_schemas_activity` and credential
        validation use) raises statement_timeout before scanning the catalog, so a short
        role/server default can't cancel the `information_schema.columns` query with QueryCanceled
        on large schemas. Pin that the timeout is bumped before the column query runs."""
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_schemas_from_conn_timeout (id INTEGER PRIMARY KEY, name TEXT)")

        conn = _RecordingConnection(django_connection)
        discovered = _schemas_from_conn(cast(Any, conn), "public", ["test_schemas_from_conn_timeout"])

        assert "test_schemas_from_conn_timeout" in discovered
        assert {col[0] for col in discovered["test_schemas_from_conn_timeout"].columns} >= {"id", "name"}

        set_timeout_idx = next(
            i
            for i, q in enumerate(conn.executed)
            if "statement_timeout" in q and str(METADATA_STATEMENT_TIMEOUT_MS) in q
        )
        column_query_idx = next(i for i, q in enumerate(conn.executed) if "information_schema.columns" in q)
        assert set_timeout_idx < column_query_idx

    @pytest.mark.django_db
    def test_schemas_from_conn_catalog_scan_timeout_is_non_retryable(self):
        # A catalog wide enough that the column-listing query itself exhausts the raised
        # METADATA_STATEMENT_TIMEOUT_MS: retrying re-runs the same futile scan, so it must be
        # converted to the non-retryable QueryTimeoutException instead of the raw, retried QueryCanceled.
        cursor = MagicMock()
        cursor.execute.side_effect = [
            None,  # SET statement_timeout
            psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),  # catalog scan
        ]
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._get_discovered_tables",
            return_value=({"big_table": (None, "public", "big_table")}, False),
        ):
            with pytest.raises(QueryTimeoutException) as exc_info:
                _schemas_from_conn(cast(Any, connection), "public", None)

        assert str(exc_info.value) == str(_schema_discovery_timeout_error())

    @pytest.mark.django_db
    def test_schemas_from_conn_recovery_conflict_stays_retryable(self):
        # A hot-standby recovery conflict during the catalog scan is also a QueryCanceled, but it's
        # transient and already retried by `get_schemas`'s outer `_retry_on_connection_dropped` (via
        # `_is_recovery_conflict_error`). It must propagate unconverted, not get mapped to the
        # non-retryable timeout error meant for a genuinely oversized catalog.
        cursor = MagicMock()
        cursor.execute.side_effect = [
            None,  # SET statement_timeout
            psycopg.errors.QueryCanceled("canceling statement due to conflict with recovery"),
        ]
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres._get_discovered_tables",
            return_value=({"big_table": (None, "public", "big_table")}, False),
        ):
            with pytest.raises(psycopg.errors.QueryCanceled, match="conflict with recovery"):
                _schemas_from_conn(cast(Any, connection), "public", None)

    @pytest.mark.django_db
    def test_regular_table(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_get_table_regular (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    score DOUBLE PRECISION
                )
            """)
            table = _get_table(cast(Any, dj_cursor), "public", "test_get_table_regular", logger)
            assert table.type == "table"
            col_names = [c.name for c in table.columns]
            assert "id" in col_names
            assert "name" in col_names
            assert "score" in col_names

    @pytest.mark.django_db
    def test_view(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_get_table_view_base (id INTEGER, name TEXT)")
            dj_cursor.execute("CREATE VIEW test_get_table_view AS SELECT * FROM test_get_table_view_base")
            table = _get_table(cast(Any, dj_cursor), "public", "test_get_table_view", logger)
            assert table.type == "view"

    @pytest.mark.django_db
    def test_materialized_view(self):
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_get_table_matview_base (id INTEGER, val NUMERIC(10,2))")
            dj_cursor.execute(
                "CREATE MATERIALIZED VIEW test_get_table_matview AS SELECT * FROM test_get_table_matview_base"
            )
            table = _get_table(cast(Any, dj_cursor), "public", "test_get_table_matview", logger)
            assert table.type == "materialized_view"

    @pytest.mark.django_db
    def test_unconstrained_numeric_probe_gated_off_uses_default_scale(self):
        """When the caller doesn't request probing (the default), an unconstrained `numeric`
        column falls back to `DEFAULT_NUMERIC_SCALE` regardless of the actual data. This is the
        path used by incremental syncs where the delta column type is already set and probing
        would be a wasted full-table aggregation."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_get_table_probe_gated_off (id INTEGER PRIMARY KEY, val NUMERIC)")
            dj_cursor.execute("INSERT INTO test_get_table_probe_gated_off VALUES (1, 0.84497449830783164117::numeric)")
            # Explicitly omit `probe_unconstrained_numeric_scale` to exercise the default.
            table = _get_table(dj_cursor, "public", "test_get_table_probe_gated_off", logger)  # type: ignore[arg-type]
            val_col = next(c for c in table.columns if c.name == "val")
            assert val_col.numeric_scale == DEFAULT_NUMERIC_SCALE

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "inserts,expected_precision,expected_scale,expected_arrow_type",
        [
            pytest.param(
                [
                    "INSERT INTO test_probe_scale VALUES (1, 0.84497449830783164117::numeric)",
                    "INSERT INTO test_probe_scale VALUES (2, 0::numeric)",
                ],
                38,
                20,
                pa.decimal128(38, 20),
                id="fractional_fits_in_decimal128",
            ),
            pytest.param(
                [],
                38,
                DEFAULT_NUMERIC_SCALE,
                pa.decimal128(38, DEFAULT_NUMERIC_SCALE),
                id="empty_table_falls_back_to_default",
            ),
            pytest.param(
                [
                    "INSERT INTO test_probe_scale VALUES (1, 0.1234567890123456789012345678901234567890::numeric)",
                ],
                38,
                MAX_NUMERIC_SCALE,
                pa.decimal128(38, MAX_NUMERIC_SCALE),
                id="scale_past_max_clamped_with_small_int_still_fits",
            ),
            # Pins the intentional conservative behavior: all-integer data means MAX(scale(val))
            # returns 0, but we fall back to DEFAULT_NUMERIC_SCALE rather than freezing the delta
            # column at scale=0 — because the source column is unconstrained and a future sync
            # could legitimately carry fractional digits the delta column wouldn't be able to
            # hold. See the matching comment in postgres.py:_get_table.
            pytest.param(
                [
                    "INSERT INTO test_probe_scale VALUES (1, 42::numeric)",
                    "INSERT INTO test_probe_scale VALUES (2, 1000::numeric)",
                ],
                38,
                DEFAULT_NUMERIC_SCALE,
                pa.decimal128(38, DEFAULT_NUMERIC_SCALE),
                id="integer_only_data_falls_back_to_default",
            ),
            # 8 integer digits + 30 fractional digits = 38 total, which is the `decimal128`
            # precision budget. Must fit without escalating.
            pytest.param(
                [
                    "INSERT INTO test_probe_scale VALUES (1, 12345678.012345678901234567890123456789::numeric)",
                ],
                38,
                30,
                pa.decimal128(38, 30),
                id="total_exactly_at_decimal128_budget_fits",
            ),
            # 9 integer digits + 30 fractional digits = 39 total, one digit past the `decimal128`
            # budget. The column must escalate precision past 38 so `build_pyarrow_decimal_type`
            # promotes to `decimal256`; staying at (38, 30) would silently lose the leading integer
            # digit when the data is later cast to arrow.
            pytest.param(
                [
                    "INSERT INTO test_probe_scale VALUES (1, 123456789.012345678901234567890123456789::numeric)",
                ],
                39,
                30,
                pa.decimal256(39, 30),
                id="integer_overflow_escalates_precision_past_38",
            ),
            # 10 integer digits + 32 fractional digits = 42 total. Scale is at MAX_NUMERIC_SCALE,
            # integer side is over budget. Must escalate precision to cover both dimensions.
            pytest.param(
                [
                    "INSERT INTO test_probe_scale VALUES (1, 1234567890.12345678901234567890123456789012::numeric)",
                ],
                42,
                MAX_NUMERIC_SCALE,
                pa.decimal256(42, MAX_NUMERIC_SCALE),
                id="both_dimensions_exceed_budget_escalates_precision",
            ),
        ],
    )
    def test_unconstrained_numeric_probe_dimensions(
        self,
        inserts: list[str],
        expected_precision: int,
        expected_scale: int,
        expected_arrow_type: pa.DataType,
    ):
        """Unconstrained `numeric` columns probe both fractional scale and integer digits so the
        resulting decimal type has enough precision to hold the observed data. When total digits
        exceed `decimal128`'s 38-digit budget, precision must escalate past 38 so
        `build_pyarrow_decimal_type` promotes the column to `decimal256` (which delta-rs will then
        collapse to `string` at write). Freezing at `decimal128(38, scale)` silently truncates
        either fractional digits (original bug pre-PR) or integer digits (regression introduced by
        the single-dimension probe)."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_probe_scale (id INTEGER PRIMARY KEY, val NUMERIC)")
            for insert_sql in inserts:
                dj_cursor.execute(insert_sql)

            table = _get_table(
                dj_cursor,  # type: ignore[arg-type]
                "public",
                "test_probe_scale",
                logger,
                probe_unconstrained_numeric_scale=True,
            )
            val_col = next(c for c in table.columns if c.name == "val")
            assert val_col.numeric_precision == expected_precision
            assert val_col.numeric_scale == expected_scale
            # Guard the full schema conversion too — catches regressions where precision/scale
            # look right on the PostgreSQLColumn but the arrow type flips (e.g. decimal128 vs
            # decimal256). The expected type is explicit per case rather than derived from
            # `build_pyarrow_decimal_type(precision, scale)` so each case locks in its intended
            # arrow width at the parameter level.
            assert val_col.to_arrow_field().type == expected_arrow_type

    @pytest.mark.django_db
    def test_constrained_numeric_skips_probe(self):
        """Columns declared with explicit precision/scale use those values directly, no data probe."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute(
                "CREATE TABLE test_get_table_constrained_numeric (id INTEGER PRIMARY KEY, val NUMERIC(10, 2))"
            )
            # Even though there's no data, the declared scale is used — no probe attempted.
            table = _get_table(dj_cursor, "public", "test_get_table_constrained_numeric", logger)  # type: ignore[arg-type]
            val_col = next(c for c in table.columns if c.name == "val")
            assert val_col.numeric_precision == 10
            assert val_col.numeric_scale == 2

    @pytest.mark.django_db
    def test_constrained_numeric_zero_scale_survives_schema_conversion(self):
        """Declared `NUMERIC(X, 0)` columns must be convertible to an arrow schema without tripping
        the legacy truthy-check guard in `PostgreSQLColumn.to_arrow_field`."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_get_table_zero_scale (id INTEGER PRIMARY KEY, val NUMERIC(10, 0))")
            table = _get_table(dj_cursor, "public", "test_get_table_zero_scale", logger)  # type: ignore[arg-type]
            val_col = next(c for c in table.columns if c.name == "val")
            assert val_col.numeric_precision == 10
            assert val_col.numeric_scale == 0
            # Must not raise — the full schema conversion is the actual regression surface.
            arrow_schema = table.to_arrow_schema()
            assert pa.types.is_decimal(arrow_schema.field("val").type)

    @pytest.mark.django_db
    def test_unconstrained_numeric_on_view_skips_probe(self):
        """`MAX(scale(col))` on a regular view forces the view definition to execute, which
        can be arbitrarily expensive for join/aggregate views. The probe is skipped for views
        regardless of the caller's probe flag, and falls back to DEFAULT_NUMERIC_SCALE.
        The downstream `_process_batch` fallback chain handles scale inference at row time."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute(
                "CREATE TABLE test_get_table_view_unconstrained_base (id INTEGER PRIMARY KEY, val NUMERIC)"
            )
            dj_cursor.execute(
                "INSERT INTO test_get_table_view_unconstrained_base VALUES (1, 0.84497449830783164117::numeric)"
            )
            dj_cursor.execute(
                "CREATE VIEW test_get_table_view_unconstrained AS SELECT * FROM test_get_table_view_unconstrained_base"
            )
            table = _get_table(
                dj_cursor,  # type: ignore[arg-type]
                "public",
                "test_get_table_view_unconstrained",
                logger,
                probe_unconstrained_numeric_scale=True,
            )
            assert table.type == "view"
            val_col = next(c for c in table.columns if c.name == "val")
            # Probe was skipped for the view → default scale, even though the base table has
            # scale-20 data that a probe would have found.
            assert val_col.numeric_scale == DEFAULT_NUMERIC_SCALE

    @pytest.mark.django_db
    def test_unconstrained_numeric_multiple_columns_probed_together(self):
        """Multiple unconstrained numeric columns are probed in a single aggregation query."""
        logger = structlog.get_logger()

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute(
                "CREATE TABLE test_get_table_multi_numeric "
                "(id INTEGER PRIMARY KEY, a NUMERIC, b NUMERIC, c NUMERIC(5, 2))"
            )
            dj_cursor.execute(
                "INSERT INTO test_get_table_multi_numeric VALUES "
                "(1, 0.12345::numeric, 0.1234567890::numeric, 1.23::numeric(5,2))"
            )
            table = _get_table(
                dj_cursor,  # type: ignore[arg-type]
                "public",
                "test_get_table_multi_numeric",
                logger,
                probe_unconstrained_numeric_scale=True,
            )
            cols_by_name = {c.name: c for c in table.columns}
            assert cols_by_name["a"].numeric_scale == 5
            assert cols_by_name["b"].numeric_scale == 10
            # Constrained column is untouched.
            assert cols_by_name["c"].numeric_precision == 5
            assert cols_by_name["c"].numeric_scale == 2


class TestBuildQueryUpperBound:
    def test_includes_inclusive_upper_bound(self):
        q = _build_query(
            "public",
            "t",
            should_use_incremental_field=True,
            table_type="table",
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value=datetime(2026, 1, 1),
            upper_bound_inclusive=datetime(2026, 1, 2),
        )
        rendered = q.as_string()
        assert '"created_at" > ' in rendered
        assert '"created_at" <= ' in rendered
        assert 'ORDER BY "created_at" ASC' in rendered

    def test_skips_upper_bound_when_not_provided(self):
        q = _build_query(
            "public",
            "t",
            should_use_incremental_field=True,
            table_type="table",
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value=datetime(2026, 1, 1),
        )
        rendered = q.as_string()
        assert '"created_at" <= ' not in rendered
        assert 'ORDER BY "created_at" ASC' in rendered


class TestPartitionBoundsForRange:
    @pytest.mark.parametrize(
        "partbound,field_type,expected",
        [
            (
                "FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')",
                IncrementalFieldType.Date,
                (date(2026, 1, 1), date(2026, 2, 1)),
            ),
            (
                "FOR VALUES FROM ('2026-01-01 00:00:00') TO ('2026-02-01 00:00:00')",
                IncrementalFieldType.DateTime,
                (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)),
            ),
            ("FOR VALUES FROM (100) TO (200)", IncrementalFieldType.Integer, (100, 200)),
            ("FOR VALUES FROM (MINVALUE) TO ('2026-01-01')", IncrementalFieldType.Date, None),
            ("FOR VALUES FROM ('2026-01-01') TO (MAXVALUE)", IncrementalFieldType.Date, None),
            ("DEFAULT", IncrementalFieldType.Date, None),
            ("FOR VALUES IN ('a', 'b')", IncrementalFieldType.Date, None),
            ("FOR VALUES WITH (modulus 4, remainder 0)", IncrementalFieldType.Integer, None),
        ],
    )
    def test_parses(self, partbound, field_type, expected):
        child = ChildPartition(oid=1, schema="public", name="p", partbound=partbound)
        assert partition_bounds_for_range(child, field_type) == expected


class TestDeriveUpperBound:
    def test_prefers_range_hi_when_available(self):
        bounds = [(date(2026, 1, 1), date(2026, 2, 1)), (date(2026, 2, 1), date(2026, 3, 1))]
        assert derive_upper_bound(IncrementalFieldType.Date, bounds) == date(2026, 3, 1)

    @time_machine.travel("2026-04-20T12:00:00Z", tick=False)
    def test_uses_now_for_datetime_without_bounds(self):
        out = derive_upper_bound(IncrementalFieldType.DateTime, [])
        assert out == datetime(2026, 4, 20, 12, 0, 0, tzinfo=UTC)

    def test_returns_none_for_numeric_without_bounds(self):
        assert derive_upper_bound(IncrementalFieldType.Integer, []) is None
        assert derive_upper_bound(IncrementalFieldType.Numeric, []) is None


class TestShouldPreserveAscSort:
    def test_true_for_range_on_incremental_field(self):
        strat = PartitionStrategy(strategy="r", key_columns=("created_at",))
        assert should_preserve_asc_sort(strat, "created_at") is True

    def test_false_for_range_on_different_field(self):
        strat = PartitionStrategy(strategy="r", key_columns=("region",))
        assert should_preserve_asc_sort(strat, "created_at") is False

    def test_false_for_hash_partitioning(self):
        strat = PartitionStrategy(strategy="h", key_columns=("id",))
        assert should_preserve_asc_sort(strat, "id") is False

    def test_true_without_strategy_info(self):
        assert should_preserve_asc_sort(None, "created_at") is True


class TestIsSupportedIncrementalTypeForWindow:
    @pytest.mark.parametrize(
        "field_type,expected",
        [
            (IncrementalFieldType.Date, True),
            (IncrementalFieldType.DateTime, True),
            (IncrementalFieldType.Timestamp, True),
            (IncrementalFieldType.Integer, True),
            (IncrementalFieldType.Numeric, True),
            (IncrementalFieldType.ObjectID, False),
            (None, False),
        ],
    )
    def test_matrix(self, field_type, expected):
        assert is_supported_incremental_type_for_window(field_type) is expected


class TestListChildPartitionsAndStrategy:
    @pytest.mark.django_db
    def test_lists_children_and_strategy(self):
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_lcp_parent (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute(
                "CREATE TABLE test_lcp_2026_01 PARTITION OF test_lcp_parent "
                "FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')"
            )
            dj_cursor.execute(
                "CREATE TABLE test_lcp_2026_02 PARTITION OF test_lcp_parent "
                "FOR VALUES FROM ('2026-02-01') TO ('2026-03-01')"
            )

            children = list_child_partitions(cast(Any, dj_cursor), "public", "test_lcp_parent")
            names = {c.name for c in children}
            assert names == {"test_lcp_2026_01", "test_lcp_2026_02"}
            # All children have parseable range bounds
            for c in children:
                assert partition_bounds_for_range(c, IncrementalFieldType.Date) is not None

            strat = get_partition_strategy(cast(Any, dj_cursor), "public", "test_lcp_parent")
            assert strat is not None
            assert strat.strategy == "r"
            assert strat.key_columns == ("created_at",)

    @pytest.mark.django_db
    def test_returns_none_for_non_partitioned(self):
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_lcp_regular (id SERIAL PRIMARY KEY, data TEXT)")
            assert get_partition_strategy(cast(Any, dj_cursor), "public", "test_lcp_regular") is None
            assert list_child_partitions(cast(Any, dj_cursor), "public", "test_lcp_regular") == []


# ---- Fake connection infrastructure for deterministic iterate_date_windows tests ----


class _FakeClock:
    def __init__(self, start: float = 0.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _FakeCursor:
    """Minimal psycopg cursor stand-in.

    Each invocation of iterate_date_windows opens a fresh cursor; `script` is a
    list of per-cursor behaviors. A behavior is one of:
      - list[tuple]  → rows returned from fetchmany, then []
      - list whose last element is an Exception → those rows are returned from
        fetchmany, then the exception is raised on the next fetch (models a drop
        mid-stream, after some chunks have already been yielded)
      - Exception instance → raised from execute()
    """

    def __init__(self, owner: "_FakeConnection", behaviour):
        self.owner = owner
        self.behaviour = behaviour
        self.description = [mock.Mock(name="col1"), mock.Mock(name="col2")]
        self.description[0].name = "id"
        self.description[1].name = "val"
        self._rows_remaining: list = []
        self._fetch_error: Exception | None = None
        self._executed = False

    def execute(self, query):
        self.owner.executed_queries.append(query)
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        rows = list(self.behaviour)
        if rows and isinstance(rows[-1], Exception):
            self._fetch_error = rows.pop()
        self._rows_remaining = rows
        self._executed = True

    def fetchmany(self, n: int):
        self.owner.owner.fetch_sizes.append(n)
        if not self._executed:
            return []
        batch, self._rows_remaining = self._rows_remaining[:n], self._rows_remaining[n:]
        if not batch and self._fetch_error is not None:
            raise self._fetch_error
        return batch

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeConnection:
    def __init__(self, owner: "_FakeConnectionFactory"):
        self.owner = owner
        self.executed_queries: list = []

    def cursor(self, *args, **kwargs):
        # Pop the next behaviour off the factory's script
        behaviour = self.owner.script.pop(0) if self.owner.script else []
        cur = _FakeCursor(self, behaviour)
        return cur

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @property
    def closed(self):
        return False


class _FakeConnectionFactory:
    def __init__(self, script: list):
        self.script = script
        self.connections_opened = 0
        self.connections: list[_FakeConnection] = []
        self.fetch_sizes: list[int] = []

    def __call__(self) -> _FakeConnection:
        self.connections_opened += 1
        conn = _FakeConnection(self)
        self.connections.append(conn)
        return conn

    def all_executed_queries(self) -> list[str]:
        return [
            q.as_string() if hasattr(q, "as_string") else str(q) for c in self.connections for q in c.executed_queries
        ]


def _arrow_schema() -> pa.Schema:
    fields: list[pa.Field] = [pa.field("id", pa.int64()), pa.field("val", pa.int64())]
    return pa.schema(fields)


def _build_fake_query(lo, hi):
    return sql.SQL("SELECT * FROM t WHERE x > {lo} AND x <= {hi}").format(lo=sql.Literal(lo), hi=sql.Literal(hi))


def _run_windows(script, **overrides):
    factory = _FakeConnectionFactory(script)
    kwargs: dict[str, Any] = {
        "get_connection": cast(Any, factory),
        "build_windowed_query": _build_fake_query,
        "schema": "public",
        "table_name": "t",
        "incremental_field": "x",
        "incremental_field_type": IncrementalFieldType.Date,
        "db_incremental_field_last_value": date(2026, 1, 1),
        "child_partitions": [],
        "chunk_size": 1000,
        "arrow_schema": _arrow_schema(),
        "logger": structlog.get_logger(),
        "initial_window": timedelta(days=1),
        "clock": _FakeClock(),
        "sleeper": lambda _s: None,
    }
    kwargs.update(overrides)
    # Give the test a deterministic finite range by forcing upper via a time-based field
    # + partition bounds argument. Tests that need an explicit upper pass child_partitions.
    return list(iterate_date_windows(**kwargs)), factory


class TestIterateDateWindowsFake:
    def test_single_window_yields_rows(self):
        # One partition covering one day → one window, 3 rows
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        tables, factory = _run_windows(
            script=[[(1, 10), (2, 20), (3, 30)]],
            child_partitions=[child],
        )
        assert factory.connections_opened == 1
        total = sum(t.num_rows for t in tables)
        assert total == 3

    def test_handles_naive_cursor_against_aware_partition_bounds(self):
        # Pipeline can persist the incremental cursor as a naive datetime, but
        # partition bounds parsed from the catalog are always UTC-aware. The
        # walker must coerce naive->aware before comparing or Python raises
        # `can't compare offset-naive and offset-aware datetimes`.
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01 00:00:00') TO ('2026-01-02 00:00:00')",
        )
        factory = _FakeConnectionFactory([[(1, 10)]])
        tables = list(
            iterate_date_windows(
                get_connection=cast(Any, factory),
                build_windowed_query=_build_fake_query,
                schema="public",
                table_name="t",
                incremental_field="x",
                incremental_field_type=IncrementalFieldType.DateTime,
                db_incremental_field_last_value=datetime(2025, 12, 31, 23, 59, 59),  # naive!
                child_partitions=[child],
                chunk_size=1000,
                arrow_schema=_arrow_schema(),
                logger=structlog.get_logger(),
                initial_window=timedelta(days=1),
                clock=_FakeClock(),
                sleeper=lambda _s: None,
            )
        )
        assert sum(t.num_rows for t in tables) == 1

    def test_walks_multiple_windows(self):
        # Two partitions, each 1 day; with initial_window=1 day, expect two windows.
        children = [
            ChildPartition(
                oid=1,
                schema="public",
                name="p1",
                partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
            ),
            ChildPartition(
                oid=2,
                schema="public",
                name="p2",
                partbound="FOR VALUES FROM ('2026-01-02') TO ('2026-01-03')",
            ),
        ]
        tables, factory = _run_windows(
            script=[[(1, 10)], [(2, 20)]],
            child_partitions=children,
            db_incremental_field_last_value=date(2026, 1, 1),
        )
        assert factory.connections_opened == 2
        assert sum(t.num_rows for t in tables) == 2

    def test_shrinks_and_retries_on_query_canceled(self):
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        # QueryCanceled once -> shrink + retry -> succeeds -> walker may continue
        # through the remaining range. We only care that retries happened and rows came back.
        script = [psycopg.errors.QueryCanceled("timeout"), [(1, 10)], [], []]
        tables, factory = _run_windows(script=script, child_partitions=[child])
        assert factory.connections_opened >= 2
        assert sum(t.num_rows for t in tables) == 1

    def test_raises_query_timeout_after_budget_exhausted(self):
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        # Fail every attempt; iterator must raise QueryTimeoutException.
        script = [psycopg.errors.QueryCanceled("timeout")] * (WINDOW_MAX_QUERY_CANCELED_RETRIES + 2)
        with pytest.raises(QueryTimeoutException):
            list(
                iterate_date_windows(
                    get_connection=cast(Any, _FakeConnectionFactory(script)),
                    build_windowed_query=_build_fake_query,
                    schema="public",
                    table_name="t",
                    incremental_field="x",
                    incremental_field_type=IncrementalFieldType.Date,
                    db_incremental_field_last_value=date(2026, 1, 1),
                    child_partitions=[child],
                    chunk_size=1000,
                    arrow_schema=_arrow_schema(),
                    logger=structlog.get_logger(),
                    initial_window=timedelta(days=1),
                    clock=_FakeClock(),
                    sleeper=lambda _s: None,
                )
            )

    def test_raises_after_max_serialization_retries_on_replica(self):
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        conflict_err = psycopg.errors.SerializationFailure("due to conflict with recovery")
        script = [conflict_err] * (WINDOW_MAX_SERIALIZATION_RETRIES + 2)

        with pytest.raises(psycopg.errors.SerializationFailure):
            list(
                iterate_date_windows(
                    get_connection=cast(Any, _FakeConnectionFactory(script)),
                    build_windowed_query=_build_fake_query,
                    schema="public",
                    table_name="t",
                    incremental_field="x",
                    incremental_field_type=IncrementalFieldType.Date,
                    db_incremental_field_last_value=date(2026, 1, 1),
                    child_partitions=[child],
                    chunk_size=1000,
                    arrow_schema=_arrow_schema(),
                    logger=structlog.get_logger(),
                    initial_window=timedelta(days=1),
                    clock=_FakeClock(),
                    sleeper=lambda _s: None,
                    using_read_replica=True,
                )
            )

    def test_reconnects_and_retries_window_on_connection_drop_before_rows(self):
        # A mid-stream drop on the windowed read path used to escape uncaught and fail the whole
        # activity (ProtocolViolation "server conn crashed?"). When it fires before any chunk of the
        # window is yielded, replaying the window is safe, so the walker reconnects and resumes.
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        script = [psycopg.errors.ProtocolViolation("server conn crashed?"), [(1, 10)], [], []]
        tables, factory = _run_windows(
            script=script,
            child_partitions=[child],
            is_connection_dropped=_is_connection_dropped_error,
        )
        assert factory.connections_opened >= 2
        assert sum(t.num_rows for t in tables) == 1

    def test_reraises_connection_drop_after_rows_yielded(self):
        # Once a chunk of the window is out, replaying it would duplicate rows — so a drop mid-window
        # must propagate rather than retry.
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        script = [[(1, 10), psycopg.errors.ProtocolViolation("server conn crashed?")]]
        with pytest.raises(psycopg.errors.ProtocolViolation):
            _run_windows(
                script=script,
                child_partitions=[child],
                # One row per batch, so the row really is out before the drop: rows read into the
                # batcher but not yet yielded are discarded with the failed window and re-read.
                chunk_size=1,
                is_connection_dropped=_is_connection_dropped_error,
            )

    def test_raises_after_max_connection_drop_retries(self):
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        script = [psycopg.errors.ProtocolViolation("server conn crashed?")] * (WINDOW_MAX_CONNECTION_DROP_RETRIES + 2)
        with pytest.raises(psycopg.errors.ProtocolViolation):
            _run_windows(
                script=script,
                child_partitions=[child],
                is_connection_dropped=_is_connection_dropped_error,
            )

    def test_does_not_set_per_window_statement_timeout(self):
        """Critical: this is the user's explicit requirement — no tightened timeout."""
        child = ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )
        script = [[(1, 10)]]
        factory = _FakeConnectionFactory(script)
        list(
            iterate_date_windows(
                get_connection=cast(Any, factory),
                build_windowed_query=_build_fake_query,
                schema="public",
                table_name="t",
                incremental_field="x",
                incremental_field_type=IncrementalFieldType.Date,
                db_incremental_field_last_value=date(2026, 1, 1),
                child_partitions=[child],
                chunk_size=1000,
                arrow_schema=_arrow_schema(),
                logger=structlog.get_logger(),
                initial_window=timedelta(days=1),
                clock=_FakeClock(),
                sleeper=lambda _s: None,
            )
        )
        # Inspect every query issued across all opened connections — none must
        # be a `SET statement_timeout` statement. The connection-level 10-min
        # backstop set in postgres_source.get_connection is the only timeout.
        all_queries = factory.all_executed_queries()
        assert all_queries, "expected at least one query to be executed"
        assert not any("statement_timeout" in q.lower() for q in all_queries), (
            f"iterate_date_windows must not tighten statement_timeout per window; queries: {all_queries}"
        )


class TestIterateDateWindowsRealDb:
    @pytest.mark.django_db
    def test_yields_all_rows_over_partitioned_table(self):
        logger = structlog.get_logger()
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_idw_parent (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    val INTEGER,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute(
                "CREATE TABLE test_idw_p1 PARTITION OF test_idw_parent FOR VALUES FROM ('2026-01-01') TO ('2026-01-04')"
            )
            dj_cursor.execute(
                "CREATE TABLE test_idw_p2 PARTITION OF test_idw_parent FOR VALUES FROM ('2026-01-04') TO ('2026-01-07')"
            )
            dj_cursor.execute(
                "INSERT INTO test_idw_parent (created_at, val) "
                "SELECT '2026-01-01'::date + (g % 6) * interval '1 day', g "
                "FROM generate_series(1, 60) g"
            )

            children = list_child_partitions(cast(Any, dj_cursor), "public", "test_idw_parent")
            idw_fields: list[pa.Field] = [
                pa.field("id", pa.int64()),
                pa.field("created_at", pa.date32()),
                pa.field("val", pa.int64()),
            ]
            schema = pa.schema(idw_fields)

            def get_connection():
                # Hand out the Django-bound psycopg connection. The tests run in a
                # single transaction so a fresh psycopg.connect would not see the
                # CREATE/INSERT above. Wrap Django's connection in a shim that
                # returns the same raw cursor each time and no-ops __exit__.
                return _DjangoBackedConnection(dj_cursor)

            def build_q(lo, hi):
                return _build_query(
                    "public",
                    "test_idw_parent",
                    should_use_incremental_field=True,
                    table_type="table",
                    incremental_field="created_at",
                    incremental_field_type=IncrementalFieldType.Date,
                    db_incremental_field_last_value=lo,
                    upper_bound_inclusive=hi,
                )

            tables = list(
                iterate_date_windows(
                    get_connection=get_connection,
                    build_windowed_query=build_q,
                    schema="public",
                    table_name="test_idw_parent",
                    incremental_field="created_at",
                    incremental_field_type=IncrementalFieldType.Date,
                    db_incremental_field_last_value=date(2025, 12, 31),
                    child_partitions=children,
                    chunk_size=100,
                    arrow_schema=schema,
                    logger=logger,
                    initial_window=timedelta(days=1),
                )
            )
            total = sum(t.num_rows for t in tables)
            assert total == 60


class _DjangoBackedConnection:
    """Shim wrapping a Django cursor for tests that must see uncommitted rows.

    Named cursors go through the same raw psycopg cursor, so we just alias it.
    """

    def __init__(self, dj_cursor):
        self._dj_cursor = dj_cursor
        self.closed = False

    def cursor(self, *args, **kwargs):
        return _DjangoBackedCursorCtx(self._dj_cursor)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _DjangoBackedCursorCtx:
    def __init__(self, dj_cursor):
        self._dj_cursor = dj_cursor

    def __enter__(self):
        return self._dj_cursor

    def __exit__(self, *args):
        return False


class TestIteratePartitionsRealDb:
    @pytest.mark.django_db
    def test_yields_all_rows(self):
        logger = structlog.get_logger()
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("""
                CREATE TABLE test_ip_parent (
                    id BIGSERIAL,
                    created_at DATE NOT NULL,
                    val INTEGER,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)
            """)
            dj_cursor.execute(
                "CREATE TABLE test_ip_p1 PARTITION OF test_ip_parent FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')"
            )
            dj_cursor.execute(
                "CREATE TABLE test_ip_p2 PARTITION OF test_ip_parent FOR VALUES FROM ('2026-02-01') TO ('2026-03-01')"
            )
            dj_cursor.execute(
                "INSERT INTO test_ip_parent (created_at, val) "
                "SELECT '2026-01-01'::date + (g % 40) * interval '1 day', g "
                "FROM generate_series(1, 80) g"
            )

            children = list_child_partitions(cast(Any, dj_cursor), "public", "test_ip_parent")
            ip_fields: list[pa.Field] = [
                pa.field("id", pa.int64()),
                pa.field("created_at", pa.date32()),
                pa.field("val", pa.int64()),
            ]
            arrow_schema = pa.schema(ip_fields)

            def build_q(child_schema, child_name):
                return sql.SQL("SELECT id, created_at, val FROM {s}.{t} ORDER BY id ASC").format(
                    s=sql.Identifier(child_schema), t=sql.Identifier(child_name)
                )

            def get_connection():
                return _DjangoBackedConnection(dj_cursor)

            tables = list(
                iterate_partitions(
                    get_connection=get_connection,
                    build_partition_query=build_q,
                    schema="public",
                    table_name="test_ip_parent",
                    child_partitions=children,
                    chunk_size=100,
                    arrow_schema=arrow_schema,
                    logger=logger,
                )
            )
            assert sum(t.num_rows for t in tables) == 80


class TestRlsDetectionRealDb:
    def _create_table(self, cursor, *, rls_active: bool) -> None:
        cursor.execute("CREATE TABLE test_rls_param (id SERIAL PRIMARY KEY, user_id INTEGER)")
        if not rls_active:
            return
        cursor.execute("ALTER TABLE test_rls_param ENABLE ROW LEVEL SECURITY")
        cursor.execute("ALTER TABLE test_rls_param FORCE ROW LEVEL SECURITY")
        cursor.execute("CREATE POLICY test_rls_param_policy ON test_rls_param USING (false)")
        # FORCE subjects a non-superuser owner directly; a superuser bypasses even FORCE, so observe
        # via a freshly created unprivileged role (a superuser can always create one).
        cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if cursor.fetchone()[0]:
            cursor.execute("CREATE ROLE test_rls_param_role NOLOGIN")
            cursor.execute("GRANT SELECT ON test_rls_param TO test_rls_param_role")
            cursor.execute("SET LOCAL ROLE test_rls_param_role")

    @pytest.mark.parametrize("rls_active,expected", [(False, False), (True, True)])
    @pytest.mark.django_db
    def test_role_subject_to_rls(self, rls_active, expected):
        logger = structlog.get_logger()
        with django_connection.cursor() as dj_cursor:
            self._create_table(dj_cursor, rls_active=rls_active)
            try:
                assert _role_subject_to_rls(cast(Any, dj_cursor), "public", "test_rls_param", logger) is expected
            finally:
                dj_cursor.execute("RESET ROLE")

    @pytest.mark.parametrize("rls_active,expected", [(False, False), (True, True)])
    @pytest.mark.django_db
    def test_rls_active_from_conn(self, rls_active, expected):
        with django_connection.cursor() as dj_cursor:
            self._create_table(dj_cursor, rls_active=rls_active)
            try:
                result = _rls_active_from_conn(
                    cast(Any, _DjangoBackedConnection(dj_cursor)), "public", ["test_rls_param"]
                )
                assert result == {"test_rls_param": expected}
            finally:
                dj_cursor.execute("RESET ROLE")

    @pytest.mark.django_db
    def test_rls_active_from_conn_runs_without_schema_or_names(self):
        # Regression: an early-return guard used to bail when no schema and no names were given,
        # silently dropping every RLS warning in multi-schema discovery. The full table list must
        # still be checked, so the table appears in the result (keyed by its qualified name).
        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute("CREATE TABLE test_rls_noschema (id SERIAL PRIMARY KEY)")
            result = _rls_active_from_conn(cast(Any, _DjangoBackedConnection(dj_cursor)), "", None)
            assert "public.test_rls_noschema" in result


# Message a DuckDB/Flight-SQL-backed Postgres-wire engine returns when `row_security_active` is
# absent — the engine accepts the connection but lacks the Postgres-only catalog function.
_FLIGHT_MISSING_FUNCTION_MSG = (
    "flight execute: rpc error: code = InvalidArgument desc = failed to prepare query: "
    "Catalog Error: Scalar Function with name row_security_active does not exist!"
)


class TestIsUnsupportedFunctionError:
    @pytest.mark.parametrize(
        "error,expected",
        [
            (psycopg.errors.InternalError(_FLIGHT_MISSING_FUNCTION_MSG), True),
            (Exception('function "row_security_active" does not exist'), True),
            (Exception("Unknown function: row_security_active"), True),
            # Real Postgres raises UndefinedFunction (SQLSTATE 42883) — recognised by type alone.
            (psycopg.errors.UndefinedFunction("function row_security_active(oid) does not exist"), True),
            # Different function missing -> not our concern, should still be captured.
            (Exception("function some_other_func does not exist"), False),
            # A genuine permission error mentioning the function must NOT be swallowed.
            (Exception("permission denied for function row_security_active"), False),
            (Exception("connection reset by peer"), False),
        ],
    )
    def test_recognises_missing_function(self, error, expected):
        assert _is_unsupported_function_error(error, "row_security_active") is expected


class TestIsUnsupportedStatementTimeoutError:
    @pytest.mark.parametrize(
        "error,expected",
        [
            (
                psycopg.errors.FeatureNotSupported('setting configuration parameter "statement_timeout" not supported'),
                True,
            ),
            # A wire-compatible engine may surface it as a generic error rather than FeatureNotSupported.
            (Exception('setting configuration parameter "statement_timeout" not supported'), True),
            # A genuine timeout cancellation must stay captured/retryable — it isn't an engine limitation.
            (psycopg.errors.QueryCanceled("canceling statement due to statement timeout"), False),
            (Exception("connection reset by peer"), False),
        ],
    )
    def test_recognises_unsupported_statement_timeout(self, error, expected):
        assert _is_unsupported_statement_timeout_error(error) is expected


class TestIsStatementTimeoutError:
    @pytest.mark.parametrize(
        "error,expected",
        [
            (psycopg.errors.QueryCanceled("canceling statement due to statement timeout"), True),
            # A recovery conflict is also QueryCanceled but a different message entirely.
            (psycopg.errors.QueryCanceled("canceling statement due to conflict with recovery"), False),
            # The engine-rejects-the-SET case is a different exception type, not a cancellation.
            (
                psycopg.errors.FeatureNotSupported('setting configuration parameter "statement_timeout" not supported'),
                False,
            ),
            (psycopg.OperationalError("connection reset by peer"), False),
        ],
    )
    def test_recognises_statement_timeout(self, error, expected):
        assert _is_statement_timeout_error(error) is expected


class TestRlsActiveFromConnErrorHandling:
    @staticmethod
    def _conn_raising(exc: Exception):
        conn = mock.MagicMock()
        conn.closed = False
        conn.broken = False
        conn.cursor.return_value.__enter__.return_value.execute.side_effect = exc
        return conn

    def test_unsupported_function_error_is_not_captured(self):
        # A Postgres-wire engine without `row_security_active` is an expected shape: degrade to no
        # RLS warnings without flooding error tracking.
        conn = self._conn_raising(psycopg.errors.InternalError(_FLIGHT_MISSING_FUNCTION_MSG))
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_unsupported_statement_timeout_error_is_not_captured(self):
        # A Postgres-wire engine that rejects the best-effort `SET statement_timeout` (CrateDB,
        # Materialize, Aurora DSQL, etc.) is an expected shape: degrade to no RLS warnings without
        # flooding error tracking.
        conn = self._conn_raising(
            psycopg.errors.FeatureNotSupported('setting configuration parameter "statement_timeout" not supported')
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_statement_timeout_error_is_not_captured(self):
        # This lookup runs under the same 30s SET LOCAL statement_timeout guard as the sibling
        # PK/xmin/index best-effort probes, which already degrade quietly when it fires (see
        # _xmin_capable_tables_from_conn). Hitting it here is the guard working as intended, not a
        # bug — must not flood error tracking.
        conn = self._conn_raising(psycopg.errors.QueryCanceled("canceling statement due to statement timeout"))
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_unexpected_error_is_still_captured(self):
        conn = self._conn_raising(Exception("connection reset by peer"))
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_called_once()

    def test_recovery_conflict_error_is_not_captured(self):
        # A hot-standby recovery conflict cancelling this catalog query is the same transient
        # condition the main read path already retries (`get_rows` via `_is_recovery_conflict_error`).
        # This best-effort lookup has no retry loop of its own: degrade quietly rather than flooding
        # error tracking with a condition that isn't a bug.
        conn = self._conn_raising(
            psycopg.errors.SerializationFailure("canceling statement due to conflict with recovery")
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_pooler_login_cooldown_error_is_not_captured(self):
        # A Postgres-wire-compatible source backed by DuckDB's `postgres_query()` (e.g. DuckLake's
        # duckgres bridge) can surface a transient PgBouncer server_login_retry cooldown wrapped in
        # an unrelated exception class (observed as SyntaxErrorOrAccessRuleViolation), so this must
        # be caught by message rather than type. It self-heals: degrade quietly like the other
        # expected shapes here instead of flooding error tracking.
        conn = self._conn_raising(
            psycopg.errors.SyntaxErrorOrAccessRuleViolation(
                'Unable to connect to Postgres at "host=... dbname=...": connection to server at '
                '"..." failed: FATAL:  server login has been failing, cached error: connect failed '
                "(server_login_retry)"
            )
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_activity_cancelled_error_is_not_captured(self):
        # Temporal injects a `temporalio.exceptions.CancelledError` into whatever statement is
        # running when the activity is cancelled (user cancels the sync, or it hits its
        # start_to_close_timeout). That's expected, not a bug in this best-effort lookup — don't
        # flood error tracking with it. Matched by type name, like `sync_lock._is_cancellation`,
        # so the fake class here doesn't need to depend on temporalio.
        class CancelledError(Exception):
            pass

        conn = self._conn_raising(CancelledError("Cancelled"))
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_failed_sql_transaction_is_not_captured(self):
        # This lookup shares a connection with earlier best-effort metadata queries (PK + index
        # discovery). When one of those fails on a non-Postgres engine (e.g. Redshift) its exception
        # is caught upstream but leaves the transaction aborted, so our first statement here raises
        # InFailedSqlTransaction as a downstream symptom. That's already handled, not a bug — don't
        # flood error tracking with it.
        conn = self._conn_raising(
            psycopg.errors.InFailedSqlTransaction(
                "current transaction is aborted, commands ignored until end of transaction block"
            )
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    @pytest.mark.parametrize(
        "error,transaction_status",
        [
            (
                psycopg.OperationalError("sending query failed: another command is already in progress"),
                psycopg.pq.TransactionStatus.INTRANS,
            ),
            (psycopg.OperationalError("sending query failed"), psycopg.pq.TransactionStatus.ACTIVE),
        ],
    )
    def test_busy_connection_is_not_captured(self, error, transaction_status):
        # An earlier probe on the shared connection, interrupted mid-query, can leave libpq busy, so
        # our first statement can't be sent. That's a downstream symptom, not a bug in this lookup.
        conn = self._conn_raising(error)
        conn.pgconn.transaction_status = transaction_status
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_wire_compatible_failed_transaction_error_is_not_captured(self):
        # Same downstream-aborted-transaction symptom as test_failed_sql_transaction_is_not_captured,
        # but surfaced by a Postgres-wire-compatible engine through a generic error class instead of
        # InFailedSqlTransaction (observed as InternalError with this message). Must degrade quietly
        # too, not just the native-Postgres exception type.
        conn = self._conn_raising(
            psycopg.errors.InternalError("TransactionContext Error: Current transaction is aborted (please ROLLBACK)")
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    @pytest.mark.parametrize("attr", ["closed", "broken"])
    def test_dropped_connection_is_not_captured(self, attr):
        # The shared connection can be dropped by an earlier best-effort probe or a transient blip
        # (SSH-tunnel hiccup, idle cull), so our `cursor()` call raises `OperationalError: the
        # connection is closed`. That's a downstream symptom the caller already degrades quietly —
        # don't flood error tracking with it.
        conn = mock.MagicMock()
        conn.closed = False
        conn.broken = False
        setattr(conn, attr, True)
        conn.cursor.side_effect = psycopg.OperationalError("the connection is closed")
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_not_called()

    def test_feature_not_supported_after_timeout_guard_is_still_captured(self):
        # The statement_timeout tolerance is scoped to the SET guard only. A FeatureNotSupported from
        # a catalog query after it is a genuinely unexpected shape and must still surface, not be
        # blanket-swallowed.
        conn = mock.MagicMock()
        conn.closed = False
        conn.broken = False
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = [None, psycopg.errors.FeatureNotSupported("cannot open cursor on this engine")]
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.capture_exception"
        ) as capture_mock:
            result = _rls_active_from_conn(cast(Any, conn), "public", ["t"])
        assert result == {}
        capture_mock.assert_called_once()


class TestGetRowsInitialConnectRetry:
    # Regression: the main server-cursor read path opened its initial connection with a bare
    # get_connection(), so a transient "server closed the connection unexpectedly" while
    # establishing that connection escaped and failed the whole sync — even though every other
    # read path already recovers in-process via _connect_with_dropped_retry. Wrapping the initial
    # connect in the same helper makes a transient drop retry instead of aborting.
    @pytest.mark.django_db(transaction=True)
    def test_initial_connect_retries_transient_drop(self):
        table_name = "test_initial_connect_retry"
        sd = django_connection.settings_dict

        with django_connection.cursor() as dj_cursor:
            dj_cursor.execute(f"DROP TABLE IF EXISTS {table_name}")
            dj_cursor.execute(f"CREATE TABLE {table_name} (id BIGSERIAL PRIMARY KEY, val TEXT)")
            dj_cursor.execute(f"INSERT INTO {table_name} (val) SELECT 'v' || g FROM generate_series(1, 5) g")

        @contextmanager
        def tunnel():
            yield (sd["HOST"] or "localhost", int(sd["PORT"]) if sd["PORT"] else 5432)

        real_connect = psycopg.connect

        def plain_connect(*args, **kwargs):
            # The production connect passes dummy SSL cert paths ("/tmp/no.txt"); strip the SSL
            # kwargs so the read path can reach the local test DB while we exercise the retry.
            for key in ("sslmode", "sslrootcert", "sslcert", "sslkey"):
                kwargs.pop(key, None)
            return real_connect(*args, **kwargs)

        logger = structlog.get_logger()

        try:
            with patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
                side_effect=plain_connect,
            ):
                response = postgres_source(
                    tunnel=tunnel,
                    user=sd["USER"] or "",
                    password=sd["PASSWORD"] or "",
                    database=sd["NAME"],
                    sslmode="prefer",
                    schema="public",
                    table_names=[table_name],
                    should_use_incremental_field=False,
                    logger=logger,
                    db_incremental_field_last_value=None,
                    team_id=1,
                )

            connect_calls = {"n": 0}

            def flaky_connect(*args, **kwargs):
                connect_calls["n"] += 1
                if connect_calls["n"] == 1:
                    # The exact production failure: a transient drop while establishing the read
                    # connection (here, the local 127.0.0.1 tunnel endpoint).
                    raise psycopg.OperationalError(
                        'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
                        "server closed the connection unexpectedly"
                    )
                return plain_connect(*args, **kwargs)

            with (
                patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.time.sleep"),
                patch(
                    "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres.psycopg.connect",
                    side_effect=flaky_connect,
                ),
            ):
                tables = list(cast(Iterable[Any], response.items()))

            assert connect_calls["n"] >= 2, "initial connect should have been retried after the transient drop"
            assert sum(table.num_rows for table in tables) == 5
        finally:
            with django_connection.cursor() as dj_cursor:
                dj_cursor.execute(f"DROP TABLE IF EXISTS {table_name}")


@pytest.mark.usefixtures("server_cursor_path")
class TestGetRowsInitialReadDropRetry:
    # Regression: the main server-cursor read wrapped only the *connect* in
    # _connect_with_dropped_retry, so a transient drop during the server-cursor DECLARE
    # (cursor.execute) — before any row is yielded — escaped and failed the whole sync on a
    # full-table scan, which has no stable ORDER BY and so can't resume via offset_chunking. At
    # offset 0 nothing has been emitted, so re-running the read from scratch is safe and it should
    # retry in process. Once a chunk is out, replaying it would duplicate rows, so the drop must
    # still propagate.
    _DROP = "consuming input failed: SSL connection has been closed unexpectedly"

    class _Cursor:
        def __init__(self, *, batches, drop_on_execute):
            col = mock.Mock()
            col.name = "id"
            self.description = [col]
            self._batches = list(batches)
            self._drop_on_execute = drop_on_execute

        def execute(self, *args, **kwargs):
            if self._drop_on_execute:
                raise psycopg.OperationalError(TestGetRowsInitialReadDropRetry._DROP)
            return None

        def fetchmany(self, _n):
            if not self._batches:
                return []
            batch = self._batches.pop(0)
            if isinstance(batch, BaseException):
                raise batch
            return batch

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, *, batches, drop_on_execute):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()
            self._batches = batches
            self._drop_on_execute = drop_on_execute

        def cursor(self, *args, **kwargs):
            # The named cursor is the streaming server cursor under test; the unnamed setup cursor
            # (SET statement_timeout) goes through the patched psycopg.Cursor and stays benign.
            if "name" in kwargs:
                return TestGetRowsInitialReadDropRetry._Cursor(
                    batches=self._batches, drop_on_execute=self._drop_on_execute
                )
            return mock.MagicMock()

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _run(self, connect_side_effect):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.time.sleep"),
            patch(f"{module}.psycopg.connect", side_effect=connect_side_effect) as connect_mock,
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(batches=[], drop_on_execute=False)),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            tables = list(cast(Iterable[Any], response.items()))
        return tables, connect_mock

    def test_retries_full_table_read_when_connection_drops_before_first_row(self):
        calls = {"n": 0}

        def connect_side_effect(*args, **kwargs):
            calls["n"] += 1
            # First read connect succeeds, but the server-cursor DECLARE drops; the retry reconnects
            # and serves the rows.
            drop_on_execute = calls["n"] == 1
            batches = [] if drop_on_execute else [[(1,), (2,), (3,)]]
            return self._Connection(batches=batches, drop_on_execute=drop_on_execute)

        tables, connect_mock = self._run(connect_side_effect)

        assert connect_mock.call_count >= 2, "the read should have been retried after the DECLARE-time drop"
        assert sum(table.num_rows for table in tables) == 3

    def test_reraises_full_table_drop_after_rows_yielded(self):
        # A drop after a chunk is already out must propagate: an unordered full-table scan can't
        # resume without duplicating rows, so the in-process retry must not swallow it.
        def connect_side_effect(*args, **kwargs):
            return self._Connection(
                batches=[[(1,), (2,)], psycopg.OperationalError(self._DROP)],
                drop_on_execute=False,
            )

        with pytest.raises(psycopg.OperationalError, match="SSL connection has been closed unexpectedly"):
            self._run(connect_side_effect)


@pytest.mark.usefixtures("server_cursor_path")
class TestGetRowsInitialReadLockTimeoutRetry:
    # Regression: a source-side lock_timeout hit while opening the server-cursor DECLARE
    # (cursor.execute) raises psycopg.errors.LockNotAvailable, which subclasses OperationalError and
    # so was caught by the connection-dropped handler, failed _is_connection_dropped_error, and
    # re-raised — failing the activity and flooding error tracking with a handled exception for a
    # transient lock conflict (a concurrent DDL / VACUUM FULL holding ACCESS EXCLUSIVE). It's
    # transient, so it must stay retryable; before the first row is yielded (offset 0) re-running the
    # read from scratch is safe, so it should retry in process. Once a chunk is out, replaying it
    # would duplicate rows, so the lock timeout must still propagate.
    _LOCK_TIMEOUT = "canceling statement due to lock timeout"

    class _Cursor:
        # The read server cursor. `state["declare_locks_left"]` is how many DECLAREs (cursor.execute)
        # should hit the source's lock_timeout before one succeeds; it's shared across reconnects so
        # the in-process retry opens a fresh cursor that finally gets through. Batches drive the
        # post-DECLARE fetch, and a batch that is an exception is raised mid-stream.
        def __init__(self, *, batches, state):
            col = mock.Mock()
            col.name = "id"
            self.description = [col]
            self._batches = list(batches)
            self._state = state

        def execute(self, *args, **kwargs):
            if self._state["declare_locks_left"] > 0:
                self._state["declare_locks_left"] -= 1
                raise psycopg.errors.LockNotAvailable(TestGetRowsInitialReadLockTimeoutRetry._LOCK_TIMEOUT)
            return None

        def fetchmany(self, _n):
            if not self._batches:
                return []
            batch = self._batches.pop(0)
            if isinstance(batch, BaseException):
                raise batch
            return batch

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, *, batches, state):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()
            self._batches = batches
            self._state = state

        def cursor(self, *args, **kwargs):
            # Only the named server cursor (the read under test) can hit the lock timeout; the unnamed
            # setup cursor stays benign so the lock fires on the DECLARE, not on setup.
            if "name" in kwargs:
                return TestGetRowsInitialReadLockTimeoutRetry._Cursor(batches=self._batches, state=self._state)
            return mock.MagicMock()

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _run(self, *, declare_locks_left, batches):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        # Shared across every read connection so the retry's fresh cursor sees the decremented count.
        state = {"declare_locks_left": declare_locks_left}

        def connect_side_effect(*args, **kwargs):
            return self._Connection(batches=batches, state=state)

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.time.sleep"),
            patch(f"{module}.psycopg.connect", side_effect=connect_side_effect) as connect_mock,
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(batches=[], state={"declare_locks_left": 0})),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=100, fetch_rows=100)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            tables = list(cast(Iterable[Any], response.items()))
        return tables, connect_mock, state

    def test_retries_read_when_lock_timeout_before_first_row(self):
        # The first read DECLARE hits the source's lock_timeout; the in-process retry opens a fresh
        # server cursor that succeeds and serves the rows. If the retry branch were removed the
        # LockNotAvailable would propagate and no rows would come back.
        tables, _connect_mock, state = self._run(declare_locks_left=1, batches=[[(1,), (2,), (3,)]])

        assert state["declare_locks_left"] == 0, "the read DECLARE should have hit the lock timeout"
        assert sum(table.num_rows for table in tables) == 3

    def test_reraises_lock_timeout_after_rows_yielded(self):
        # A lock timeout after a chunk is already out must propagate: an unordered full-table scan
        # can't resume without duplicating rows, so the in-process retry must not swallow it.
        with pytest.raises(psycopg.errors.LockNotAvailable, match="canceling statement due to lock timeout"):
            self._run(declare_locks_left=0, batches=[[(1,), (2,)], psycopg.errors.LockNotAvailable(self._LOCK_TIMEOUT)])


class TestPartitionIterationConnectRetry:
    # Regression: the windowed / per-partition read paths opened each window's (or partition's)
    # connection with a bare get_connection(), so a transient drop while establishing it — the
    # observed "OperationalError: the connection is lost" raised by the setup commit() inside
    # get_connection — escaped and failed the whole activity, even though every other read path
    # already recovers in-process via _connect_with_dropped_retry. Wrapping the per-window connect
    # in the same helper makes a transient drop retry instead of aborting.

    class _BenignSetupCursor:
        # psycopg.Cursor(connection) inside get_connection, used only to SET statement_timeout.
        def execute(self, *args, **kwargs):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _WindowCursor:
        # Named server-side cursor opened by iterate_date_windows; yields one batch then drains.
        def __init__(self, rows):
            id_col, val_col = mock.Mock(), mock.Mock()
            id_col.name, val_col.name = "id", "val"
            self.description = [id_col, val_col]
            self._rows = rows

        def execute(self, *args, **kwargs):
            return None

        def fetchmany(self, n):
            batch, self._rows = self._rows[:n], self._rows[n:]
            return batch

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _WindowConnection:
        def __init__(self, *, commit_error=None, rows=None):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()
            self._commit_error = commit_error
            self._rows = rows or []

        def cursor(self, *args, **kwargs):
            if "name" in kwargs:
                return TestPartitionIterationConnectRetry._WindowCursor(list(self._rows))
            # Unnamed setup cursor (metadata probes are patched out) stays benign.
            return mock.MagicMock()

        def commit(self):
            # Reproduces the production failure: a freshly opened socket dies before the setup
            # commit, so psycopg raises "the connection is lost" from inside get_connection.
            if self._commit_error is not None:
                raise self._commit_error

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # Both branches changed by the fix are covered: get_partition_strategy=None keeps
    # use_per_partition_chunking False -> iterate_date_windows (windowed path); a range strategy
    # keyed on the incremental field flips it True -> iterate_partitions (per-partition path).
    @pytest.mark.parametrize(
        "partition_strategy",
        [
            pytest.param(None, id="windowed"),
            pytest.param(PartitionStrategy(strategy="r", key_columns=("id",)), id="per_partition"),
        ],
    )
    def test_partition_connect_retries_transient_drop_in_process(self, partition_strategy):
        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64()), pa.field("val", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        connect_calls = {"n": 0}

        def connect_side_effect(*args, **kwargs):
            connect_calls["n"] += 1
            if connect_calls["n"] in (1, 2):
                # Setup connection, then the catalog re-read before streaming (metadata probes
                # are patched out).
                return TestPartitionIterationConnectRetry._WindowConnection()
            if connect_calls["n"] == 3:
                # First per-window/per-partition connect: the setup commit() inside get_connection drops.
                return TestPartitionIterationConnectRetry._WindowConnection(
                    commit_error=psycopg.OperationalError("the connection is lost")
                )
            # The retried connect succeeds and serves the rows.
            return TestPartitionIterationConnectRetry._WindowConnection(rows=[(1, 10), (2, 20), (3, 30)])

        child = ChildPartition(
            oid=1,
            schema="public",
            name="events_p1",
            partbound="FOR VALUES FROM (0) TO (100)",
        )

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", side_effect=connect_side_effect) as connect_mock,
            patch(
                f"{module}.UserServerCursor",
                side_effect=lambda _conn: TestPartitionIterationConnectRetry._BenignSetupCursor(),
            ),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=True),
            patch(f"{module}.list_child_partitions", return_value=[child]),
            patch(f"{module}.get_partition_strategy", return_value=partition_strategy),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=1000, fetch_rows=1000)),
            patch(f"{module}._get_rows_to_sync", return_value=10),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
            patch(f"{module}.time.sleep"),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["events"],
                should_use_incremental_field=True,
                logger=structlog.get_logger(),
                incremental_field="id",
                incremental_field_type=IncrementalFieldType.Integer,
                db_incremental_field_last_value=0,
                team_id=1,
            )
            # Before the fix the connect drop escaped iterate_date_windows / iterate_partitions here.
            tables = list(cast(Iterable[Any], response.items()))

        # 1 setup + 1 catalog re-read + 2 per-window/per-partition connects (1 dropped commit
        # + 1 success).
        assert connect_mock.call_count == 4
        assert sum(table.num_rows for table in tables) == 3


class TestExtractionByteBounds:
    """Extraction batches must be bounded by accumulated bytes, not by a sampled row count.

    The chunk size is derived from a p95 `octet_length` sample, so on a table whose row
    sizes span orders of magnitude a fixed row count buys no memory bound at all: a heavy
    region fetches the same row count and materialises gigabytes.
    """

    BUDGET = 8 * 1024
    BLOB = "x" * 1024

    def _schema(self) -> pa.Schema:
        fields: list[pa.Field] = [pa.field("id", pa.int64()), pa.field("val", pa.string())]
        return pa.schema(fields)

    def _child(self) -> ChildPartition:
        return ChildPartition(
            oid=1,
            schema="public",
            name="p",
            partbound="FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')",
        )

    def test_batches_flush_on_the_byte_budget_not_the_row_count(self):
        rows = [(i, "s") for i in range(200)] + [(i, self.BLOB) for i in range(200, 400)]

        with patch.object(batching, "EXTRACT_BATCH_MAX_BYTES", self.BUDGET):
            tables, _ = _run_windows(
                script=[list(rows)],
                child_partitions=[self._child()],
                chunk_size=400,
                arrow_schema=self._schema(),
            )

        assert sum(table.num_rows for table in tables) == 400
        assert [value for table in tables for value in table.column("val").to_pylist()] == [row[1] for row in rows]
        # A blob row costs ~1 KiB, so a batch that respects an 8 KiB budget holds a handful of
        # them — never the whole 400-row chunk.
        oversized = [table.num_rows for table in tables if table_payload_bytes(table) > self.BUDGET]
        assert oversized == []

    def test_fetch_pages_shrink_once_wide_rows_appear(self):
        rows = [(i, "s") for i in range(1000)] + [(i, self.BLOB) for i in range(1000, 2000)]

        with patch.object(batching, "EXTRACT_BATCH_MAX_BYTES", self.BUDGET):
            _, factory = _run_windows(
                script=[list(rows)],
                child_partitions=[self._child()],
                chunk_size=100_000,
                arrow_schema=self._schema(),
            )

        # Once a 1 KiB row has been seen, a page of the sampled row count would hold ~100 MiB.
        assert max(factory.fetch_sizes[-3:]) <= self.BUDGET // len(self.BLOB) + 1


@pytest.mark.usefixtures("server_cursor_path")
class TestFetchPageCap:
    class _Cursor:
        def __init__(self, *, named: bool, rows: list, fetch_sizes: list[int]):
            self._named = named
            self._rows = list(rows) if named else []
            self._fetch_sizes = fetch_sizes
            col = mock.Mock()
            col.name = "id"
            self.description = [col]

        def execute(self, *args, **kwargs):
            return None

        def fetchmany(self, n):
            if not self._named:
                return []
            self._fetch_sizes.append(n)
            batch, self._rows = self._rows[:n], self._rows[n:]
            return batch

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Connection:
        def __init__(self, rows, fetch_sizes):
            self.autocommit = False
            self.closed = False
            self.broken = False
            self.adapters = mock.Mock()
            self._rows = rows
            self._fetch_sizes = fetch_sizes

        def cursor(self, *args, **kwargs):
            return TestFetchPageCap._Cursor(named="name" in kwargs, rows=self._rows, fetch_sizes=self._fetch_sizes)

        def commit(self):
            return None

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fetch_sizes(self) -> list[int]:
        from contextlib import contextmanager

        @contextmanager
        def fake_tunnel():
            yield ("localhost", 5432)

        fake_table = mock.Mock()
        fake_table.to_arrow_schema.return_value = pa.schema([pa.field("id", pa.int64())])
        fake_table.type = "table"
        fake_table.columns = []
        fake_table.__contains__ = mock.Mock(return_value=False)

        fetch_sizes: list[int] = []
        rows = [(i,) for i in range(20)]

        module = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
        with (
            patch(f"{module}.psycopg.connect", return_value=self._Connection(rows, fetch_sizes)),
            patch(f"{module}.UserServerCursor", return_value=self._Cursor(named=False, rows=[], fetch_sizes=[])),
            patch(f"{module}._get_table", return_value=fake_table),
            patch(f"{module}._is_read_replica", return_value=False),
            patch(f"{module}._is_duckdb_connection", return_value=False),
            patch(f"{module}._get_primary_keys", return_value=["id"]),
            patch(f"{module}._is_partitioned_table", return_value=False),
            patch(f"{module}._get_table_chunk_size", return_value=_TableChunking(batch_rows=1000, fetch_rows=7)),
            patch(f"{module}._get_rows_to_sync", return_value=20),
            patch(f"{module}._role_subject_to_rls", return_value=False),
            patch(f"{module}._get_partition_settings", return_value=None),
        ):
            response = postgres_source(
                tunnel=lambda: fake_tunnel(),
                user="u",
                password="p",
                database="db",
                sslmode="prefer",
                schema="public",
                table_names=["companies"],
                should_use_incremental_field=False,
                logger=structlog.get_logger(),
                db_incremental_field_last_value=None,
                team_id=1,
            )
            list(cast(Iterable[Any], response.items()))

        return fetch_sizes

    def test_a_read_fetches_the_measured_page(self):
        assert max(self._fetch_sizes()) == 7
