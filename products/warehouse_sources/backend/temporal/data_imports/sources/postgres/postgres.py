from __future__ import annotations

import re
import math
import time
import errno
import weakref
import collections
import dataclasses
from collections.abc import Callable, Iterator
from contextlib import ExitStack, _GeneratorContextManager, contextmanager
from datetime import (
    UTC,
    date,
    datetime,
    time as datetime_time,
    timezone,
)
from typing import TYPE_CHECKING, Any, Literal, LiteralString, Optional, TypeVar, cast

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

from django.conf import settings

import psycopg
import pyarrow as pa
import structlog
from psycopg import sql
from psycopg.abc import AdaptContext
from psycopg.adapt import Loader
from psycopg.types.datetime import TimeLoader, TimestampLoader, TimestamptzLoader, TimetzLoader
from structlog.types import FilteringBoundLogger

from posthog.hogql.database.schema.duckdb_table_functions import is_dangerous_table_function

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.psycopg_helpers import UserServerCursor

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    DEFAULT_NUMERIC_PRECISION,
    DEFAULT_NUMERIC_SCALE,
    MAX_NUMERIC_SCALE,
    BinaryColumnReporter,
    QueryTimeoutException,
    TemporaryFileSizeExceedsLimitException,
    build_pyarrow_decimal_type,
    restrict_schema_to_columns,
    table_from_iterator,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_TABLE_SIZE_BYTES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
    incremental_type_to_initial_value,
    incremental_type_to_operator,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import SourceCursorManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    SSH_HANDSHAKE_EOF_ERROR as _SSH_HANDSHAKE_EOF_ERROR,
    open_ssh_tunnel,
    pinned_host_kwargs,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import (
    Column,
    Table,
    TableProjection,
    ValidatedRowFilter,
    compute_projected_columns,
    resolve_table_projection,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.batching import (
    EXTRACT_BATCH_MAX_BYTES,
    fetch_row_batches,
    page_rows_after_worker_deaths,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.implementation import (
    SQLSourceImplementation,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.incremental import (
    IncrementalFieldFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.keyset import (
    KeysetResumeState,
    checked_keyset_key,
    is_orderable_keyset_type,
    keyset_last_key,
    keyset_state,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates_psycopg import (
    and_join,
    render_psycopg_row_filter_conditions,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import (
    CERTIFICATE_ERRORS,
    TLSOptions,
    libpq_tls_kwargs,
    tls_options,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.postgres import (
    PostgresSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline import (
    ClientDeadlineExceededError,
    client_side_deadline,
    deadline_cursor_factory,
    deadline_server_cursor_factory,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.exceptions import XminUnsupportedError
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.partitioned_tables import (
    build_partition_query,
    get_estimated_row_count_for_partitioned_table as _get_estimated_row_count_for_partitioned_table,
    get_partition_settings_for_partitioned_table as _get_partition_settings_for_partitioned_table,
    get_partition_strategy,
    is_partitioned_table as _is_partitioned_table,
    is_supported_incremental_type_for_window,
    iterate_date_windows,
    iterate_partitions,
    list_child_partitions,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.xmin_cursor import XminCursor
from products.warehouse_sources.backend.types import IncrementalFieldType, PartitionSettings

# Sources created after this date must use SSL/TLS connections
SSL_REQUIRED_AFTER_DATE = datetime(2026, 2, 18, tzinfo=UTC)
IDENTIFIER_FUNCTION_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SYSTEM_POSTGRES_SCHEMAS = ["information_schema", "pg_catalog", "pg_toast"]

# Statement timeout applied to the row-streaming connection so a slow FETCH
# (large partitioned scan, cold cache, etc.) does not get killed by a short
# default statement_timeout on the source role.
SYNC_STATEMENT_TIMEOUT_MS = 1000 * 60 * 10  # 10 mins

METADATA_STATEMENT_TIMEOUT_MS = 1000 * 60 * 10  # 10 mins

# Client-side limit on each statement of the setup phase, which runs before the first row is read.
# It sits one minute above the server limit, so it acts only when the server limit did not. See
# `client_deadline` for the cases where that happens.
SETUP_STATEMENT_CLIENT_DEADLINE_SECONDS = METADATA_STATEMENT_TIMEOUT_MS / 1000 + 60
# `EXPLAIN` only plans the query, so one that is still running after this long waits on a lock or on
# a server that stopped answering. The plan goes to a debug log line and nothing else needs it.
EXPLAIN_CLIENT_DEADLINE_SECONDS = 60
# Client-side limit on each round trip of the connection that reads the rows: one keyset page, the
# `DECLARE` of a server cursor, one `FETCH`. It is a limit on one silent wait, not on the read, so a
# long read that keeps returning rows never reaches it. One minute above the server limit, like the
# setup limit, because the first `FETCH` of a sorted read is permitted to use the full server limit.
STREAM_STATEMENT_CLIENT_DEADLINE_SECONDS = SYNC_STATEMENT_TIMEOUT_MS / 1000 + 60
# The session statements that open a streaming connection do no work on the server.
STREAM_SESSION_SETUP_CLIENT_DEADLINE_SECONDS = 60
# The exact `COUNT(*)` of a read with no incremental filter scans the full table, on each attempt,
# before the first row is read. Its result feeds the progress display and the billing limit check
# only, so a count that is not done by this time gives way to the catalog estimate.
UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS = 60

_STREAM_SERVER_CURSOR = deadline_server_cursor_factory(STREAM_STATEMENT_CLIENT_DEADLINE_SECONDS)

# libpq options that end a connection whose peer went away. Keepalives find a dead peer on an idle
# socket in about 80 seconds. `tcp_user_timeout` (milliseconds) does the same for data that the
# peer never acknowledges. Both stay quiet while the peer answers at the TCP level, so neither
# ends a statement that the server is still working on.
_TCP_LIVENESS_KWARGS: dict[str, int] = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 5,
    "tcp_user_timeout": 60_000,
}

# Rows the row-size probe aims to measure. Enough for a stable p95 and a meaningful widest row,
# few enough that `octet_length(t::text)` — which de-toasts every value — stays cheap on a table
# whose values are megabytes each.
SIZE_SAMPLE_TARGET_ROWS = 1000
# Ceiling on rows measured when the catalog estimate is stale enough to over-sample. Reaching it
# reintroduces the head bias `_size_sample_percent` exists to remove, so keep it well clear of
# the target rather than close to it.
SIZE_SAMPLE_MAX_ROWS = 5000
# A sample can ask for arbitrarily few of a huge table's pages, but not for none of them.
MIN_SIZE_SAMPLE_PERCENT = 0.0001

# Alias for the projected `xmin` system column on xmin syncs. `SELECT *` never returns system
# columns, so it must be projected explicitly; the alias also names the ORDER BY / WHERE cursor.
XMIN_PROJECTED_COLUMN = "_ph_xmin"
# xmin replication relies on `pg_snapshot_xmin` / `xid8`, both PG13+.
XMIN_MIN_SERVER_VERSION = 130000

# Raised when `xmin` (type `IncrementalFieldType.XID`) is configured as a plain incremental/append
# field instead of going through the dedicated xmin replication sync type. Matched verbatim in
# `PostgresSource.get_non_retryable_errors`.
XMIN_AS_INCREMENTAL_FIELD_ERROR = (
    "'xmin' incremental field type is only valid for the xmin replication sync type, not for "
    "incremental or append syncs"
)

# In-process retries for a recovery conflict before the abort (non-retryable, see source.py). The
# read path counts these only once the chunk has shrunk to the floor.
_MAX_SETUP_RECOVERY_CONFLICT_RETRIES = 10
_MAX_READ_RECOVERY_CONFLICT_RETRIES = 10
# A shorter query holds its snapshot for less time, lowering the odds the replica cancels it.
_MIN_RECOVERY_CONFLICT_CHUNK_SIZE = 100

# A seek takes ACCESS SHARE once per page rather than once per read, so it meets a concurrent
# ACCESS EXCLUSIVE (a DDL, a VACUUM FULL) far more often than a server cursor does. Blocking is
# transient, so retry the page rather than fail the run; past this the lock is someone's problem.
_MAX_KEYSET_PAGE_LOCK_RETRIES = 5

# Bounded in-process retries for a transient connection drop hit *during* the setup metadata
# probes (not just the initial connect). Mirrors `_connect_with_dropped_retry`'s default; past
# this the drop is treated as sustained and re-raised for Temporal to retry the whole activity.
_MAX_SETUP_CONNECTION_DROPPED_RETRIES = 5

# Bounded in-process retries for a transient connection drop hit on the main server-cursor read
# *before* the first row is yielded (e.g. during the DECLARE, which the connect-only
# `_connect_with_dropped_retry` doesn't cover). At offset 0 nothing has been emitted, so re-running
# the read from scratch is safe even for an unordered full-table scan. Past this the drop is treated
# as sustained and re-raised for Temporal to retry the whole activity.
_MAX_INITIAL_READ_DROP_RETRIES = 5

# Bounded in-process retries for a source-side lock_timeout hit while opening the main server-cursor
# read *before* the first row is yielded — the DECLARE waited past the source's lock_timeout for a
# lock another transaction held (a concurrent DDL / VACUUM FULL taking ACCESS EXCLUSIVE conflicts
# with our ACCESS SHARE). It's transient: the lock frees once that transaction ends. At offset 0
# nothing has been emitted, so re-running the read from scratch is safe for any sync type. Past this
# the conflict is treated as sustained and re-raised for Temporal to retry the whole activity.
_MAX_INITIAL_READ_LOCK_TIMEOUT_RETRIES = 5


def new_source_requires_ssl(source_config: Any = None) -> bool:
    """Return whether a source created now must connect over SSL/TLS.

    A source created now is always past the cutoff date, so only the SSH tunnel opt-out can
    relax the requirement. Shares that branch with `source_requires_ssl` so the credential
    check the wizard runs cannot drift from the connection the sync later opens.
    """
    if source_config is not None:
        # Not every source config carries an SSH tunnel (e.g. Snowflake), and the param is typed
        # `Any` — only the tunnel opt-out can relax the SSL requirement, so its absence means "required".
        ssh_tunnel = getattr(source_config, "ssh_tunnel", None)
        if ssh_tunnel is not None and ssh_tunnel.enabled and not ssh_tunnel.require_tls.enabled:
            return False

    return True


def source_requires_ssl(source: ExternalDataSource, source_config: Any = None) -> bool:
    """Return whether this source must connect over SSL/TLS.

    SSL is required for sources created after the cutoff date, unless the
    user has explicitly opted out via the ``require_tls`` toggle on an active
    SSH tunnel.
    """
    if source.created_at < SSL_REQUIRED_AFTER_DATE:
        return False

    return new_source_requires_ssl(source_config)


class SSLRequiredError(Exception):
    """Raised when SSL/TLS is required but the database does not support it."""

    pass


# libpq connection option that pins the client encoding to UTF8. Some Postgres-wire-compatible
# engines (notably Amazon Redshift) report their `client_encoding` as the legacy alias `UNICODE`,
# which psycopg3's encoding map doesn't recognise — decoding the first query result then raises
# `NotSupportedError: codec not available in Python: 'UNICODE'`. Forcing the encoding sidesteps it.
FORCE_UTF8_CLIENT_ENCODING = "-c client_encoding=UTF8"


# Substrings PgBouncer / libpq use when the upstream backend connection died
# mid-stream. We hit these when a long-running sync holds a server-side cursor
# (and thus an open transaction) idle across the slow delta-merge phase and the
# source's idle_in_transaction_session_timeout / PgBouncer server_idle_timeout
# culls the backend. They're transient — recover by reconnecting and resuming.
_CONNECTION_DROPPED_ERROR_SUBSTRINGS = (
    "server conn crashed",
    "server closed the connection unexpectedly",
    # Narrow "connection to server …" variants only — a bare "connection to server"
    # would also match initial-connect failures like "connection to server at
    # \"host\" failed: FATAL: password authentication failed", which are permanent
    # and must not be retried.
    "connection to server was lost",
    "connection to server was closed",
    "consuming input failed",
    # The SSL-flavoured drop: an established TLS connection closed mid-handshake or mid-stream
    # (pooler/firewall idle cull, failover, network blip). libpq surfaces it bare as "... failed:
    # SSL connection has been closed unexpectedly" — no "consuming input failed" prefix — so the
    # substring above doesn't catch it. Same transient class; recover by reconnecting. A genuine
    # no-SSL-support source fails with a different message ("server does not support SSL") and, on
    # require_ssl sources, is converted to SSLRequiredError before reaching this check.
    "ssl connection has been closed unexpectedly",
    # The lower-level form of the same TLS drop: a socket-level failure during the SSL handshake or
    # read (EOF, connection reset) surfaces as "... SSL SYSCALL error: EOF detected" (and similar).
    # Same transient class as the bare SSL drop above — a pooler/firewall idle cull, failover, or
    # network blip mid-handshake — and recovers on reconnect. Never the unsupported-SSL signal,
    # which is the distinct "server does not support SSL" message.
    "ssl syscall error",
    # The plain-TCP form of the same socket-level drop: libpq reports a reset while it opens the
    # connection as "connection to server at ... failed: Connection reset by peer". A pooler,
    # firewall or load balancer that resets one connection lets the next one through. The retry is
    # bounded, so a firewall that resets every connection still fails once the attempts run out.
    "connection reset by peer",
    "no connection to the server",
    "terminating connection due to",
    # psycopg's own message when libpq finds the socket already gone (PGconn.socket
    # raises this from inside a wait, e.g. the commit at the end of get_connection).
    # Same transient dead-socket class as the libpq drops above — recover by reconnecting.
    "the connection is lost",
    # A pooler (seen with Odyssey) reports that its socket to us is already closed. This is the
    # same transient dead-socket class as "the connection is lost", so recover by reconnecting.
    "connection socket closed",
    # Supabase's Supavisor pooler reports a transient failure to reach the upstream backend (TCP
    # timeout while the backend is briefly unreachable — failover, idle cull, restart) as a
    # ConnectionFailure (SQLSTATE 08006, an OperationalError) carrying the Erlang-tuple reason
    # "{:error, :etimedout}". Same transient class as the libpq drops above — recover by
    # reconnecting. The Erlang-tuple wording is the stable, low-false-positive signal.
    "{:error, :etimedout}",
    # The connection-refused sibling of "{:error, :etimedout}": Supavisor reaches us fine but the
    # TCP connect to its upstream backend is refused while the backend is briefly down (failover,
    # restart, idle cull), surfacing as a ConnectionFailure carrying "{:error, :econnrefused}". This
    # is distinct from libpq's bare English "Connection refused" (a permanent wrong-host/port
    # misconfiguration that stays non-retryable, see source.py): here the pooler is reachable and the
    # source was streaming moments earlier in the same sync, so a fresh reconnect recovers. Match the
    # Erlang-tuple wording, the stable low-false-positive signal.
    "{:error, :econnrefused}",
    # The generic GenServer-timeout sibling: Supavisor reports a pool-level checkout or internal
    # backend-connect timeout as a ConnectionFailure carrying "{:error, :timeout}", the Erlang
    # GenServer call-timeout atom, distinct from the POSIX-level ":etimedout". Same transient pooler
    # class as :etimedout and :econnrefused (pooler couldn't hand us a backend connection; recovers
    # once the pool has capacity or the backend reconnects), so recover by reconnecting.
    "{:error, :timeout}",
    # The bare-atom sibling of "{:error, :timeout}": on some Supavisor versions the same pool
    # checkout/backend-connect timeout is reported with the reason atom alone, not wrapped in the
    # `{:error, ...}` tuple — "Failed to connect to database: :timeout" rather than "Failed to
    # connect to database: {:error, :timeout}". Same transient pooler-timeout class, so recover the
    # same way. Match the fuller phrase, not the bare ":timeout" atom, which alone is too generic
    # and would match unrelated messages that happen to mention a timeout.
    "failed to connect to database: :timeout",
    # Neon's proxy reports a compute that didn't finish waking from scale-to-zero before the
    # auth handshake deadline as a ConnectionFailure (SQLSTATE 08006, an OperationalError):
    # "Failed to connect to database: authentication did not complete within <n>ms". The wake is
    # transient (a suspended compute reactivates in seconds), so a fresh connect after a short
    # backoff succeeds — recover by reconnecting rather than failing the whole activity. Match the
    # timeout phrasing, which is distinct from the permanent credential-rejection wordings
    # ("password authentication failed", "SASL authentication failed"), and exclude the volatile
    # millisecond value.
    "authentication did not complete within",
    # A Neon-style proxy reports its own internal round trip to the control plane (used to route,
    # authenticate, or wake the compute while establishing the connection) failing with the bare,
    # generic "ERROR: Control plane request failed" — unlike the specific, actionable control-plane
    # rejections already handled in `get_non_retryable_errors` (exceeded quota, allow-listed IP,
    # disabled branch, ...), which all carry their own detailed wording. The generic form means the
    # round trip itself broke (a transient blip reaching the control plane), not that it returned a
    # customer-fixable rejection, so a fresh connect after backoff typically succeeds — the same
    # transient class as the scale-to-zero wake timeout above.
    "control plane request failed",
    # Supavisor authenticates a tenant with no static user record by running an `auth_query` against
    # the tenant's own backend database to fetch/cache the password secret used to validate the
    # client's credentials. If that secret isn't cached yet (e.g. right after Supavisor starts
    # managing the tenant) and the backend is briefly slow to answer, Supavisor's own wait for the
    # secret times out and it refuses the connect with a bare OperationalError carrying its
    # "(EAUTHQUERY)" code: "FATAL: (EAUTHQUERY) auth_query secret check timed out". This is a race in
    # the pooler's own bookkeeping, not a rejection of the credentials, so a fresh connect once the
    # secret is cached typically succeeds — recover by reconnecting rather than failing the whole
    # activity. Match the stable code, distinct from genuine credential-rejection wordings
    # ("password authentication failed", "SASL authentication failed").
    "(eauthquery)",
    # Supavisor caches the per-tenant database credentials it needs to authenticate and proxy
    # connections; when it can't fetch them (e.g. its own metadata store is briefly unreachable) it
    # retries internally and, after exhausting those attempts, trips an internal circuit breaker
    # that rejects new connects outright rather than retrying forever: a bare OperationalError
    # carrying "(ECIRCUITBREAKER) failed to retrieve database credentials after multiple attempts,
    # new connections are temporarily blocked". Same class as EAUTHQUERY above — the pooler's own
    # bookkeeping failing, not a rejection of the client's credentials — and the breaker resets once
    # the fetch succeeds again, so a fresh connect after backoff typically recovers. Match the full
    # "failed to retrieve database credentials" wording, NOT the bare "(ECIRCUITBREAKER)" code —
    # Supavisor reuses the same code for a different condition ("too many authentication failures",
    # tripped by repeated failed sign-ins). That block is not retried in-process, because retrying
    # during the block only adds attempts. source.py keeps it retryable across activity attempts.
    "(ecircuitbreaker) failed to retrieve database credentials",
    # pgcat (a Rust Postgres pooler) refuses to hand out a backend when every server in the pool is
    # currently banned/down — a failed health check bans a server and pgcat auto-unbans it after
    # `ban_time` — reporting it as SQLSTATE 58000 ("could not get connection from the pool -
    # AllServersDown"), which psycopg maps to OperationalError. It's transient by construction (a
    # banned server rejoins once it passes a health check, or the ban expires), the pgcat analog of
    # Supavisor's ECHECKOUT* pool-checkout failures above, so a fresh reconnect recovers. It can land
    # on the first discovery query (`SELECT version()` in `_is_duckdb_connection`), so the discovery
    # retry must catch it. Match the stable prefix + reason and leave pgcat's non-transient reasons
    # (e.g. BadConfig) to surface.
    "could not get connection from the pool - allserversdown",
    # PgBouncer's own pool-checkout timeout: a client already holds its PgBouncer-facing socket but
    # waits past `query_wait_timeout` for a backend to free up in transaction/statement-pooling mode.
    # PgBouncer reports this as a bare, SQLSTATE-less "query_wait_timeout" over a raw error packet
    # that doesn't follow the normal error-message framing, which psycopg surfaces as ProtocolViolation
    # rather than OperationalError. Same transient pool-capacity class as pgcat's AllServersDown and
    # Supavisor's ECHECKOUT* above — a slot frees the moment another transaction returns its backend —
    # so a fresh reconnect recovers.
    "query_wait_timeout",
    # PgBouncer's own `idle_transaction_timeout` setting: it disconnects a client that leaves a
    # transaction open (idle) for longer than the configured limit, which is exactly what our
    # server-cursor reads do between fetches during a slow delta-merge. Same bare, SQLSTATE-less
    # error-packet shape as `query_wait_timeout` above, so psycopg surfaces it as ProtocolViolation
    # rather than the `IdleInTransactionSessionTimeout` Postgres itself raises for the equivalent
    # server-side `idle_in_transaction_session_timeout` (already matched by type above) — same
    # transient class, just culled by the pooler instead of the server. A fresh reconnect recovers.
    "idle transaction timeout",
    # PgBouncer's own `client_idle_timeout` setting: it disconnects a client that is not inside a
    # transaction and has gone longer than the configured limit without a statement in flight —
    # exactly what the offset-chunking fallback's autocommit connection does between pages while
    # the destination's slow delta-merge runs between yields. Same bare, SQLSTATE-less error-packet
    # shape as `query_wait_timeout` and `idle transaction timeout` above, so psycopg surfaces it as
    # ProtocolViolation rather than OperationalError; same transient class, so a fresh reconnect
    # recovers.
    "client_idle_timeout",
    # psycopg's own message when `PQconnectStart` reports the connection BAD before the handshake
    # ever begins and libpq has no server-reported error text to attach (see
    # `psycopg.generators._connect` / `psycopg.pq.misc._clean_error_message`). Unlike every other
    # connect-time failure — which completes enough of the protocol to get an actual message, e.g.
    # "FATAL: password authentication failed" — this one is a purely local failure before any bytes
    # reach the network, typically the worker running out of a local resource needed to open a new
    # socket (file descriptors, ephemeral ports). Transient: the condition clears once the worker's
    # resource pressure eases, so a fresh connect attempt after backoff usually succeeds. The literal
    # "no error details available" suffix is the signal — libpq only omits the message in this local,
    # pre-handshake case, so it never matches a genuine (and permanent) server-reported rejection.
    "connection is bad: no error details available",
    # A TCP proxy/load balancer fronting the actual Postgres backend (common on providers that put
    # a public endpoint in front of a private-network database) reports a failed connect to its own
    # upstream as a bare FATAL error: "FATAL:  failed to connect to upstream <ip>:<port>". The proxy
    # itself answered fine; the backend behind it was momentarily unreachable (a restart, failover,
    # or scaling event on the provider's private network) — the same transient class as Supavisor's
    # "{:error, :econnrefused}"/"{:error, :etimedout}" above, just worded by a different proxy. A
    # fresh reconnect recovers once the backend is reachable again. Match the stable phrase and
    # exclude the volatile upstream ip:port.
    "failed to connect to upstream",
    # The twin of "authentication did not complete within" above for a Neon compute that's still
    # mid-wake when the proxy gives up on it: "ERROR:  The endpoint is taking longer than expected
    # to become active. Please wait a moment and try again." — Neon's own message explicitly asks
    # for a retry. With sslmode=prefer (require_ssl off), this failed SSL attempt makes libpq fall
    # back to a second, unencrypted one, which Neon separately refuses ("connection is insecure
    # (try using `sslmode=require`)") — a second line appended to the same message, so matching this
    # substring alone still classifies the whole thing. Same transient wake class as the other Neon
    # entries here; a fresh connect after a short backoff succeeds once the compute finishes waking.
    "taking longer than expected to become active",
    # A Neon-style proxy refuses a connect with "FATAL:  no primary available for branch <branch-id>"
    # when the branch's compute endpoint has no primary assigned yet — observed moments after the
    # same branch dropped a connection with "failed to connect to upstream" and an SSL EOF, i.e.
    # during a brief compute failover/promotion window, not a customer-facing restriction like the
    # permanent "branch is hibernated" / "connection not allowed for branch" entries in
    # `get_non_retryable_errors`. A fresh connect after backoff succeeds once Neon finishes assigning
    # a primary. Match the stable phrase and exclude the volatile branch id.
    "no primary available for branch",
    # PlanetScale Postgres (psdb.cloud) refuses a connect with "FATAL:  no running members
    # available for branch <branch-id>" when the branch currently has no Postgres member
    # running to serve it — the same failover/scaling-window shape as Neon's "no primary
    # available for branch" above, worded by a different provider. A fresh connect after
    # backoff succeeds once the provider brings a member back up. Match the stable phrase
    # and exclude the volatile branch id.
    "no running members available for branch",
    # A bare TCP RST, at connect time ("... failed: Connection reset by peer") or mid-stream
    # ("could not receive data from server: Connection reset by peer"). Unlike libpq's bare
    # "Connection refused" (nothing listening) or "Connection timed out" (no response at all) —
    # both permanent wrong-host/port or firewall conditions that stay non-retryable, see source.py
    # — a reset means something on the path actively killed an otherwise-reachable connection: a
    # stateful firewall or load balancer idle-culling it, a backend's listen queue momentarily
    # full, or the server restarting mid-handshake. Same transient class as the other drops above;
    # a fresh connect recovers once whatever reset the connection clears.
    "connection reset by peer",
)

# Supavisor (Supabase's connection pooler) doesn't surface a dropped upstream connection with a
# libpq/PgBouncer signature — it raises its own pooler-internal error as a generic psycopg
# InternalError_ (SQLSTATE XX000) carrying a Supavisor error code. The trailing message varies —
# both "(EDBHANDLEREXITED) DbHandler exited. Check logs for more information" and
# "(EDBHANDLEREXITED) connection to database closed. Check logs for more information" have been
# observed for the same condition — but the code is the stable signal, so match the code itself
# rather than any one message wording.
#   - EDBHANDLEREXITED: the pooler's per-session DbHandler process exited because its backend
#     connection died (idle cull, backend restart, failover).
#   - ECHECKOUTRETRIES ("failed to check out a connection after multiple retries"): the pooler
#     couldn't hand us a backend connection after retrying internally — its pool was momentarily
#     exhausted or every backend was busy. A slot frees the moment another session returns one.
#   - ECHECKOUTTIMEOUT ("unable to check out connection from the pool after <n>ms in Transaction
#     mode"): the transaction-mode sibling of ECHECKOUTRETRIES — the pooler assigns a backend per
#     transaction and couldn't check one out before its checkout timeout elapsed because the pool
#     was saturated for the whole window. Clears the moment a session returns a connection.
# These are all the same transient class as the libpq drops above and recover on reconnect. Genuine
# XX000 internal errors (data corruption, etc.) carry a different code and stay non-recoverable.
#
# Supavisor also surfaces a backend socket that closed mid-session — after the client authenticated
# — as "Internal error (authenticated): :closed", where ":closed" is the Erlang gen_tcp reason for a
# peer-closed socket (its DbHandler lost the backend connection to an idle cull, restart, or
# failover). There's no error code here, so match the full phrase including the ":closed" reason: a
# fresh reconnect re-establishes a new session — the same transient class. Matching only the
# "(authenticated)" wrapper would be too broad: a non-:closed "Internal error (authenticated): ..."
# could be a permanent pooler/protocol failure that should surface immediately, not be retried.
#
# ":einval" is the same shape with a different Erlang reason: gen_tcp returns it (POSIX EINVAL,
# "invalid argument") when a socket operation is attempted on a connection the port has already
# torn down — the same dead-backend-socket condition as ":closed", just raised on whichever side of
# the race loses after the peer closes. A fresh reconnect recovers the same way.
#
# Neon's own compute-side WAL relay ("walsender") surfaces the same generic XX000 InternalError_
# when it loses connectivity to a safekeeper — the storage-tier peer that actually holds the WAL,
# since a Neon compute doesn't keep it locally: "[walsender] Failed to read WAL (...): failed to
# connect to safekeeper-<n>.<cell>....neon.tech:<port> to fetch WAL: ... server closed the
# connection unexpectedly". Not a pooler, but the same transient class — a safekeeper failover or
# network blip — and a fresh peek recovers once Neon's storage tier is reachable again. Match the
# stable "failed to connect to safekeeper" phrase, excluding the volatile hostname/port.
_POOLER_CONNECTION_DROPPED_ERROR_SUBSTRINGS = (
    "edbhandlerexited",
    "echeckoutretries",
    "echeckouttimeout",
    "internal error (authenticated): :closed",
    "internal error (authenticated): :einval",
    "failed to connect to safekeeper",
)

# Connect-time capacity errors: the source refuses a *new* connection because it has hit a
# connection limit, not because anything is misconfigured. PostgreSQL raises "sorry, too many
# clients already" once max_connections is reached, "remaining connection slots are reserved for
# roles with the SUPERUSER attribute" once only the superuser_reserved_connections slots remain,
# and "too many connections for role" once a role's own CONNECTION LIMIT is hit. Supabase's
# Supavisor session-mode pooler reports its own variant when every client slot it exposes is in use
# ("(EMAXCONNSESSION) max clients reached in session mode - max clients are limited to pool_size:
# <n>"). Supavisor also has an instance-wide sibling: when the pooler's total client-facing
# connection count (across every tenant it serves, not just this one) hits its own configured cap,
# it refuses new connects with "FATAL:  (EMAXCONN) max client connections reached, limit: <n>" — the
# same transient capacity class, since a slot frees the moment any tenant's connection closes.
# PgBouncer-style poolers (Supavisor included — it mimics PgBouncer's wire errors in places) report
# the same instance-wide cap with a different literal: "FATAL:  no more connections allowed
# (max_client_conn)". All of these are transient capacity conditions on the customer's database or
# pooler — a slot frees the moment another connection closes (or a session ends) — so a fresh connect
# after a short backoff usually succeeds. Retried in-process on the read/sync connect path (see
# `_is_dropped_or_connect_timeout` / `_connect_with_dropped_retry`); kept retryable and intentionally
# NOT added to `get_non_retryable_errors` (see source.py). The Supavisor matches are on the stable
# "max clients reached in session mode" / "max client connections reached" phrases, excluding the
# volatile pool_size/limit numbers and the "(EMAXCONNSESSION)" / "(EMAXCONN)" codes (mirrors the
# `PostgresErrors` validation mapping in source.py). The PgBouncer-style match is the whole stable
# phrase, which carries no volatile part.
_CONNECTION_LIMIT_ERROR_SUBSTRINGS = (
    "sorry, too many clients already",
    "remaining connection slots are reserved",
    "too many connections for role",
    "max clients reached in session mode",
    "max client connections reached",
    "no more connections allowed (max_client_conn)",
    # Odyssey's per-user pool limit: "too many active clients for user (pool_size for user <u>
    # reached <n>)". Match the stable phrase and leave out the volatile user and pool_size number.
    "too many active clients for user",
)

# Exception types that can carry a connection-dropped error. ProtocolViolation is
# PgBouncer's synthetic error packet; OperationalError is libpq detecting the dead
# socket. IdleInTransactionSessionTimeout (SQLSTATE 25P03) is what Postgres raises
# when the source's idle_in_transaction_session_timeout culls our backend while a
# server-side cursor holds a transaction open across the slow delta-merge between
# yields — psycopg maps it to InternalError, not OperationalError, so it must be
# named explicitly or the type-based catch below would miss it. InternalError_ is the
# generic XX000 class Supavisor's "DbHandler exited" pooler drop arrives as; it's only
# treated as a drop when its message matches the narrow pooler signature above. OSError
# is not psycopg-specific — it's the bare exception the connect-path socket setup raises on
# EMFILE/ENFILE (see `_is_too_many_open_files_error`) — but every site below narrows it with
# a message/errno-based predicate before retrying, so an unrelated OSError still re-raises.
_CONNECTION_DROPPED_ERROR_TYPES = (
    psycopg.errors.ProtocolViolation,
    psycopg.OperationalError,
    psycopg.errors.IdleInTransactionSessionTimeout,
    psycopg.errors.InternalError_,
    OSError,
)


def _safe_close_connection(connection: psycopg.Connection | None) -> None:
    """Close a connection without raising.

    Prefer this over Connection.__exit__ for teardown in exception handlers:
    __exit__ attempts a commit/rollback first, which can itself raise on a
    broken connection and mask the original error. close() just releases the
    socket. Accepts None so callers can close a connection that was never opened
    (a connect that raised before assigning) without a None-check at each site.
    """
    if connection is None or connection.closed:
        return
    try:
        connection.close()
    except Exception:
        pass


def _is_connection_dropped_error(error: BaseException) -> bool:
    """True if the error indicates the upstream connection was dropped mid-stream.

    psycopg surfaces these as ProtocolViolation (PgBouncer's synthetic error
    packet) or OperationalError (libpq detecting the dead socket), so we match on
    type and message rather than a single SQLSTATE.

    IdleInTransactionSessionTimeout is the exception: it carries SQLSTATE 25P03 and
    unambiguously means the source terminated our backend for holding a transaction
    open too long, so the type alone is enough — no message match required.
    """
    if isinstance(error, psycopg.errors.IdleInTransactionSessionTimeout):
        return True
    if isinstance(error, psycopg.errors.ProtocolViolation | psycopg.OperationalError):
        message = " ".join(str(arg) for arg in error.args).lower()
        return any(substring in message for substring in _CONNECTION_DROPPED_ERROR_SUBSTRINGS)
    # Supavisor's pooler drop and Neon's own walsender-to-safekeeper drop both arrive as a generic
    # XX000 InternalError_, not the libpq/PgBouncer types above, so match on their own narrow
    # signatures (see _POOLER_CONNECTION_DROPPED_*).
    if isinstance(error, psycopg.errors.InternalError_):
        message = " ".join(str(arg) for arg in error.args).lower()
        return any(substring in message for substring in _POOLER_CONNECTION_DROPPED_ERROR_SUBSTRINGS)
    return False


def _is_connection_limit_error(error: BaseException) -> bool:
    """True if the source refused a connection because it's at a connection limit.

    Usually a connect-time refusal (`psycopg.OperationalError`), but a pooler that caches an
    upstream login failure instead reveals the limit on the first query as a `ProtocolViolation`
    ("server login has been failing, cached error: remaining connection slots are reserved ..."),
    so match that type too. Distinct from `_is_connection_dropped_error` — the backend connection
    was never usable — but the same transient capacity class: a slot frees the moment another
    connection closes, so it stays retryable and is never a `NonRetryableError`.
    """
    if not isinstance(error, psycopg.OperationalError | psycopg.errors.ProtocolViolation):
        return False
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(substring in message for substring in _CONNECTION_LIMIT_ERROR_SUBSTRINGS)


def _is_too_many_open_files_error(error: BaseException) -> bool:
    """True if the connect attempt failed because this worker process is out of file descriptors.

    The tunnel/TLS socket setup on the connect path (`_tunnel_with_handshake_translation`,
    psycopg's own socket creation before libpq takes over) raises a bare `OSError` — not a
    psycopg exception — when `socket()` hits EMFILE (this process's fd table is full) or ENFILE
    (the system-wide table is full). Same transient-capacity class as `_is_connection_limit_error`:
    a descriptor frees the moment another connection/cursor/tunnel in this worker closes, so a
    fresh connect after backoff usually succeeds. It's fd pressure on our own worker, never a
    customer database or config problem, so it stays retryable and must never become a
    `NonRetryableError`.
    """
    return isinstance(error, OSError) and error.errno in (errno.EMFILE, errno.ENFILE)


# Connect-time "server not ready" refusals: PostgreSQL rejects a *new* connection with SQLSTATE
# 57P03 (cannot_connect_now) while it is still coming up — a primary or standby booting ("the
# database system is starting up"), a server replaying WAL after a crash ("the database system is
# in recovery mode"), or a hot standby that has accepted the connection attempt but not yet reached
# a consistent recovery point ("the database system is not yet accepting connections", DETAIL
# "Consistent recovery state has not been yet reached"). The same SQLSTATE also covers the mirror
# case at the other end of the server's lifecycle: a smart/fast shutdown in progress refuses new
# connections with "the database system is shutting down" while existing backends are terminated
# (that termination surfaces separately as "terminating connection due to administrator command",
# already retried via `_CONNECTION_DROPPED_ERROR_SUBSTRINGS`). All are transient: the server begins
# accepting connections again within seconds once startup/recovery/restart completes, so a fresh
# connect after a short backoff succeeds. libpq surfaces these as a bare OperationalError at connect
# time (no SQLSTATE-mapped subclass), so match on the stable message. Deliberately NOT the permanent
# hot-standby-disabled refusal — that reads "the database system is not accepting connections"
# (no "yet") with DETAIL "Hot standby mode is disabled" and stays non-retryable (see source.py's
# `get_non_retryable_errors`); none of the substrings below appear in it.
_SERVER_STARTING_UP_ERROR_SUBSTRINGS = (
    "the database system is starting up",
    "the database system is not yet accepting connections",
    "the database system is in recovery mode",
    "the database system is shutting down",
)


def _is_server_starting_up_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(substring in message for substring in _SERVER_STARTING_UP_ERROR_SUBSTRINGS)


# A connect-time refusal some proxy/pooler layers in front of Postgres raise during their own brief
# internal hiccup: a bare "FATAL:  service temporarily unavailable" with no SQLSTATE-mapped
# subclass and none of the lifecycle wording above (it names no startup/shutdown/recovery state, and
# no capacity limit like `_CONNECTION_LIMIT_ERROR_SUBSTRINGS`). Deterministic for the moment it's
# raised but self-recovering on a fresh attempt once the outage clears, so it stays retryable rather
# than disabling the sync.
_SERVICE_UNAVAILABLE_ERROR_SUBSTRING = "service temporarily unavailable"


def _is_service_unavailable_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    return _SERVICE_UNAVAILABLE_ERROR_SUBSTRING in " ".join(str(arg) for arg in error.args).lower()


def _is_dropped_or_connect_timeout(error: BaseException) -> bool:
    """Transient connect-path failures the import/read reconnect recovers from in process.

    A mid-stream drop (`_is_connection_dropped_error`), a connect-time timeout, a connect-time
    connection-limit refusal (`_is_connection_limit_error`), a connect-time "server not ready"
    refusal while the source is still starting up / recovering (`_is_server_starting_up_error`), a
    proxy/pooler reporting a brief service outage (`_is_service_unavailable_error`), or this worker
    process running out of file descriptors while opening the socket
    (`_is_too_many_open_files_error`). psycopg raises `ConnectionTimeout` ("connection timeout
    expired") only while *establishing* a connection, never mid-query, so on the import/read path
    it's transient: the source was reachable moments earlier in the same sync, and the reconnect
    just needs retrying. Connection-limit refusals ("sorry, too many clients already", etc.),
    server-still-starting-up refusals ("the database system is not yet accepting connections", etc.),
    and bare service-unavailable refusals are likewise transient — a slot frees the moment another
    connection closes, the server begins accepting connections once startup/recovery finishes, and a
    proxy/pooler outage clears on its own. A file-descriptor exhaustion is the same shape on our side
    of the wire: a descriptor frees the moment another connection/cursor in this worker closes. Used
    by the read/sync connect retry (`_connect_with_dropped_retry`) and the `offset_chunking`
    reconnect. The schema-discovery path retries drops, connection-limit refusals, server-startup
    refusals, and recovery conflicts too (via `_is_dropped_or_connection_limit`) but deliberately
    keeps failing fast on connect-time *timeouts*, where a timeout usually means an unreachable host
    / unconfigured firewall (see `PostgresErrors`). A fast failure there is still retried by the
    activity, because `get_retryable_errors` lists the timeout.
    """
    return (
        _is_connection_dropped_error(error)
        or _is_connection_limit_error(error)
        or _is_server_starting_up_error(error)
        or _is_service_unavailable_error(error)
        or _is_too_many_open_files_error(error)
        or isinstance(error, psycopg.errors.ConnectionTimeout)
    )


def _is_dropped_or_connection_limit(error: BaseException) -> bool:
    """Transient conditions the background schema-discovery retry recovers from in process.

    A mid-stream drop (`_is_connection_dropped_error`), a connection-limit refusal
    (`_is_connection_limit_error`), a "server not ready" refusal while the source is still starting
    up / recovering (`_is_server_starting_up_error`), a proxy/pooler reporting a brief service outage
    (`_is_service_unavailable_error`), or a hot-standby recovery conflict
    (`_is_recovery_conflict_error`). All are transient — a slot frees as connections close, a
    pooler-cached login failure clears once the upstream has capacity, the server begins accepting
    connections once startup/recovery finishes, a proxy/pooler outage clears on its own, and a
    recovery conflict clears once the replica's WAL replay moves past the conflicting row versions —
    so discovery retries them on a fresh connection instead of failing the activity and surfacing
    captured error-tracking noise. The import read path already retries the same recovery-conflict
    condition mid-stream (see `handle_recovery_conflict`); discovery just needed the same treatment.
    Unlike the read/sync connect path (`_is_dropped_or_connect_timeout`), a connect-time *timeout* is
    deliberately excluded: during discovery a timeout usually means a now-unreachable host, which
    should fail fast rather than burn the retry budget.
    """
    return (
        _is_connection_dropped_error(error)
        or _is_connection_limit_error(error)
        or _is_server_starting_up_error(error)
        or _is_service_unavailable_error(error)
        or _is_recovery_conflict_error(error)
    )


def _is_recovery_conflict_error(error: BaseException) -> bool:
    """True if the error is a Postgres hot-standby recovery conflict, at read or connect time.

    A read canceled by the standby surfaces as SerializationFailure (SQLSTATE 40001), but when the
    standby cancels the *connection's own startup* the failure comes back as a plain
    OperationalError ("connection failed: ... FATAL: canceling statement due to conflict with
    recovery") with no SQLSTATE-mapped subclass. Match the stable message so both are recognised.
    """
    if not isinstance(error, psycopg.OperationalError):
        return False
    return "conflict with recovery" in " ".join(str(arg) for arg in error.args)


def _raise_if_setup_connection_broken(connection: psycopg.Connection) -> None:
    """Surface a connection dropped during metadata discovery as a retryable error.

    The best-effort probes run during `postgres_source` setup (`_explain_query`,
    `_get_table_chunk_size`, and the numeric-scale probe in `_get_table`) isolate their
    queries in `connection.transaction(savepoint_name=...)`. When the upstream
    connection drops mid-probe, psycopg's `Transaction.__exit__` skips its savepoint
    teardown — it early-returns whenever the connection is no longer OK — leaving the
    connection's transaction-nesting counter incremented. The surrounding helpers then
    swallow the follow-up "connection closed" errors, so discovery finishes "successfully"
    and the implicit commit in the enclosing `with connection:` raises a misleading
    `ProgrammingError: Explicit commit() forbidden within a Transaction context`, burying
    the real cause.

    A hard drop flips the connection to `broken`, but a drop that lands precisely while
    psycopg is entering or leaving the probe's `transaction()` block can leave the nesting
    counter incremented while `broken` stays False (the connection is `INERROR`, not BAD).
    `commit()` refuses outright whenever that counter is non-zero, so checking `broken` alone
    misses this case. Detect either signal and raise the actual dropped-connection error
    (transient, so it stays retryable) — the activity then retries on a fresh connection
    instead of failing on the self-inflicted commit error.
    """
    if connection.broken or getattr(connection, "_num_transactions", 0) > 0:
        raise psycopg.OperationalError("connection to server was lost during table metadata discovery")


_T = TypeVar("_T")


def _retry_on_connection_dropped(
    operation: Callable[[], _T],
    logger: FilteringBoundLogger,
    *,
    max_attempts: int = 5,
    is_retryable: Callable[[BaseException], bool] = _is_connection_dropped_error,
) -> _T:
    """Run `operation`, retrying transient connection errors with bounded backoff.

    `is_retryable` decides which errors are transient; it defaults to `_is_connection_dropped_error`
    (mid-stream drops only). The read/sync connect path widens it to also retry connect-time timeouts
    and connection-limit refusals (see `_connect_with_dropped_retry` / `_is_dropped_or_connect_timeout`).
    Permanent errors (auth failures, SSL-required) are re-raised immediately because no predicate
    matches them.
    """
    attempt = 0
    while True:
        try:
            return operation()
        except _CONNECTION_DROPPED_ERROR_TYPES as e:
            if not is_retryable(e):
                raise
            attempt += 1
            if attempt >= max_attempts:
                raise
            logger.debug(f"Transient connection error ({e}). Retrying (attempt {attempt}/{max_attempts})")
            time.sleep(min(2 * attempt, 30))


def _connect_with_dropped_retry(
    connect: Callable[[], psycopg.Connection],
    logger: FilteringBoundLogger,
    *,
    max_attempts: int = 5,
) -> psycopg.Connection:
    """Open a connection via `connect`, retrying transient connection-dropped errors.

    The streaming recovery path (offset chunking) is reached precisely because the
    source just dropped our connection (idle cull, failover, mid-stream SSL EOF), so
    the very reconnect that bootstraps the recovery can itself hit a still-recovering
    source and fail with another connection-dropped error — time out establishing the
    socket, or refuse the reconnect with a connection-limit error while still saturated.
    Without this, that transient failure escapes the recovery loop and fails the whole sync.
    Retry all transient classes with bounded backoff; permanent errors (auth failures,
    SSL-required) are re-raised immediately because no transient predicate matches them.
    """
    return _retry_on_connection_dropped(
        connect, logger, max_attempts=max_attempts, is_retryable=_is_dropped_or_connect_timeout
    )


def _next_recovery_conflict_chunk_size(chunk_size: int, successive_errors: int) -> int:
    # Only shrink on a sustained conflict — successive_errors resets on a yielded chunk.
    if successive_errors >= 5 and chunk_size > _MIN_RECOVERY_CONFLICT_CHUNK_SIZE:
        return max(int(chunk_size / 1.5), _MIN_RECOVERY_CONFLICT_CHUNK_SIZE)
    return chunk_size


def _recovery_conflict_abort_error(retries: int) -> Exception:
    # Non-retryable (see source.py): once in-process retries are exhausted the conflict is sustained,
    # and a whole-activity retry just re-reads from offset 0 into the same wall.
    return Exception(
        f"Read replica kept canceling reads due to conflict with recovery after {retries} retries. "
        f"Increase max_standby_streaming_delay or enable hot_standby_feedback on the replica, or sync "
        f"from the primary database instead of the read replica."
    )


def _unorderable_read_abort_error(schema: str, table_name: str) -> Exception:
    # Non-retryable (see source.py): a full-table read orders nothing, so a re-read can only be paged
    # by seeking on a key that is unique and never NULL. Without one there is no safe page order at
    # all, and every whole-activity retry re-reads into the same wall.
    return Exception(
        f"Read replica canceled the read of {schema}.{table_name} due to conflict with recovery, and "
        f"the table has no key that can resume a canceled read. Resuming needs a key that is unique "
        f"and never NULL. Add a primary key to the table, increase max_standby_streaming_delay or "
        f"enable hot_standby_feedback on the replica, or sync from the primary database instead."
    )


def _statement_timeout_as_non_retryable(
    error: BaseException,
    *,
    should_use_incremental_field: bool,
    incremental_field: str | None,
) -> QueryTimeoutException | None:
    """Classify a statement_timeout (QueryCanceled) hit while streaming rows.

    A chunk/fetch that exhausts the 10-min statement_timeout cannot complete in
    time — usually a missing index on the incremental field or a deep OFFSET scan —
    so retrying is futile. On incremental syncs, map it to the same non-retryable
    QueryTimeoutException the server-cursor and windowed read paths already raise,
    with an actionable message. Returns None when the error is not a statement
    timeout, or the sync is non-incremental — a full-table read restarts from scratch,
    so the caller keeps it retryable and words it with `_full_table_timeout_error`.
    """
    if not isinstance(error, psycopg.errors.QueryCanceled) or not should_use_incremental_field:
        return None
    return QueryTimeoutException(
        f"10 min timeout statement reached. Please ensure your incremental field "
        f"({incremental_field}) has an appropriate index created"
    )


_FULL_TABLE_TIMEOUT_ERROR = (
    "Reading this table hit your database's statement timeout before it finished. Switch the "
    "table to incremental replication in its sync settings so each run reads less."
)


def _full_table_timeout_error() -> Exception:
    """Build the timeout error for a full-table read cancelled by the statement_timeout.

    `_statement_timeout_as_non_retryable` covers incremental reads only, so a full-table read used
    to propagate psycopg's raw "canceling statement due to statement timeout" — driver text that
    names neither the table nor anything the customer can change. This stays a plain retryable
    Exception, matching no key in `get_non_retryable_errors`: a full-table read restarts from
    scratch, so unlike an incremental read it can still finish on a later attempt. The source lists
    the text in `get_retryable_errors`, because the timeout is the customer's own setting and not
    a PostHog defect to report on every attempt.
    """
    return Exception(_FULL_TABLE_TIMEOUT_ERROR)


def _keyset_page_timeout_error(keyset_primary_keys: list[str]) -> Exception:
    """Build the timeout error for a keyset page cancelled by the statement_timeout.

    A seek page reads a bounded `LIMIT n`, so exhausting a 10-minute timeout on one says the plan is
    wrong, not that the table is large — `_full_table_timeout_error` would tell the customer to make
    each run read less, which they already are. The usual cause is the walk not being served by the
    primary-key index, so name that instead. Plain retryable Exception, matching that function: a
    later attempt resumes at the last committed key rather than starting over.
    """
    keys = ", ".join(keyset_primary_keys)
    return Exception(
        f"Reading one page of this table hit your database's statement timeout. Each page reads a "
        f"bounded range of ({keys}) and orders by it, so check that an index on ({keys}) serves that "
        f"order — a row filter on another indexed column can pull the planner off it."
    )


def _raised_while_closing_generator(error: BaseException) -> bool:
    """True when `error` surfaced while the row generator was being closed.

    Closing a suspended generator raises GeneratorExit at the yield; the server
    cursor / connection `__exit__` then runs and can itself issue a round-trip
    (closing the server cursor, the implicit rollback) that hits the
    statement_timeout and raises QueryCanceled, with the GeneratorExit left as
    its `__context__`. The consumer is already done — the sync finished, or the
    activity is being cancelled — so a teardown error here is irrelevant to the
    sync outcome and must not be re-raised: doing so masks the real cause (e.g.
    the cancellation) and floods error tracking with phantom statement timeouts.
    """
    seen: set[int] = set()
    ctx: BaseException | None = error.__context__
    while ctx is not None and id(ctx) not in seen:
        if isinstance(ctx, GeneratorExit):
            return True
        seen.add(id(ctx))
        ctx = ctx.__context__
    return False


def _schema_discovery_timeout_error() -> QueryTimeoutException:
    """Build the timeout error for the schema discovery catalog scan in `_schemas_from_conn`.

    That function already raises `statement_timeout` to `METADATA_STATEMENT_TIMEOUT_MS` before this
    query, so hitting it here means the catalog has enough tables/columns in scope that enumerating
    them can't finish even under the generous timeout — a fixed cost of the schema's size, not
    something a retry against the same schema fixes. Narrowing the source's `schema` field, or the
    tables selected for sync, is the customer's lever. Distinct wording from
    `_statement_timeout_as_non_retryable`'s incremental-field message, which doesn't apply here —
    this query scans every table in scope, not one column.
    """
    return QueryTimeoutException(
        "Timed out listing table columns while discovering the database schema. There are enough "
        "tables in scope that PostHog could not enumerate their columns within the timeout. Narrow "
        "the schema selected for this source, or reduce the number of tables synced, then re-enable "
        "the sync."
    )


def _pk_uniqueness_probe_timeout_error() -> QueryTimeoutException:
    """Build the timeout error for the fallback `id` primary-key uniqueness probe.

    When a table has no declared primary key we fall back to assuming `id` is unique and verify
    it with a full-table `GROUP BY id HAVING COUNT(*) > 1`, which can exhaust the statement_timeout
    on large tables. The generic table-setup timeout message points at the incremental field, but
    indexing that field doesn't help this probe — the fix is a primary key / index on `id`. Keeps
    the "has an appropriate index" fragment so it stays non-retryable at the activity layer too
    (see source.py).
    """
    return QueryTimeoutException(
        'Timed out verifying that the "id" column is unique. This table has no primary key, so '
        'PostHog assumed "id" was unique to sync incrementally but could not confirm it within the '
        'timeout. Add a primary key, or ensure the "id" column has an appropriate index created, so '
        "PostHog can sync this table incrementally."
    )


@dataclasses.dataclass(frozen=True)
class PostgresDiscoveredSchema:
    source_catalog: str | None
    source_schema: str
    source_table_name: str
    columns: list[tuple[str, str, bool]]


def _is_duckdb_connection(cursor: psycopg.Cursor) -> bool:
    cursor.execute("SELECT version()")
    row = cursor.fetchone()
    version = str(row[0]) if row and row[0] is not None else ""
    return "duckdb" in version.lower() or "duckgres" in version.lower()


def _get_sslmode(require_ssl: bool) -> str:
    """Return the appropriate sslmode based on whether SSL is required.

    Args:
        require_ssl: If True, returns "require" which forces SSL and fails if
            the server doesn't support it. If False, returns "prefer" which
            tries SSL but falls back to unencrypted if not available.
    """

    if settings.TEST or settings.DEBUG or settings.E2E_TESTING:
        return "prefer"

    return "require" if require_ssl else "prefer"


# Transaction-mode connection poolers reject the libpq `options` startup parameter outright:
# Supabase's Supavisor (port 6543) and PgBouncer in transaction mode report "unsupported startup
# parameter: options", and AWS RDS Proxy reports "RDS Proxy currently doesn't support command-line
# options". Neon's pooler names the offending setting instead — "unsupported startup parameter in
# options: statement_timeout" — so match on the prefix rather than any one parameter name.
# Beyond client_encoding=UTF8 for Redshift's legacy UNICODE alias (see FORCE_UTF8_CLIENT_ENCODING),
# `options` only ever carries server-side timeouts that the caller's own deadlines already bound —
# so when a server rejects it, dropping it and retrying is safe. The RDS Proxy text uses a
# typographic apostrophe, so match the apostrophe-free tail.
_OPTIONS_STARTUP_PARAM_UNSUPPORTED_SUBSTRINGS = (
    "unsupported startup parameter: options",
    "unsupported startup parameter in options",
    "support command-line options",
)


def _is_options_startup_param_unsupported(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(substring in message for substring in _OPTIONS_STARTUP_PARAM_UNSUPPORTED_SUBSTRINGS)


# libpq reports a non-'S'/'N' byte to its SSLRequest packet as "received invalid response to SSL
# negotiation: <byte>". The handshake mentions SSL, but the cause is that the host/port doesn't
# reach a PostgreSQL server speaking the SSL protocol — a wrong port, an HTTP/proxy/edge endpoint,
# or a TCP proxy fronting a paused/deleted database. Don't mislabel it "SSL not supported": let the
# raw message reach `get_non_retryable_errors` for an accurate, non-retryable diagnosis.
# The source type the managed-warehouse host exemption is keyed on. Kept next to the one
# connect this module opens so a managed warehouse host is treated the same at connect time
# as it is at validation time.
_HOST_CHECK_SOURCE_TYPE = "postgres"

_INVALID_SSL_NEGOTIATION_RESPONSE_SUBSTRING = "received invalid response to ssl negotiation"


def _is_invalid_ssl_negotiation_response(error: BaseException) -> bool:
    return _INVALID_SSL_NEGOTIATION_RESPONSE_SUBSTRING in " ".join(str(arg) for arg in error.args).lower()


# libpq mentions SSL when it refuses the server certificate or the server refuses ours. The server
# does speak TLS there, so the "enable SSL" advice of `SSLRequiredError` would mislead.
def _is_certificate_rejection(error: BaseException) -> bool:
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(marker in message for marker in CERTIFICATE_ERRORS)


def _open_connection(
    *, team_id: int | None = None, tls: TLSOptions | None = None, **connect_kwargs: Any
) -> psycopg.Connection:
    """The one `psycopg.connect` in this module. Every connection to a source database opens
    here so that `pinned_host_kwargs` decides what gets dialed.

    Retries without the libpq `options` startup parameter when the server rejects it. See
    `_OPTIONS_STARTUP_PARAM_UNSUPPORTED_SUBSTRINGS` for why transaction-mode poolers reject
    `options` and why dropping it is safe.
    """
    if tls is not None:
        tls_files = ExitStack()
        tls_kwargs = tls_files.enter_context(libpq_tls_kwargs(tls))
        try:
            connection = _open_connection(team_id=team_id, **{**connect_kwargs, **tls_kwargs})
        except BaseException:
            tls_files.close()
            raise
        # libpq 17 reads the certificate files again for every `cancel_safe` request, so they must
        # last as long as the connection.
        weakref.finalize(connection, tls_files.close)
        return connection
    connect_kwargs.update(
        pinned_host_kwargs(
            connect_kwargs["host"],
            port=connect_kwargs.get("port", 5432),
            connect_timeout=connect_kwargs.get("connect_timeout", 15),
            team_id=team_id,
            source_type=_HOST_CHECK_SOURCE_TYPE,
        )
    )
    # The source database is user-controlled, so its cursors refuse binary-format results. A caller
    # that passes `cursor_factory=None` asks for the default cursor, which must be the guarded one.
    connect_kwargs["cursor_factory"] = connect_kwargs.get("cursor_factory") or UserServerCursor
    try:
        return psycopg.connect(**connect_kwargs)
    except psycopg.OperationalError as e:
        if not (connect_kwargs.get("options") and _is_options_startup_param_unsupported(e)):
            raise
    # Retry outside the `except` block: a genuine failure on the options-less connect (bad
    # password, tenant not found) must propagate on its own, not chained to the benign — and now
    # recovered — "options unsupported" error, which otherwise masks the real cause in error tracking.
    return psycopg.connect(**{k: v for k, v in connect_kwargs.items() if k != "options"})


def _connect_to_postgres(
    *,
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    require_ssl: bool = False,
    connect_timeout: int = 15,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
    **kwargs: Any,
) -> psycopg.Connection:
    sslmode = _get_sslmode(require_ssl)
    # Redshift (and other Postgres-wire-compatible engines) report `client_encoding` as the legacy
    # alias `UNICODE`, which psycopg3's encoding map doesn't recognise — it raises
    # `NotSupportedError: codec not available in Python: 'UNICODE'` the first time it decodes a query
    # result. Pinning the client encoding makes the server report `UTF8` instead, which psycopg maps
    # cleanly. We always force UTF8 and append any caller-supplied `options` after it.
    caller_options = kwargs.pop("options", None)
    options = f"{FORCE_UTF8_CLIENT_ENCODING} {caller_options}" if caller_options else FORCE_UTF8_CLIENT_ENCODING
    try:
        return _open_connection(
            team_id=team_id,
            tls=tls,
            host=host,
            port=port,
            dbname=database,
            user=user,
            password=password,
            sslmode=sslmode,
            connect_timeout=connect_timeout,
            sslrootcert="/tmp/no.txt",
            sslcert="/tmp/no.txt",
            sslkey="/tmp/no.txt",
            **_TCP_LIVENESS_KWARGS,
            options=options,
            **kwargs,
        )
    except psycopg.OperationalError as e:
        if (
            require_ssl
            and "SSL" in str(e)
            and not _is_invalid_ssl_negotiation_response(e)
            and not _is_certificate_rejection(e)
            and not _is_connection_dropped_error(e)
        ):
            raise SSLRequiredError(
                "SSL/TLS connection is required but your database does not support it. "
                "Please enable SSL/TLS on your PostgreSQL server or contact your database administrator."
            ) from e
        raise


@contextmanager
def pg_connection(
    *,
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    require_ssl: bool = False,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
) -> Iterator[psycopg.Connection]:
    """Context manager that opens a postgres connection and ensures it is closed on exit."""
    conn = _connect_to_postgres(
        host=host,
        port=port,
        database=database,
        user=user,
        password=password,
        require_ssl=require_ssl,
        team_id=team_id,
        tls=tls,
    )
    try:
        yield conn
    finally:
        conn.close()


def get_primary_key_columns(conn: psycopg.Connection, schema: str, table_names: list[str]) -> dict[str, list[str]]:
    """Return ordered PK columns per table: {table_name: [col, ...]}.

    Uses pg_catalog rather than information_schema because information_schema views
    are ACL-filtered — a user with only SELECT grants may not see PK constraint rows
    depending on PostgreSQL version, which would silently hide `supports_cdc=True`
    for their tables and make CDC look unavailable in the source wizard.
    """
    if not table_names:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.relname AS table_name,
                   a.attname AS column_name,
                   array_position(i.indkey, a.attnum) AS ord
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
            WHERE i.indisprimary
              AND n.nspname = %s
              AND c.relname = ANY(%s)
            ORDER BY c.relname, array_position(i.indkey, a.attnum)
            """,
            (schema, table_names),
        )
        result: dict[str, list[str]] = {}
        for row in cur:
            result.setdefault(row[0], []).append(row[1])
    return result


def get_enforced_unique_keys(
    conn: psycopg.Connection, schema: str, table_names: list[str]
) -> dict[str, list[frozenset[str]]]:
    """Column sets of each table's unique indexes that Postgres enforces on every row as it is written.

    A deferrable constraint is checked only at the end of the statement or transaction, a partial index
    leaves the rows outside its predicate free, and an expression index constrains no plain column. A
    nullable key column lets any number of rows hold NULL there. Those are left out, so a set returned
    here can never be held by two rows at once.
    """
    if not table_names:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.relname, array_agg(a.attname::text)
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a
              ON a.attrelid = c.oid AND a.attnum = ANY((i.indkey::int2[])[0:i.indnkeyatts - 1])
            WHERE i.indisunique
              AND i.indimmediate
              AND i.indisvalid
              AND i.indpred IS NULL
              AND i.indexprs IS NULL
              AND n.nspname = %s
              AND c.relname = ANY(%s)
            GROUP BY c.relname, i.indexrelid
            HAVING bool_and(a.attnotnull)
            """,
            (schema, table_names),
        )
        keys: dict[str, list[frozenset[str]]] = {}
        for table, columns in cur:
            keys.setdefault(table, []).append(frozenset(columns))
    return keys


def get_leading_index_columns(
    conn: psycopg.Connection, schema: str, table_names: list[str]
) -> dict[str, set[str]] | None:
    """Return the set of columns that are the leading column of any index per table.

    Used to surface a UI warning when a user picks an incremental field that isn't
    indexed — those would force a full scan on every sync. Includes the primary key
    (since PKs back an implicit index in Postgres). Excludes:

    - `indkey[0] = 0`: the leading index entry is an expression (e.g. a functional
      index on `lower(email)`), not a plain column — we can't tell whether it
      accelerates `WHERE col >= …` so don't claim it does.
    - `indisvalid = false`: the index isn't usable by the planner (failed
      `CREATE INDEX CONCURRENTLY`, in-progress build) and won't accelerate any
      query.
    - `indpred IS NOT NULL`: partial indexes only accelerate queries whose
      predicate the planner can prove implies the index predicate. Most partial
      indexes in practice (`WHERE deleted_at IS NULL` and similar) don't apply
      to the incremental sync's `WHERE col >= last_max`, so flagging the
      leading column as indexed would suppress a warning the user genuinely
      needs.

    Returns None when discovery fails (e.g. permission issues on system catalogs)
    so the caller can default to no warning rather than blowing away other
    discovery results.
    """
    if not table_names:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.relname AS table_name,
                       a.attname AS column_name
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = i.indkey[0]
                WHERE i.indkey[0] <> 0
                  AND i.indisvalid
                  AND i.indpred IS NULL
                  AND n.nspname = %s
                  AND c.relname = ANY(%s)
                """,
                (schema, table_names),
            )
            result: dict[str, set[str]] = {}
            for row in cur:
                result.setdefault(row[0], set()).add(row[1])
        return result
    except Exception as e:
        structlog.get_logger().warning("Failed to detect leading index columns for Postgres schemas", exc_info=e)
        return None


def _normalize_function_names(function_names: list[Any]) -> list[str]:
    return sorted(
        {
            function_name.lower()
            for function_name in function_names
            if isinstance(function_name, str) and IDENTIFIER_FUNCTION_NAME_RE.fullmatch(function_name)
        }
    )


def filter_postgres_incremental_fields(
    columns: list[tuple[str, str, bool]],
) -> list[tuple[str, IncrementalFieldType, bool]]:
    results: list[tuple[str, IncrementalFieldType, bool]] = []
    for column_name, type, nullable in columns:
        type = type.lower()
        if type.startswith("timestamp"):
            results.append((column_name, IncrementalFieldType.Timestamp, nullable))
        elif type == "date":
            results.append((column_name, IncrementalFieldType.Date, nullable))
        elif type == "integer" or type == "smallint" or type == "bigint":
            results.append((column_name, IncrementalFieldType.Integer, nullable))

    return results


def _normalize_selected_schema(schema: str | None) -> str | None:
    if not isinstance(schema, str):
        return None

    normalized = schema.strip()
    return normalized or None


def _get_display_table_name(schema_name: str, table_name: str, *, qualify_with_schema: bool) -> str:
    return f"{schema_name}.{table_name}" if qualify_with_schema else table_name


def _build_named_value_placeholders(prefix: str, values: list[str]) -> tuple[str, dict[str, str]]:
    placeholders: list[str] = []
    params: dict[str, str] = {}

    for index, value in enumerate(values):
        key = f"{prefix}_{index}"
        placeholders.append(f"%({key})s")
        params[key] = value

    return ", ".join(placeholders), params


def _get_discovered_tables(
    cursor: psycopg.Cursor, schema: str | None, names: list[str] | None = None
) -> tuple[dict[str, tuple[str | None, str, str]], bool]:
    selected_schema = _normalize_selected_schema(schema)
    qualify_with_schema = selected_schema is None
    is_duckdb = _is_duckdb_connection(cursor)

    if is_duckdb:
        cursor.execute("SELECT current_database()")
        row = cursor.fetchone()
        current_database = str(row[0]) if row and row[0] is not None else None

        if selected_schema is not None:
            cursor.execute(
                """
                SELECT table_catalog, table_schema, table_name
                FROM information_schema.tables
                WHERE table_catalog = %(current_database)s
                  AND table_schema = %(schema)s
                ORDER BY table_schema, table_name
                """,
                {"current_database": current_database, "schema": selected_schema},
            )
        else:
            system_schema_placeholders, system_schema_params = _build_named_value_placeholders(
                "system_schema", SYSTEM_POSTGRES_SCHEMAS
            )
            cursor.execute(
                f"""
                SELECT table_catalog, table_schema, table_name
                FROM information_schema.tables
                WHERE table_catalog = %(current_database)s
                  AND table_schema NOT IN ({system_schema_placeholders})
                ORDER BY table_schema, table_name
                """,
                {"current_database": current_database, **system_schema_params},
            )

        discovered_rows = cursor.fetchall()
        all_tables = {
            _get_display_table_name(schema_name, table_name, qualify_with_schema=qualify_with_schema): (
                table_catalog,
                schema_name,
                table_name,
            )
            for table_catalog, schema_name, table_name in discovered_rows
        }
    else:
        # pg_class covers all syncable relkinds: r/p (tables), v/m (views), f (foreign).
        if selected_schema is not None:
            cursor.execute(
                """
                SELECT n.nspname AS schema_name, c.relname AS table_name
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND n.nspname = %(schema)s
                ORDER BY n.nspname, c.relname
                """,
                {"schema": selected_schema},
            )
        else:
            system_schema_placeholders, system_schema_params = _build_named_value_placeholders(
                "system_schema", SYSTEM_POSTGRES_SCHEMAS
            )
            cursor.execute(
                f"""
                SELECT n.nspname AS schema_name, c.relname AS table_name
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND n.nspname NOT IN ({system_schema_placeholders})
                  AND n.nspname NOT LIKE 'pg_temp_%%'
                  AND n.nspname NOT LIKE 'pg_toast_temp_%%'
                ORDER BY n.nspname, c.relname
                """,
                system_schema_params,
            )

        discovered_rows = cursor.fetchall()
        all_tables = {
            _get_display_table_name(schema_name, table_name, qualify_with_schema=qualify_with_schema): (
                None,
                schema_name,
                table_name,
            )
            for schema_name, table_name in discovered_rows
        }

    if names is None:
        return all_tables, qualify_with_schema

    # Match qualified (`schema.table`) and bare `table` names — keys may differ after multi-schema migration.
    filtered: dict[str, tuple[str | None, str, str]] = {}
    for name in names:
        if name in all_tables:
            filtered[name] = all_tables[name]
        elif "." in name:
            _, _, unqualified = name.partition(".")
            if unqualified in all_tables:
                filtered[name] = all_tables[unqualified]
    return filtered, qualify_with_schema


def _row_counts_from_conn(
    connection: psycopg.Connection,
    schema: str | None,
    names: list[str] | None,
) -> dict[str, int]:
    if _normalize_selected_schema(schema) is None and not names:
        return {}
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("SET LOCAL statement_timeout = {timeout}").format(
                    timeout=sql.Literal(1000 * 30)  # 30 secs
                )
            )
            discovered_tables, _qualify_with_schema = _get_discovered_tables(cursor, schema, names)
            if not discovered_tables:
                return {}

            counts = [
                sql.SQL("SELECT {table_name} AS table_name, COUNT(*) AS row_count FROM {schema}.{table}").format(
                    table_name=sql.Literal(display_name),
                    schema=sql.Identifier(schema_name),
                    table=sql.Identifier(table_name),
                )
                for display_name, (_source_catalog, schema_name, table_name) in discovered_tables.items()
            ]

            union_counts = sql.SQL(" UNION ALL ").join(counts)
            cursor.execute(union_counts)
            row_count_result = cursor.fetchall()
            return {row[0]: row[1] for row in row_count_result}
    except:
        return {}


def _is_unsupported_function_error(error: Exception, function_name: str) -> bool:
    """True when `error` says the database doesn't implement `function_name`.

    Real Postgres raises `UndefinedFunction` (SQLSTATE 42883), but Postgres-wire-compatible engines
    (DuckDB/Flight-SQL-backed proxies, etc.) accept the connection yet lack Postgres-only catalog
    functions like `row_security_active`, surfacing the failure as a generic error whose SQLSTATE we
    can't rely on. Match the function name plus a "missing function" signal in the message so callers
    can degrade quietly instead of alerting on an expected, already-handled shape.
    """
    if isinstance(error, psycopg.errors.UndefinedFunction):
        return True
    message = str(error).lower()
    if function_name.lower() not in message:
        return False
    return any(marker in message for marker in ("does not exist", "unknown function", "not found", "no function"))


def _is_unsupported_statement_timeout_error(error: Exception) -> bool:
    """True when the engine rejects setting `statement_timeout` as an unsupported feature.

    The best-effort `SET statement_timeout` guarding these metadata scans is a Postgres-only
    convenience. Some Postgres-wire-compatible engines (CrateDB, Materialize, and similar
    analytical/streaming proxies) accept the connection but expose a limited GUC set, raising
    `FeatureNotSupported` — `setting configuration parameter "statement_timeout" not supported`.
    That's an expected engine limitation, not a bug, so callers degrade quietly rather than
    flooding error tracking (mirrors `_is_unsupported_function_error`). A genuine timeout
    cancellation reads `canceling statement due to statement timeout`, so it can't match here.
    """
    message = str(error).lower()
    return "statement_timeout" in message and "not supported" in message


def _is_statement_timeout_error(error: BaseException) -> bool:
    """True when the guarding `SET LOCAL statement_timeout` on a best-effort catalog scan fires.

    Distinct from `_is_unsupported_statement_timeout_error`, which recognises an engine
    rejecting the `SET` itself. This recognises the `SET` succeeding and the guarded query
    running long enough to hit it — the guard doing exactly what it's there for, on the same
    best-effort metadata scan `_xmin_capable_tables_from_conn` already degrades quietly for.
    """
    return (
        isinstance(error, psycopg.errors.QueryCanceled)
        and "statement timeout" in " ".join(str(arg) for arg in error.args).lower()
    )


def _is_pooler_login_cooldown_error(error: BaseException) -> bool:
    """True when a connection pooler (PgBouncer and similar) is in its `server_login_retry`
    cooldown after a backend login attempt failed.

    The cooldown clears on its own once the pooler's next scheduled retry succeeds, so it's the
    same "expected, not a bug" shape the other exclusions here degrade quietly for. Matched on
    message rather than exception type: a Postgres-wire-compatible engine backed by DuckDB's
    `postgres_query()` table function (e.g. DuckLake's duckgres bridge) can wrap the underlying
    connection failure in an unrelated exception class (observed as
    `SyntaxErrorOrAccessRuleViolation`), so the type-based checks above (`_is_connection_dropped_error`
    et al.) don't catch it here.
    """
    message = str(error).lower()
    return "server login has been failing" in message and "server_login_retry" in message


def _is_failed_transaction_error(error: BaseException) -> bool:
    """True when `error` says the current transaction is already aborted and needs a rollback.

    Real Postgres raises `InFailedSqlTransaction` (SQLSTATE 25P02) for this. A Postgres-wire-
    compatible engine can surface the same downstream-aborted-transaction symptom through a
    generic error class instead — observed as `InternalError` with "TransactionContext Error:
    Current transaction is aborted (please ROLLBACK)" — so match on message too, mirroring
    `_is_pooler_login_cooldown_error`.
    """
    if isinstance(error, psycopg.errors.InFailedSqlTransaction):
        return True
    return "transaction is aborted" in str(error).lower()


def _is_connection_busy_error(connection: psycopg.Connection, error: BaseException) -> bool:
    """True when the shared connection still runs an earlier command, so ours can't be sent.

    An earlier best-effort probe on the same connection (PK or index discovery) can be interrupted
    mid-query and leave libpq busy. Our next statement then fails client-side with
    `OperationalError: another command is already in progress` as a downstream symptom.
    """
    if "another command is already in progress" in str(error).lower():
        return True
    pgconn = getattr(connection, "pgconn", None)
    return getattr(pgconn, "transaction_status", None) == psycopg.pq.TransactionStatus.ACTIVE


def _is_activity_cancelled(error: BaseException) -> bool:
    """True when `error` is Temporal cancelling the activity, not a genuine query failure.

    Temporal can inject a `temporalio.exceptions.CancelledError` (an `Exception` subclass) into
    whatever statement is running when the activity is cancelled or hits its
    `start_to_close_timeout` — here, typically the catalog query inside a best-effort metadata
    probe. Match on the type name rather than importing temporalio into this module, mirroring
    `sync_lock._is_cancellation`.
    """
    return type(error).__name__ == "CancelledError"


def _rls_active_from_conn(
    connection: psycopg.Connection,
    schema: str | None,
    names: list[str] | None,
) -> dict[str, bool]:
    """Per-table map of whether row-level security is active for the connecting role.

    Runs even with no schema/names selected: `row_security_active` is a cheap catalog lookup, so
    there's no cost reason to skip it on the full-table-list view — and that view (the source setup
    picker) is exactly where the warning needs to show.

    One set-based catalog query rather than a per-table function call, so an odd relation (a view, a
    foreign table, one dropped mid-discovery) is simply absent from the result instead of erroring
    the whole batch and dropping every table's warning. Returns only the tables it could resolve;
    callers treat a missing key as "no warning".
    """
    try:
        with connection.cursor() as cursor:
            try:
                cursor.execute(
                    sql.SQL("SET LOCAL statement_timeout = {timeout}").format(
                        timeout=sql.Literal(1000 * 30)  # 30 secs
                    )
                )
            except psycopg.errors.FeatureNotSupported:
                # Some Postgres-wire-compatible engines (e.g. Aurora DSQL) don't implement setting
                # statement_timeout. This SET is only a best-effort guard against a runaway catalog
                # scan, so its rejection is an expected incompatibility — degrade quietly instead of
                # flooding error tracking. Scoped to this statement so an unrelated FeatureNotSupported
                # from the catalog queries below still reaches the capture path.
                return {}
            discovered_tables, _qualify_with_schema = _get_discovered_tables(cursor, schema, names)
            if not discovered_tables:
                return {}

            # (source schema, source table) -> the display name used as the schema key elsewhere.
            display_by_source = {
                (schema_name, table_name): display_name
                for display_name, (_source_catalog, schema_name, table_name) in discovered_tables.items()
            }
            wanted = sql.SQL(", ").join(
                sql.SQL("({}, {})").format(sql.Literal(schema_name), sql.Literal(table_name))
                for schema_name, table_name in display_by_source
            )
            # relkind r/p only: RLS is meaningless on views/foreign tables, and row_security_active
            # is never called on them so a discovered view can't error the query.
            query = sql.SQL("""
                SELECT n.nspname, c.relname, row_security_active(c.oid)
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN (VALUES {wanted}) AS want(schema_name, table_name)
                    ON n.nspname::text = want.schema_name AND c.relname::text = want.table_name
                WHERE c.relkind IN ('r', 'p')
            """).format(wanted=wanted)

            cursor.execute(query)
            result: dict[str, bool] = {}
            for nspname, relname, rls_active in cursor.fetchall():
                display_name = display_by_source.get((nspname, relname))
                if display_name is not None:
                    result[display_name] = bool(rls_active)
            return result
    except Exception as e:
        # This runs on a connection shared with earlier best-effort metadata lookups (PK + index
        # discovery). When one of those fails on a non-Postgres engine — e.g. a Redshift-incompatible
        # `pg_catalog` query — its exception is caught upstream but the connection's transaction is
        # left in `INERROR`, so our first statement here fails with `InFailedSqlTransaction` purely as
        # a downstream symptom. A harsher variant of the same thing: an earlier probe (or a transient
        # drop — SSH-tunnel hiccup, idle cull, failover) leaves the shared connection closed/broken,
        # so our `cursor()` call surfaces as `OperationalError: the connection is closed`. Both are
        # already-handled downstream symptoms, not bugs in this lookup, so don't re-capture them
        # (mirrors `_get_partition_settings` and the caller's own connection-level handler).
        #
        # Postgres-wire-compatible engines (DuckDB/Flight-SQL proxies, etc.) accept our connection
        # but don't implement `row_security_active`. RLS is a Postgres-only concept there, so a
        # missing-function error is an expected "no RLS" answer, not a bug — degrade quietly rather
        # than flooding error tracking. A genuine statement timeout is the same kind of expected
        # outcome: this lookup is best-effort like the PK/xmin/index lookups it runs alongside, and
        # they all run under the same 30s SET LOCAL guard against a runaway catalog scan — hitting
        # it is the guard working, not new information about a bug here (mirrors
        # `_xmin_capable_tables_from_conn`, which already degrades quietly for it). A pooler
        # login-retry cooldown (e.g. a duckgres-backed source's own metadata store momentarily
        # can't log in) is the same self-healing shape — see `_is_pooler_login_cooldown_error`.
        # Temporal cancelling the activity mid-probe (user cancelled the sync, or the activity hit
        # its `start_to_close_timeout`) is the same shape too: the sync is ending regardless of
        # what this best-effort lookup returns, so there's nothing to fix here.
        # A hot-standby recovery conflict (`_is_recovery_conflict_error`) cancelling this catalog
        # query is the same transient condition `get_rows` already retries on the main read path —
        # this lookup just has no retry loop of its own, so degrade quietly instead of capturing it.
        # An earlier probe interrupted mid-query can leave the shared connection busy, which is
        # the same downstream-symptom shape (`_is_connection_busy_error`).
        # Still capture genuinely unexpected failures.
        if (
            not connection.closed
            and not connection.broken
            and not _is_failed_transaction_error(e)
            and not _is_unsupported_function_error(e, "row_security_active")
            and not _is_unsupported_statement_timeout_error(e)
            and not _is_statement_timeout_error(e)
            and not _is_pooler_login_cooldown_error(e)
            and not _is_activity_cancelled(e)
            and not _is_recovery_conflict_error(e)
            and not _is_connection_busy_error(connection, e)
        ):
            capture_exception(e)
        return {}


def _xmin_capable_tables_from_conn(
    connection: psycopg.Connection,
    schema: str | None,
    names: list[str] | None,
) -> set[str]:
    """Display names of relations that can support an xmin sync.

    xmin needs a physical heap tuple (`relkind` `r`/`m` — ordinary tables and materialized views)
    and PG13+ (for `pg_snapshot_xmin`/`xid8`). Partitioned parents (`p`), plain views (`v`) and
    foreign tables (`f`) are excluded: the parent has no tuples of its own and a single global
    ceiling can't span its children's independent xid spaces.
    """
    try:
        if connection.info.server_version < XMIN_MIN_SERVER_VERSION:
            return set()
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("SET LOCAL statement_timeout = {timeout}").format(timeout=sql.Literal(1000 * 30))  # 30 secs
            )
            discovered_tables, _qualify_with_schema = _get_discovered_tables(cursor, schema, names)
            if not discovered_tables:
                return set()

            display_by_source = {
                (schema_name, table_name): display_name
                for display_name, (_source_catalog, schema_name, table_name) in discovered_tables.items()
            }
            wanted = sql.SQL(", ").join(
                sql.SQL("({}, {})").format(sql.Literal(schema_name), sql.Literal(table_name))
                for schema_name, table_name in display_by_source
            )
            query = sql.SQL("""
                SELECT n.nspname, c.relname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN (VALUES {wanted}) AS want(schema_name, table_name)
                    ON n.nspname::text = want.schema_name AND c.relname::text = want.table_name
                WHERE c.relkind IN ('r', 'm')
            """).format(wanted=wanted)

            cursor.execute(query)
            capable: set[str] = set()
            for nspname, relname in cursor.fetchall():
                display_name = display_by_source.get((nspname, relname))
                if display_name is not None:
                    capable.add(display_name)
            return capable
    except Exception as e:
        # Best-effort like the PK/RLS/index lookups it runs alongside: losing the `supports_xmin`
        # hint just hides the option for this listing. A non-Postgres engine may lack `relkind`
        # semantics entirely, so degrade quietly.
        if (
            not connection.closed
            and not connection.broken
            and not _is_failed_transaction_error(e)
            and not _is_unsupported_statement_timeout_error(e)
        ):
            structlog.get_logger().warning("Failed to detect xmin-capable tables for Postgres schemas", exc_info=e)
        return set()


def get_postgres_row_count(
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    schema: str | None,
    require_ssl: bool = False,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
    names: list[str] | None = None,
) -> dict[str, int]:
    if _normalize_selected_schema(schema) is None and not names:
        return {}
    try:
        with pg_connection(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            require_ssl=require_ssl,
            team_id=team_id,
            tls=tls,
        ) as connection:
            return _row_counts_from_conn(connection, schema, names)
    except:
        return {}


def _schemas_from_conn(
    connection: psycopg.Connection,
    schema: str | None,
    names: list[str] | None,
) -> dict[str, PostgresDiscoveredSchema]:
    """Discover columns for tables on the given pre-opened connection."""
    with connection.cursor() as cursor:
        # Raise statement_timeout for the catalog scan below. Some hosted/pooled Postgres set a
        # short role/server default that cancels the `information_schema.columns` query
        # (QueryCanceled) on large schemas before discovery finishes — the read path guards its own
        # metadata query the same way in `_get_table`. Best-effort: engines without statement_timeout
        # (e.g. DuckDB) reject the SET, so clear the aborted transaction and fall back to the default.
        try:
            cursor.execute(
                sql.SQL("SET statement_timeout = {timeout}").format(timeout=sql.Literal(METADATA_STATEMENT_TIMEOUT_MS))
            )
        except psycopg.Error as e:
            # A dropped or connection-limit-refused upstream fails on this first query too — a pooler
            # surfacing "remaining connection slots are reserved ..." on the first statement. Rolling
            # that back raises a misleading "the connection is lost" that buries the real cause, so
            # re-raise the true error and let the discovery retry recover on a fresh connection. A
            # live engine that merely rejects the SET (e.g. DuckDB) is not a drop/limit: clear the
            # aborted transaction and fall back to the default timeout.
            if _is_connection_dropped_error(e) or _is_connection_limit_error(e):
                raise
            connection.rollback()

        discovered_tables, _qualify_with_schema = _get_discovered_tables(cursor, schema, names)
        if not discovered_tables:
            return {}

        source_schemas = sorted(
            {schema_name for _table_catalog, schema_name, _table_name in discovered_tables.values()}
        )
        schema_placeholders, schema_params = _build_named_value_placeholders("schema", source_schemas)

        try:
            cursor.execute(
                f"""
                SELECT * FROM (
                    SELECT
                        table_schema,
                        table_name,
                        column_name,
                        data_type,
                        is_nullable,
                        ordinal_position
                    FROM information_schema.columns
                    WHERE table_schema IN ({schema_placeholders})
                    UNION ALL
                    SELECT
                        n.nspname AS table_schema,
                        c.relname AS table_name,
                        a.attname AS column_name,
                        pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                        CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END AS is_nullable,
                        a.attnum AS ordinal_position
                    FROM pg_class c
                    JOIN pg_namespace n ON c.relnamespace = n.oid
                    JOIN pg_attribute a ON a.attrelid = c.oid
                    WHERE c.relkind = 'm'
                      AND n.nspname IN ({schema_placeholders})
                      AND a.attnum > 0
                      AND NOT a.attisdropped
                ) t
                ORDER BY table_schema ASC, table_name ASC, ordinal_position ASC
                """,
                schema_params,
            )
            result = cursor.fetchall()
        except psycopg.errors.QueryCanceled as e:
            # QueryCanceled also covers a hot-standby recovery conflict mid-scan ("conflict with
            # recovery"), which `get_schemas`'s outer `_retry_on_connection_dropped` already retries
            # via `_is_recovery_conflict_error` — that one is transient and must keep propagating
            # unconverted. Only a genuine statement_timeout means the catalog is too big to enumerate
            # in time, where retrying re-runs the same futile scan against the same schema.
            if "statement timeout" not in " ".join(str(arg) for arg in e.args).lower():
                raise
            raise _schema_discovery_timeout_error() from e

        columns_by_table: dict[str, list[tuple[str, str, bool]]] = collections.defaultdict(list)
        discovered_pairs_by_schema_and_table = {
            (schema_name, table_name): display_name
            for display_name, (_source_catalog, schema_name, table_name) in discovered_tables.items()
        }
        for table_schema, table_name, column_name, data_type, is_nullable, _ordinal_position in result:
            display_name = discovered_pairs_by_schema_and_table.get((table_schema, table_name))
            if display_name is None:
                continue

            columns_by_table[display_name].append((column_name, data_type, is_nullable == "YES"))

        return {
            display_name: PostgresDiscoveredSchema(
                source_catalog=source_catalog,
                source_schema=schema_name,
                source_table_name=table_name,
                columns=columns_by_table.get(display_name, []),
            )
            for display_name, (source_catalog, schema_name, table_name) in discovered_tables.items()
        }


def get_schemas(
    host: str,
    database: str,
    user: str,
    password: str,
    schema: str | None,
    port: int,
    require_ssl: bool = False,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
    names: list[str] | None = None,
) -> dict[str, PostgresDiscoveredSchema]:
    """Get all tables from PostgreSQL source schemas to sync."""

    # Schema discovery opens a fresh connection on its own periodic cadence. A transient drop —
    # "server closed the connection unexpectedly" / an SSL EOF from a pooler, firewall, or
    # SSH-tunnel hiccup, or a Supavisor "DbHandler exited" (EDBHANDLEREXITED) mid-query — is the
    # same class the import read path already retries via `_connect_with_dropped_retry`.
    # Transaction-mode poolers (Supabase's Supavisor, PgBouncer) routinely accept the client
    # connection and only drop the upstream backend once the first query runs, so the drop can land
    # either on connect or on the first discovery query (e.g. `SELECT version()` in
    # `_is_duckdb_connection`). Retry the whole connect-and-discover cycle on a fresh connection so
    # the retry spans both — otherwise the blip fails the discovery activity and surfaces as
    # captured error-tracking noise even though the next attempt would succeed. Connection-limit
    # refusals ("remaining connection slots are reserved", "sorry, too many clients already") are
    # retried the same way — the customer's database is momentarily out of slots and frees one as
    # connections close. A hot-standby recovery conflict ("canceling statement due to conflict with
    # recovery") is retried too — the same transient condition the import read path already recovers
    # from mid-stream — since discovery can run against a read replica just like the row-copy path.
    # Permanent errors (auth failures, SSL-required) re-raise immediately because
    # `_is_dropped_or_connection_limit` matches only these known-transient conditions.
    def _connect_and_discover() -> dict[str, PostgresDiscoveredSchema]:
        connection = _connect_to_postgres(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            require_ssl=require_ssl,
            team_id=team_id,
            tls=tls,
        )
        try:
            return _schemas_from_conn(connection, schema, names)
        finally:
            connection.close()

    return _retry_on_connection_dropped(
        _connect_and_discover,
        structlog.get_logger(),
        max_attempts=_MAX_SETUP_CONNECTION_DROPPED_RETRIES,
        is_retryable=_is_dropped_or_connection_limit,
    )


def get_primary_keys_for_schemas(
    host: str,
    database: str,
    user: str,
    password: str,
    schema: str,
    port: int,
    table_names: list[str],
    require_ssl: bool = False,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
) -> dict[str, list[str] | None]:
    """Detect primary keys for all tables in a single query."""
    result: dict[str, list[str] | None] = dict.fromkeys(table_names)

    try:
        with pg_connection(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            require_ssl=require_ssl,
            team_id=team_id,
            tls=tls,
        ) as connection:
            pks = get_primary_key_columns(connection, schema, table_names)
            for table_name, pk_cols in pks.items():
                result[table_name] = pk_cols
    except Exception as e:
        structlog.get_logger().warning("Failed to detect primary keys for Postgres schemas", exc_info=e)

    return result


def _foreign_keys_from_conn(
    connection: psycopg.Connection,
    schema: str | None,
    names: list[str] | None,
) -> dict[str, list[tuple[str, str, str]]]:
    """Discover foreign keys on a pre-opened connection."""
    with connection.cursor() as cursor:
        discovered_tables, qualify_with_schema = _get_discovered_tables(cursor, schema, names)
        if not discovered_tables:
            return {}

        source_schemas = sorted(
            {schema_name for _table_catalog, schema_name, _table_name in discovered_tables.values()}
        )
        schema_placeholders, schema_params = _build_named_value_placeholders("schema", source_schemas)

        cursor.execute(
            f"""
            SELECT
                tc.table_schema AS source_schema_name,
                tc.table_name AS table_name,
                kcu.column_name AS column_name,
                ccu.table_schema AS target_schema_name,
                ccu.table_name AS target_table_name,
                ccu.column_name AS target_column_name
            FROM information_schema.table_constraints AS tc
            JOIN information_schema.key_column_usage AS kcu
                ON tc.constraint_name = kcu.constraint_name
                AND tc.constraint_schema = kcu.constraint_schema
                AND tc.table_schema = kcu.table_schema
            JOIN information_schema.constraint_column_usage AS ccu
                ON ccu.constraint_name = tc.constraint_name
                AND ccu.constraint_schema = tc.constraint_schema
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND tc.table_schema IN ({schema_placeholders})
            ORDER BY tc.table_schema, tc.table_name, kcu.ordinal_position
            """,
            schema_params,
        )
        result = cursor.fetchall()

        foreign_keys_by_table: dict[str, list[tuple[str, str, str]]] = collections.defaultdict(list)
        discovered_pairs_by_schema_and_table = {
            (schema_name, table_name): display_name
            for display_name, (_source_catalog, schema_name, table_name) in discovered_tables.items()
        }
        for (
            source_schema_name,
            table_name,
            column_name,
            target_schema_name,
            target_table_name,
            target_column_name,
        ) in result:
            display_name = discovered_pairs_by_schema_and_table.get((source_schema_name, table_name))
            if display_name is None:
                continue

            target_display_name = _get_display_table_name(
                target_schema_name,
                target_table_name,
                qualify_with_schema=qualify_with_schema or target_schema_name != source_schema_name,
            )
            foreign_keys_by_table[display_name].append((column_name, target_display_name, target_column_name))

        return foreign_keys_by_table


def get_foreign_keys(
    host: str,
    database: str,
    user: str,
    password: str,
    schema: str | None,
    port: int,
    require_ssl: bool = False,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
    names: list[str] | None = None,
) -> dict[str, list[tuple[str, str, str]]]:
    """Get foreign keys for tables in the selected PostgreSQL schema."""
    with pg_connection(
        host=host,
        port=port,
        database=database,
        user=user,
        password=password,
        require_ssl=require_ssl,
        team_id=team_id,
        tls=tls,
    ) as connection:
        return _foreign_keys_from_conn(connection, schema, names)


def _get_connection_functions(cursor: psycopg.Cursor, query: str) -> list[str]:
    try:
        cursor.execute(query)
        functions = _normalize_function_names([row[0] for row in cursor.fetchall()])
        return [fn for fn in functions if not is_dangerous_table_function(fn)]
    except Exception as error:
        # Even a failed SELECT aborts PostgreSQL's transaction; reset it before the next catalog query.
        cursor.connection.rollback()
        capture_exception(error)
        return []


def get_connection_metadata(
    host: str,
    database: str,
    user: str,
    password: str,
    port: int,
    require_ssl: bool = False,
    team_id: int | None = None,
    tls: TLSOptions | None = None,
) -> dict[str, Any]:
    with pg_connection(
        host=host,
        port=port,
        database=database,
        user=user,
        password=password,
        require_ssl=require_ssl,
        team_id=team_id,
        tls=tls,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), version()")
            row = cursor.fetchone()
            current_database = str(row[0]) if row and row[0] is not None else database
            version = str(row[1]) if row and row[1] is not None else ""
            is_duckdb = "duckdb" in version.lower() or "duckgres" in version.lower()

            function_source = "duckdb_functions" if is_duckdb else "pg_proc"
            metadata: dict[str, Any] = {
                "database": current_database,
                "version": version,
                "engine": "duckdb" if is_duckdb else "postgres",
                "function_source": function_source,
            }
            if is_duckdb:
                available_functions = _get_connection_functions(
                    cursor, "SELECT DISTINCT function_name FROM duckdb_functions()"
                )
                available_table_functions = _get_connection_functions(
                    cursor, "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_type = 'table'"
                )
            else:
                available_functions = _get_connection_functions(
                    cursor, "SELECT DISTINCT proname FROM pg_proc WHERE pg_function_is_visible(oid)"
                )
                # prokind='f' excludes aggregates/windows/procedures; proretset=true selects set-returning fns,
                # which is how Postgres exposes table functions in pg_proc.
                available_table_functions = _get_connection_functions(
                    cursor,
                    "SELECT DISTINCT proname FROM pg_proc "
                    "WHERE pg_function_is_visible(oid) AND proretset = true AND prokind = 'f'",
                )
                try:
                    cursor.execute(
                        "SELECT n.nspname FROM pg_extension e "
                        "JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pgcrypto'"
                    )
                    extension = cursor.fetchone()
                    metadata["pgcrypto_schema"] = extension[0] if extension else None
                except Exception as error:
                    capture_exception(error)

            return {
                **metadata,
                "available_functions": available_functions,
                "available_table_functions": available_table_functions,
            }


class JsonAsStringLoader(Loader):
    def load(self, data):
        if data is None:
            return None
        return bytes(data).decode("utf-8")


class RangeAsStringLoader(Loader):
    """Load PostgreSQL range types as their string representation.

    We currently do not support range types. So, for now, the best we can do is
    convert them to `str`. For example, instead of loading a
    `psycopg.types.range.Range(4, 5, '[)')`, we will load `str` "[4,5)".

    Keep in mind that a single range can have multiple possible string
    representations. For example, `psycopg.types.range.Range(4, 5, '[]')` could
    be represented as "[4,5]" or "[4,6)". We let `psycopg` figure which string
    representation to use (from testing, it seems that the latter is preferred).
    """

    def load(self, data):
        if data is None:
            return None
        return bytes(data).decode("utf-8")


class NetworkAsStringLoader(Loader):
    """Load PostgreSQL inet/cidr values as their string representation.

    psycopg's default loaders convert these to `ipaddress.IPv4Address`/`IPv4Network`
    (and IPv6 counterparts) objects. `PostgreSQLColumn.to_arrow_field` maps `inet`/`cidr`
    to `pa.string()` via the default case, so pyarrow rejects those objects with
    "Expected bytes, got a '...' object" when building the column array.
    """

    def load(self, data):
        if data is None:
            return None
        return bytes(data).decode("utf-8")


class LenientTextLoader(Loader):
    """Load PostgreSQL text values, replacing bytes that are not valid UTF-8.

    Postgres does not re-validate stored text on output, so a `SQL_ASCII` database or an
    extension that writes raw bytes into a `text` column (e.g. Supabase's `pg_net` storing
    binary HTTP response bodies) can send invalid UTF-8. psycopg's default loader decodes
    strictly, so one such value fails the whole sync with `UnicodeDecodeError`.

    Decodes with the negotiated client encoding, because a pooler that rejects the startup
    `options` leaves the connection on the server's own encoding (e.g. LATIN1). `SQL_ASCII`
    decodes as UTF-8, because psycopg would return `bytes` for it, which Arrow cannot store
    in a string column.
    """

    def __init__(self, oid: int, context: AdaptContext | None = None):
        super().__init__(oid, context)
        encoding = self.connection.info.encoding if self.connection else "utf-8"
        self._encoding = "utf-8" if encoding == "ascii" else encoding

    def load(self, data):
        if data is None:
            return None
        return bytes(data).decode(self._encoding, "replace")


class SafeDateLoader(Loader):
    """Load PostgreSQL dates, handling edge cases beyond Python's date range.

    PostgreSQL can store dates beyond Python's datetime.date limits (year 1 to
    year 9999). This includes 'infinity', '-infinity', and dates in years > 9999,
    which we clamp to Python's date limits rather than raising an error.

    Some Postgres-compatible engines (duckdb/duckgres) render a `date` in text
    mode with a trailing time component ("2022-04-01 00:00:00" or ISO "…T…") — we
    strip it before parsing. A value we genuinely cannot parse raises rather than
    being clamped: silently mapping it onto date.max fabricates a real-looking
    9999-12-31 and corrupts the whole column, which is far worse than a loud sync
    failure.
    """

    def load(self, data) -> date | None:
        if data is None:
            return None

        s = bytes(data).decode("utf-8").strip()

        if s in ("infinity", "-infinity"):
            return date.max if s == "infinity" else date.min

        # Handle negative years (BC dates)
        if s.startswith("-") or "bc" in s.lower():
            return date.min

        # Keep only the date portion — duckdb/duckgres may append a time or ISO "T".
        date_part = s.replace("T", " ").split(" ", 1)[0]

        try:
            year, month, day = (int(part) for part in date_part.split("-"))
        except ValueError as e:
            raise ValueError(f"Unparseable PostgreSQL date value: {s!r}") from e

        if year > 9999:
            return date.max
        if year < 1:
            return date.min

        return date(year, month, day)


def _clamp_out_of_range_timestamp(data, *, tzinfo: timezone | None) -> datetime:
    """Map a Postgres timestamp value outside Python's datetime range onto datetime.min/max.

    PostgreSQL timestamps span years 4713 BC to 294276 AD and include 'infinity'/'-infinity',
    far wider than Python's datetime (year 1 to 9999). We pick the boundary by sign so values
    'before year 1' (BC dates, '-infinity', negative years) clamp low and everything else
    clamps high. `tzinfo` keeps the result aware/naive to match the column's Arrow type.
    """
    s = bytes(data).decode("utf-8", "replace").strip().lower()
    if s == "-infinity" or s.startswith("-") or "bc" in s:
        return datetime.min.replace(tzinfo=tzinfo)
    return datetime.max.replace(tzinfo=tzinfo)


class SafeTimestampLoader(TimestampLoader):
    """Load PostgreSQL timestamps, handling values beyond Python's datetime range.

    psycopg's default loader raises `DataError` on timestamps outside Python's datetime
    range (years > 9999, 'infinity'/'-infinity'), which aborts the whole table sync. We
    defer to the default loader for in-range values and clamp the rest, mirroring
    `SafeDateLoader`. `timestamp` columns map to a naive Arrow type, so the clamp stays naive.
    """

    # psycopg short-circuits SQL NULL before the loader, so `data` is never None in practice;
    # the guard mirrors SafeDateLoader's defensive parity, hence the widened return + override ignore.
    def load(self, data) -> datetime | None:  # type: ignore[override]
        if data is None:
            return None
        try:
            return super().load(data)
        except psycopg.DataError:
            return _clamp_out_of_range_timestamp(data, tzinfo=None)


class SafeTimestamptzLoader(TimestamptzLoader):
    """`timestamptz` counterpart of `SafeTimestampLoader` (see its docstring).

    `timestamptz` columns map to a UTC-aware Arrow type, so the clamp is made tz-aware to
    avoid mixing naive and aware datetimes in the same Arrow column.
    """

    # See SafeTimestampLoader.load for why the override is widened/ignored.
    def load(self, data) -> datetime | None:  # type: ignore[override]
        if data is None:
            return None
        try:
            return super().load(data)
        except psycopg.DataError:
            return _clamp_out_of_range_timestamp(data, tzinfo=UTC)


def _clamp_pg_hour_24(data) -> bytes | None:
    """Clamp a Postgres '24:00:00' time/timetz value to the max Python time.

    PostgreSQL accepts '24:00:00' as the maximum value for the `time` and
    `timetz` types (end-of-day midnight), but Python's datetime.time caps the
    hour at 23. The time portion of an hour-24 value is always exactly
    '24:00:00', so we return an equivalent buffer with the time clamped to the
    maximum representable value, preserving any timezone suffix. Returns None
    for any value that is not an hour-24 time, so callers re-raise as usual.
    """
    s = bytes(data).decode("utf-8")
    if not s.startswith("24:"):
        return None
    rest = s[len("24:00:00") :]
    tz_suffix = ""
    for i, ch in enumerate(rest):
        if ch in "+-":
            tz_suffix = rest[i:]
            break
    return ("23:59:59.999999" + tz_suffix).encode("utf-8")


def _load_time_clamping_hour_24(super_load: Callable[[Any], datetime_time], data) -> datetime_time:
    """Run psycopg's default time loader, clamping the '24:00:00' edge case.

    Mirrors SafeDateLoader's clamp-to-max behaviour: a Postgres end-of-day
    '24:00:00' (which Python's datetime.time cannot represent) is clamped to
    time.max, while every other value — and any genuine parse error — is
    delegated to psycopg's default loader.
    """
    try:
        return super_load(data)
    except psycopg.DataError:
        clamped = _clamp_pg_hour_24(data)
        if clamped is None:
            raise
        return super_load(clamped)


class SafeTimeLoader(TimeLoader):
    """Load PostgreSQL `time` values, clamping the '24:00:00' edge case."""

    def load(self, data) -> datetime_time:
        return _load_time_clamping_hour_24(super().load, data)


class SafeTimetzLoader(TimetzLoader):
    """Load PostgreSQL `timetz` values, clamping '24:00:00' while preserving the timezone offset."""

    def load(self, data) -> datetime_time:
        return _load_time_clamping_hour_24(super().load, data)


@dataclasses.dataclass(frozen=True)
class XminBounds:
    """Bounded xmin window captured once at sync start (see §2.2/§2.3 of the design).

    `lower`/`upper` are bare 32-bit xids compared against tuple `xmin`. `ceiling_xid8` is the
    full 64-bit `pg_snapshot_xmin` we persist as the durable, wraparound-safe cursor; `num_wraparound`
    is its epoch (high 32 bits). `wraparound_or_range` selects the single-wrap `>= lower OR < upper`
    predicate instead of the steady-state `>= lower AND < upper`.

    `full_scan` drops the window and reads every tuple. A backfill has to do that because tuple
    `xmin` carries no epoch: on a cluster past its first wraparound the rows written in earlier
    epochs keep 32-bit xids above the current epoch's remainder, so no `[0, ceiling)` window
    reaches them.
    """

    lower: int
    upper: int
    ceiling_xid8: int
    num_wraparound: int
    wraparound_or_range: bool
    full_scan: bool = False


def _capture_xmin_ceiling(
    cursor: psycopg.Cursor,
    stored_last_value: Optional[int],
    stored_num_wraparound: Optional[int],
    logger: FilteringBoundLogger,
) -> XminBounds:
    """Capture this run's xmin ceiling on the row-serving connection and derive the read window.

    The ceiling is `pg_snapshot_xmin(pg_current_snapshot())` — the lowest still-running xid — so
    every row with `xmin < ceiling` is committed as of the snapshot and in-flight transactions are
    excluded. Must run on the connection that serves rows (a replica's snapshot xmin lags the
    primary's), which is the autocommit setup cursor here.
    """
    server_version = cursor.connection.info.server_version
    if server_version < XMIN_MIN_SERVER_VERSION:
        raise XminUnsupportedError(
            f"xmin replication requires PostgreSQL 13 or newer (server reports {server_version}). "
            "Choose a different sync type for this table."
        )

    cursor.execute(sql.SQL("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint"))
    row = cursor.fetchone()
    if row is None or row[0] is None:
        raise XminUnsupportedError("Could not read the xmin snapshot ceiling from the source database.")
    ceiling_xid8 = int(row[0])
    ceiling_xid = ceiling_xid8 & 0xFFFFFFFF
    num_wraparound = ceiling_xid8 >> 32

    # First run (no stored cursor): read the whole table, with no xmin predicate. An
    # `xmin < ceiling` window silently drops most of the table on a wrapped cluster, because
    # `ceiling_xid` is only the low 32 bits of the ceiling while historical tuples keep raw xids
    # above it (since PG 9.4 freezing sets HEAP_XMIN_FROZEN in the infomask and leaves `xmin`
    # alone instead of rewriting it to FrozenTransactionId, so those xids stay large). The
    # ceiling is still captured here and persisted after the run, so rows committed during the
    # scan are re-read next run rather than skipped.
    if stored_last_value is None:
        return XminBounds(
            lower=0,
            upper=ceiling_xid,
            ceiling_xid8=ceiling_xid8,
            num_wraparound=num_wraparound,
            wraparound_or_range=False,
            full_scan=True,
        )

    delta = num_wraparound - (stored_num_wraparound or 0)
    if delta == 0:
        return XminBounds(
            lower=int(stored_last_value),
            upper=ceiling_xid,
            ceiling_xid8=ceiling_xid8,
            num_wraparound=num_wraparound,
            wraparound_or_range=False,
        )
    if delta == 1:
        # Single wrap: changed rows split into `>= old_lower OR < new_upper`.
        return XminBounds(
            lower=int(stored_last_value),
            upper=ceiling_xid,
            ceiling_xid8=ceiling_xid8,
            num_wraparound=num_wraparound,
            wraparound_or_range=True,
        )
    # delta >= 2 (or a negative epoch drift): too much churn to reconstruct safely, so re-read the
    # whole table like a backfill does.
    logger.warning(
        f"xmin epoch advanced by {delta} since the last sync (stored={stored_num_wraparound}, "
        f"current={num_wraparound}); forcing a full re-read."
    )
    return XminBounds(
        lower=0,
        upper=ceiling_xid,
        ceiling_xid8=ceiling_xid8,
        num_wraparound=num_wraparound,
        wraparound_or_range=False,
        full_scan=True,
    )


def build_incremental_condition(
    incremental_field: str,
    incremental_field_type: IncrementalFieldType,
    db_incremental_field_last_value: Any,
    *,
    upper_bound_inclusive: Optional[Any] = None,
) -> sql.Composed:
    """The `field <op> watermark` predicate every incremental read of a table shares.

    One builder so the streaming read, the row count and the has-new-rows probe cannot drift
    apart on the operator or on how a missing watermark is normalized. A probe whose predicate
    is narrower than the read's would report "nothing new" for rows the read would return.

    `>=` for Date comes from `incremental_type_to_operator`; a windowed read passes
    `upper_bound_inclusive` and keeps `>`, because consecutive windows reuse the previous
    window's high value as the next one's low and `>=` would re-fetch the boundary rows.
    """
    if incremental_field_type == IncrementalFieldType.XID:
        raise ValueError(XMIN_AS_INCREMENTAL_FIELD_ERROR)

    # A stored watermark of "" (a stale or corrupted sync_type_config value) must not become a
    # literal `''`: Postgres rejects casting it against a numeric/date column with "invalid input
    # syntax", so treat it the same as no watermark at all.
    if db_incremental_field_last_value is None or db_incremental_field_last_value == "":
        db_incremental_field_last_value = incremental_type_to_initial_value(incremental_field_type)

    operator = (
        sql.SQL(incremental_type_to_operator(incremental_field_type)) if upper_bound_inclusive is None else sql.SQL(">")
    )
    return sql.SQL("{incremental_field} {op} {last_value}").format(
        incremental_field=sql.Identifier(incremental_field),
        op=operator,
        last_value=sql.Literal(db_incremental_field_last_value),
    )


def _offset_paging_tiebreak(keys: list[str]) -> sql.Composed:
    """Trailing ORDER BY terms that make an offset-paged read totally ordered.

    `LIMIT/OFFSET` paging issues one statement per chunk, so every chunk re-evaluates the ORDER BY
    from scratch. Any order that leaves rows tied lets Postgres return the tied rows in a different
    sequence per chunk, and the pages then overlap and skip. A full-table scan has no ORDER BY at
    all, `xmin` repeats across every row one transaction wrote, and an incremental cursor repeats
    across rows sharing a timestamp, so each needs the primary key appended to break the ties.
    """
    return sql.SQL(", ").join(sql.SQL("{col} ASC").format(col=sql.Identifier(key)) for key in keys)


def _build_query(
    schema: str,
    table_name: str,
    should_use_incremental_field: bool,
    table_type: Literal["table", "view", "materialized_view"] | None,
    incremental_field: Optional[str],
    incremental_field_type: Optional[IncrementalFieldType],
    db_incremental_field_last_value: Optional[Any],
    add_sampling: Optional[bool] = False,
    *,
    sample_percent: Optional[float] = None,
    upper_bound_inclusive: Optional[Any] = None,
    enabled_columns: Optional[list[str]] = None,
    primary_keys: Optional[list[str]] = None,
    row_filters: Optional[list[ValidatedRowFilter]] = None,
    xmin_bounds: Optional[XminBounds] = None,
    offset_paging_keys: Optional[list[str]] = None,
) -> sql.Composed:
    projected = compute_projected_columns(enabled_columns, primary_keys, incremental_field)
    select_clause: sql.Composable = (
        sql.SQL("*") if projected is None else sql.SQL(", ").join(sql.Identifier(c) for c in projected)
    )
    # Row filters apply only to the real data path; sampling/row-count queries stay unfiltered
    # (an over-estimate is harmless).
    row_filter_conditions = render_psycopg_row_filter_conditions(row_filters or [])

    if xmin_bounds is not None:
        return _build_xmin_query(
            schema,
            table_name,
            select_clause,
            xmin_bounds,
            row_filter_conditions,
            add_sampling=bool(add_sampling),
            offset_paging_keys=offset_paging_keys,
        )

    if not should_use_incremental_field:
        if add_sampling:
            if table_type == "view":
                query = sql.SQL("SELECT {cols} FROM {table} WHERE random() < 0.01").format(
                    cols=select_clause, table=sql.Identifier(schema, table_name)
                )
            else:
                # A percentage sized to the table returns roughly the target row count from pages
                # spread across all of it. The fixed 1% below needs `LIMIT` to stay affordable, and
                # a sample scan reads blocks in physical order, so that pairing only ever measures
                # the front of the table — blind to a region that widens later, which is exactly
                # the shape that makes a row-count batch unsafe.
                query = sql.SQL("SELECT {cols} FROM {table} TABLESAMPLE SYSTEM ({percent})").format(
                    cols=select_clause,
                    table=sql.Identifier(schema, table_name),
                    percent=sql.Literal(sample_percent if sample_percent is not None else 1),
                )
                if sample_percent is not None:
                    return query + sql.SQL(" LIMIT {limit}").format(limit=sql.Literal(SIZE_SAMPLE_MAX_ROWS))
            return query + sql.SQL(" LIMIT {limit}").format(limit=sql.Literal(SIZE_SAMPLE_TARGET_ROWS))

        query = sql.SQL("SELECT {cols} FROM {table}").format(
            cols=select_clause, table=sql.Identifier(schema, table_name)
        )
        if row_filter_conditions:
            query = query + sql.SQL(" WHERE ") + and_join(row_filter_conditions)
        if offset_paging_keys:
            query = query + sql.SQL(" ORDER BY ") + _offset_paging_tiebreak(offset_paging_keys)
        return query

    if incremental_field is None or incremental_field_type is None:
        raise ValueError("incremental_field and incremental_field_type can't be None")

    # `xmin` is a synthetic system column with no ordering operators against a plain integer
    # (see `_xmin_predicate`) — it only works through the dedicated xmin replication sync type,
    # which never reaches this generic path (it always sets `xmin_bounds` and returns above).
    incremental_condition = build_incremental_condition(
        incremental_field,
        incremental_field_type,
        db_incremental_field_last_value,
        upper_bound_inclusive=upper_bound_inclusive,
    )

    if add_sampling:
        if table_type == "view":
            query = sql.SQL("SELECT {cols} FROM {schema}.{table} WHERE {predicate} AND random() < 0.01").format(
                cols=select_clause,
                schema=sql.Identifier(schema),
                table=sql.Identifier(table_name),
                predicate=incremental_condition,
            )
        else:
            # Sized like the full-refresh sample, but never below the fixed 1% this has always
            # drawn. A small table is one page, and a 1% page sample misses it ~99 times in 100,
            # so an incremental sync of one measures nothing and has to guess at its row size.
            # Raising the floor only ever draws more pages; a table big enough for the estimate
            # to fall under 1% keeps exactly the sample it has today, where the slice it filters
            # to is the part the estimate cannot speak for.
            query = sql.SQL(
                "SELECT {cols} FROM {schema}.{table} TABLESAMPLE SYSTEM ({percent}) WHERE {predicate}"
            ).format(
                percent=sql.Literal(max(sample_percent, 1.0) if sample_percent is not None else 1),
                cols=select_clause,
                schema=sql.Identifier(schema),
                table=sql.Identifier(table_name),
                predicate=incremental_condition,
            )
    else:
        query = sql.SQL("SELECT {cols} FROM {schema}.{table} WHERE {predicate}").format(
            cols=select_clause,
            schema=sql.Identifier(schema),
            table=sql.Identifier(table_name),
            predicate=incremental_condition,
        )

    if add_sampling:
        return query + sql.SQL(" LIMIT 1000")

    if upper_bound_inclusive is not None:
        query = sql.SQL("{inner} AND {field} <= {upper}").format(
            inner=query,
            field=sql.Identifier(incremental_field),
            upper=sql.Literal(upper_bound_inclusive),
        )

    if row_filter_conditions:
        query = query + sql.SQL(" AND ") + and_join(row_filter_conditions)

    ordered = query + sql.SQL(" ORDER BY {field} ASC").format(field=sql.Identifier(incremental_field))
    tiebreak = [key for key in offset_paging_keys or [] if key != incremental_field]
    if tiebreak:
        ordered = ordered + sql.SQL(", ") + _offset_paging_tiebreak(tiebreak)
    return ordered


# The `xmin` system column cast to a sortable, comparable integer, because no ordering operators
# exist on raw `xid`. The window predicate, the projection and the seek must all compare the same
# expression, so they share this one.
_XMIN_CURSOR = sql.SQL("xmin::text::bigint")


def _xmin_predicate(bounds: XminBounds) -> sql.Composed:
    """Bounded predicate over the cast `xmin` (no ordering operators exist on raw `xid`)."""
    if bounds.full_scan:
        # No window is safe across wraparound epochs (see `_capture_xmin_ceiling`), so read it all.
        return sql.SQL("TRUE").format()
    xmin_expr = _XMIN_CURSOR
    if bounds.wraparound_or_range:
        return sql.SQL("({xmin} >= {lo} OR {xmin} < {hi})").format(
            xmin=xmin_expr, lo=sql.Literal(bounds.lower), hi=sql.Literal(bounds.upper)
        )
    return sql.SQL("({xmin} >= {lo} AND {xmin} < {hi})").format(
        xmin=xmin_expr, lo=sql.Literal(bounds.lower), hi=sql.Literal(bounds.upper)
    )


def _build_xmin_query(
    schema: str,
    table_name: str,
    select_clause: sql.Composable,
    bounds: XminBounds,
    row_filter_conditions: list[sql.Composable],
    *,
    add_sampling: bool,
    offset_paging_keys: Optional[list[str]] = None,
) -> sql.Composed:
    # `_ph_xmin` is force-projected (system columns never come back from `SELECT *`) and kept out of
    # `compute_projected_columns` so it can't collide with the user's incremental-field machinery.
    select = sql.SQL("{cursor} AS {alias}, {cols}").format(
        cursor=_XMIN_CURSOR, alias=sql.Identifier(XMIN_PROJECTED_COLUMN), cols=select_clause
    )
    query = sql.SQL("SELECT {cols} FROM {table} WHERE {predicate}").format(
        cols=select, table=sql.Identifier(schema, table_name), predicate=_xmin_predicate(bounds)
    )
    if row_filter_conditions:
        query = query + sql.SQL(" AND ") + and_join(row_filter_conditions)

    # The cast cursor orders the read, but every row one transaction wrote shares it, so an
    # offset-paged read needs the tiebreak below before its order survives per-chunk re-evaluation.
    ordered = query + sql.SQL(" ORDER BY {cursor} ASC").format(cursor=_XMIN_CURSOR)
    if offset_paging_keys:
        ordered = ordered + sql.SQL(", ") + _offset_paging_tiebreak(offset_paging_keys)
    if add_sampling:
        return ordered + sql.SQL(" LIMIT 1000")
    return ordered


def _column_is_not_null(table: Table[PostgreSQLColumn], column_name: str) -> bool:
    """Whether `column_name` is declared NOT NULL.

    `Column.nullable` is annotated `bool`, but `_get_table` fills it straight from
    `information_schema.columns.is_nullable` for a table, which Postgres returns as the string
    "YES"/"NO"; only the materialised-view branch produces a real boolean. A bare truth test
    therefore reads every column of every table as nullable, because "NO" is truthy. Sibling
    sources normalise at construction (Redshift, Trino), but doing that here would change the Arrow
    field nullability this source has always emitted, so interpret both shapes at the point of use.
    """

    def is_not_null(nullable: object) -> bool:
        if isinstance(nullable, str):
            return nullable.strip().upper() == "NO"
        return not nullable

    return any(is_not_null(column.nullable) for column in table.columns if column.name == column_name)


def _is_uuid_column(table: Table[PostgreSQLColumn], column_name: str) -> bool:
    """Whether a keyset checkpoint can hold `column_name` as a uuid.

    The Arrow type of a uuid column is string, which a checkpoint refuses because the order of text
    depends on a collation. Postgres compares uuid values byte by byte, with no collation. The value
    goes into the checkpoint as text, and Postgres reads that text back as the same uuid.
    """
    return any(column.data_type.lower() == "uuid" for column in table.columns if column.name == column_name)


def _build_keyset_query(
    schema: str,
    table_name: str,
    primary_keys: list[str],
    after: Optional[tuple[Any, ...]],
    *,
    incremental_field: Optional[str] = None,
    enabled_columns: Optional[list[str]] = None,
    row_filters: Optional[list[ValidatedRowFilter]] = None,
    xmin_bounds: Optional[XminBounds] = None,
) -> sql.Composed:
    """One page of a full-table or xmin read, seeking past the last key already read.

    A full-table read has no ORDER BY, so LIMIT/OFFSET cannot page it: every page is its own scan
    and may come back in a different order, which both repeats and drops rows. Ordering by the
    primary key gives the pages one sequence to walk, and seeking past the last key keeps each page
    an index range scan. The key must be unique, or a page boundary inside a run of equal keys
    drops the rest of that run.

    An xmin read does order itself, but every row one transaction wrote carries the same `xmin`, so
    a bulk-loaded table is one long run of equal keys. Its cursor therefore leads the primary key in
    the seek instead of replacing it, which makes the pair unique again.
    """
    projected = compute_projected_columns(enabled_columns, primary_keys, incremental_field)
    select_clause: sql.Composable = (
        sql.SQL("*") if projected is None else sql.SQL(", ").join(sql.Identifier(c) for c in projected)
    )
    key_expressions: list[sql.Composable] = [sql.Identifier(key) for key in primary_keys]
    if xmin_bounds is not None:
        select_clause = sql.SQL("{cursor} AS {alias}, {cols}").format(
            cursor=_XMIN_CURSOR, alias=sql.Identifier(XMIN_PROJECTED_COLUMN), cols=select_clause
        )
        key_expressions.insert(0, _XMIN_CURSOR)
    key_columns = sql.SQL(", ").join(key_expressions)

    conditions = render_psycopg_row_filter_conditions(row_filters or [])
    if xmin_bounds is not None:
        conditions.insert(0, _xmin_predicate(xmin_bounds))
    if after is not None:
        conditions.append(
            sql.SQL("({keys}) > ({values})").format(
                keys=key_columns, values=sql.SQL(", ").join(sql.Literal(value) for value in after)
            )
        )

    query = sql.SQL("SELECT {cols} FROM {table}").format(cols=select_clause, table=sql.Identifier(schema, table_name))
    if conditions:
        query = query + sql.SQL(" WHERE ") + and_join(conditions)
    return query + sql.SQL(" ORDER BY {keys} ASC").format(keys=key_columns)


def _build_count_query(
    schema: str,
    table_name: str,
    should_use_incremental_field: bool,
    incremental_field: Optional[str],
    incremental_field_type: Optional[IncrementalFieldType],
    db_incremental_field_last_value: Optional[Any],
    xmin_bounds: Optional[XminBounds] = None,
) -> sql.Composed:
    if xmin_bounds is not None:
        return sql.SQL("SELECT COUNT(*) FROM {schema}.{table} WHERE {predicate}").format(
            schema=sql.Identifier(schema),
            table=sql.Identifier(table_name),
            predicate=_xmin_predicate(xmin_bounds),
        )

    if not should_use_incremental_field:
        return sql.SQL("SELECT COUNT(*) FROM {schema}.{table}").format(
            schema=sql.Identifier(schema),
            table=sql.Identifier(table_name),
        )

    if incremental_field is None or incremental_field_type is None:
        raise ValueError("incremental_field and incremental_field_type can't be None")

    return sql.SQL("SELECT COUNT(*) FROM {schema}.{table} WHERE {predicate}").format(
        schema=sql.Identifier(schema),
        table=sql.Identifier(table_name),
        predicate=build_incremental_condition(
            incremental_field, incremental_field_type, db_incremental_field_last_value
        ),
    )


def build_has_new_rows_query(
    schema: str,
    table_name: str,
    incremental_field: str,
    incremental_field_type: IncrementalFieldType,
    db_incremental_field_last_value: Any,
    row_filters: Optional[list[ValidatedRowFilter]] = None,
) -> sql.Composed:
    """Existence check over the same rows `_build_query` would stream.

    Shares its predicate and row filters, and drops only what a "does anything match" question
    does not need: the projection, the ordering, and every row past the first. No
    `upper_bound_inclusive` either, since that windows one run's reads rather than defining what
    counts as new.
    """
    conditions = [
        build_incremental_condition(incremental_field, incremental_field_type, db_incremental_field_last_value),
        *render_psycopg_row_filter_conditions(row_filters or []),
    ]
    return sql.SQL("SELECT 1 FROM {schema}.{table} WHERE {predicate} LIMIT 1").format(
        schema=sql.Identifier(schema),
        table=sql.Identifier(table_name),
        predicate=and_join(conditions),
    )


def _explain_query(cursor: psycopg.Cursor, query: sql.Composed, logger: FilteringBoundLogger):
    logger.debug(f"Running EXPLAIN on {query.as_string()}")

    try:
        # Debug-only, best-effort: EXPLAIN may use syntax the source rejects (e.g. TABLESAMPLE
        # on CockroachDB), so swallow failures.
        query_with_explain = sql.SQL("EXPLAIN {}").format(query)
        with client_side_deadline(cursor.connection, EXPLAIN_CLIENT_DEADLINE_SECONDS):
            cursor.execute(query_with_explain)
        rows = cursor.fetchall()
        explain_result: str = ""
        # Build up a single string of the EXPLAIN output
        for row in rows:
            for col in row:
                explain_result += f"\n{col}"
        logger.debug(f"EXPLAIN result: {explain_result}")
    except Exception as e:
        logger.debug(f"EXPLAIN raised an exception: {e}")


KEYSET_PLAN_WARNING_MIN_ROWS = 100_000
_PLAN_ROWS_ESTIMATE = re.compile(r"\brows=(\d+)")


def _check_keyset_page_plan(cursor: psycopg.Cursor, query: sql.Composed, logger: FilteringBoundLogger) -> None:
    """Warn when a keyset page is not reading an index in key order.

    A seek page is only cheap when the planner answers it as an index scan on the key: one descent,
    then `LIMIT n` rows already in `ORDER BY` order. A row filter gives it another choice — take that
    filter's index, lose the ordering, and sort the matched set — and the sort runs *per page*,
    turning one table scan into thousands. A sequential scan is the same trap by another route.

    Diagnostics only: log a stable token so the bad-plan rate is countable, and let the page run. It
    is what says whether widening the seek past the flag is safe.
    """
    try:
        with client_side_deadline(cursor.connection, EXPLAIN_CLIENT_DEADLINE_SECONDS):
            cursor.execute(sql.SQL("EXPLAIN {}").format(query))
        # A `Merge Append` over a partitioned parent's key indexes prints a `Sort Key:` line but sorts
        # nothing, so the key lines are dropped and only plan nodes are matched.
        plan = "\n".join(
            line
            for row in cursor.fetchall()
            for column in row
            for line in str(column).splitlines()
            if not line.lstrip().startswith(("Sort Key:", "Presorted Key:"))
        )
    except Exception as e:
        # Best-effort, exactly like `_explain_query`: a failed EXPLAIN must never fail the page.
        logger.debug(f"Keyset EXPLAIN raised an exception: {e}")
        return

    # Only the outermost node matters — a sort *under* a LIMIT is the per-page cost this looks for,
    # and a seq scan means the key's index was not used at all.
    problems = [marker for marker in ("Seq Scan", "Sort ", "Sort\n", "Incremental Sort") if marker in plan]
    if not problems:
        return

    # The largest node estimate is the rows past the seek key, which is close to the whole table on
    # the first seeking page. Below the threshold, a seq scan or a sort is the planner's correct choice
    # and costs nothing per page. Warning there would bury the large tables this check exists for. A
    # plan without estimates still warns, because it cannot show that the table is small.
    estimated_rows = max((int(rows) for rows in _PLAN_ROWS_ESTIMATE.findall(plan)), default=None)
    if estimated_rows is not None and estimated_rows < KEYSET_PLAN_WARNING_MIN_ROWS:
        logger.debug(f"Keyset page plan uses {problems} on a small table: estimated_rows={estimated_rows}")
        return

    logger.warning(
        f"Keyset page not served by an index scan in key order: reason=bad_keyset_plan "
        f"found={problems} estimated_rows={estimated_rows}"
    )


def _parent_primary_key(cursor: psycopg.Cursor, schema: str, table_name: str) -> list[str] | None:
    """Key columns, in key order, of a primary key the relation itself declares and enforces.

    A key added with `ALTER TABLE ONLY` stays invalid until every child has an attached unique index,
    so an invalid key is not counted. `INCLUDE` columns carry no uniqueness and are left out.
    """
    cursor.execute(
        sql.SQL("""
            SELECT a.attname
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN LATERAL unnest((i.indkey::int2[])[0:i.indnkeyatts - 1]) WITH ORDINALITY AS k(attnum, ord) ON TRUE
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
            WHERE i.indisprimary
              AND i.indisvalid
              AND n.nspname = {schema}
              AND c.relname = {table}
            ORDER BY k.ord
        """).format(schema=sql.Literal(schema), table=sql.Literal(table_name))
    )
    columns = [str(row[0]) for row in cursor.fetchall()]
    return columns or None


def _get_primary_keys(
    cursor: psycopg.Cursor, schema: str, table_name: str, logger: FilteringBoundLogger
) -> list[str] | None:
    # Uses pg_catalog rather than information_schema because information_schema views
    # are ACL-filtered — a user with only SELECT grants may not see PK constraint rows
    # depending on PostgreSQL version, which silently returned no primary key at sync
    # time even though discovery (which already uses pg_catalog) found one.
    pg_catalog_query = sql.SQL("""
        SELECT a.attname AS column_name
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
        WHERE i.indisprimary
          AND n.nspname = {schema}
          AND c.relname = {table}
        ORDER BY array_position(i.indkey, a.attnum)
    """).format(schema=sql.Literal(schema), table=sql.Literal(table_name))

    _explain_query(cursor, pg_catalog_query, logger)
    logger.debug(f"Running query: {pg_catalog_query.as_string()}")
    cursor.execute(pg_catalog_query)
    rows = cursor.fetchall()
    if len(rows) > 0:
        return [row[0] for row in rows]

    # Some partitioned setups define PKs on child partitions only.
    # In that case, infer PK columns from children if they are consistent.
    child_partition_pk_query = sql.SQL("""
        SELECT
            child_cls.relname AS child_table_name,
            att.attname AS pk_column_name,
            conkey.ordinality AS pk_ordinality
        FROM
            pg_catalog.pg_class parent_cls
        JOIN
            pg_catalog.pg_namespace parent_nsp
            ON parent_nsp.oid = parent_cls.relnamespace
        JOIN
            pg_catalog.pg_inherits inh
            ON inh.inhparent = parent_cls.oid
        JOIN
            pg_catalog.pg_class child_cls
            ON child_cls.oid = inh.inhrelid
        JOIN
            pg_catalog.pg_constraint con
            ON con.conrelid = child_cls.oid
            AND con.contype = 'p'
        JOIN LATERAL
            unnest(con.conkey) WITH ORDINALITY AS conkey(attnum, ordinality)
            ON TRUE
        JOIN
            pg_catalog.pg_attribute att
            ON att.attrelid = child_cls.oid
            AND att.attnum = conkey.attnum
        WHERE
            parent_nsp.nspname = {schema}
            AND parent_cls.relname = {table}
        ORDER BY
            child_cls.relname,
            conkey.ordinality
    """).format(schema=sql.Literal(schema), table=sql.Literal(table_name))
    child_pk_rows: list[tuple[str, str, int]] = []
    try:
        _explain_query(cursor, child_partition_pk_query, logger)
        logger.debug(f"Running child-partition fallback query: {child_partition_pk_query.as_string()}")
        cursor.execute(child_partition_pk_query)
        child_pk_rows = cursor.fetchall()
    except Exception as e:
        # A transient connection drop or hot-standby recovery conflict here means the fallback
        # never ran — swallowing it would capture noise and wrongly report "no primary key" off a
        # dead or conflicted cursor. Re-raise so the setup retry loop reconnects (mirrors the
        # unwrapped primary query above and the duplicate-PK probe, and the setup loop's own
        # recovery-conflict handler a few frames up). Genuine query-incompatibility errors (e.g. an
        # engine that can't bind this pg_catalog query) still degrade to best-effort.
        if _is_connection_dropped_error(e) or _is_recovery_conflict_error(e):
            raise
        capture_exception(e)
        logger.warning(f"Child-partition fallback query failed for {table_name}: {e}")
    if len(child_pk_rows) > 0:
        child_pks: dict[str, list[str]] = {}
        for child_table_name, pk_column_name, _ in child_pk_rows:
            child_pks.setdefault(child_table_name, []).append(pk_column_name)

        unique_pk_sets = {tuple(pk_cols) for pk_cols in child_pks.values()}
        if len(unique_pk_sets) == 1:
            inferred_primary_keys = list(next(iter(unique_pk_sets)))
            logger.debug(f"Found primary keys for {table_name} via child partitions fallback: {inferred_primary_keys}")
            return inferred_primary_keys

        logger.warning(
            f"Found inconsistent child partition primary keys for {table_name}: {child_pks}. Could not infer a stable key for parent."
        )
        return None

    logger.warning(
        f"No primary keys found for {table_name}. If the table is not a view, does the table have a primary key set?"
    )

    return None


def _has_duplicate_primary_keys(
    cursor: psycopg.Cursor, schema: str, table_name: str, primary_keys: list[str] | None, logger: FilteringBoundLogger
) -> bool:
    if not primary_keys or len(primary_keys) == 0:
        return False

    try:
        sql_query = cast(
            LiteralString,
            f"""
            SELECT {", ".join(["{}" for _ in primary_keys])}
            FROM {{}}.{{}}
            GROUP BY {", ".join([str(i + 1) for i, _ in enumerate(primary_keys)])}
            HAVING COUNT(*) > 1
            LIMIT 1
        """,
        )
        query = sql.SQL(sql_query).format(
            *[sql.Identifier(key) for key in primary_keys], sql.Identifier(schema), sql.Identifier(table_name)
        )
        _explain_query(cursor, query, logger)
        logger.debug(f"Running query: {query.as_string()}")
        cursor.execute(query)
        row = cursor.fetchone()

        return row is not None
    except psycopg.errors.QueryCanceled:
        raise
    except psycopg.errors.InsufficientPrivilege:
        # The sync role can't SELECT this table (SQLSTATE 42501, "permission denied for table").
        # Swallowing it as "no duplicate keys" would be a false negative, and the extraction that
        # follows fails on the same denial — already surfaced as non-retryable with an actionable
        # message via `get_non_retryable_errors`. Propagate rather than capture it as noise.
        raise
    except psycopg.errors.RaiseException:
        # SQLSTATE P0001, raised only by a plain `RAISE EXCEPTION` inside a PL/pgSQL function —
        # never by Postgres itself. Since this source only reads, it's almost always a row-level
        # security policy or computed-column function blocking the SELECT, and the extraction
        # that follows hits the same raise. Swallowing it as "no duplicate keys" would be a false
        # negative and double the error-tracking noise. Propagate so it surfaces once, through
        # the same non-retryable classification (where the message names an access denial) as the
        # extraction failure; a transient custom raise stays retryable either way.
        raise
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        # SQLSTATE 42P01 / 42703: the table or the assumed `id` column is gone. This is common with a
        # postgres_fdw foreign table whose remote table or view changed, because the foreign table
        # definition still lists the old columns. The read that follows selects the same table and
        # columns, so it fails on the same error, which `get_non_retryable_errors` classifies through
        # its "does not exist" key. Swallowing it here would only add error-tracking noise.
        raise
    except psycopg.OperationalError:
        # A connection-level failure here (e.g. a foreign-data-wrapper server refusing a new
        # connection with "too many connections") means the probe never ran — swallowing it as
        # "no duplicate keys" would be a false negative. Propagate it so the activity's retry
        # path handles it; these are transient and stay retryable.
        raise
    except Exception as e:
        capture_exception(e)
        return False


@frozen
class PostgresKeyset:
    """Whether this run can seek, and whether it can persist where it got to.

    Two verdicts, because they are not the same question. `columns` says the read may page with a
    row-value seek instead of one server cursor — Postgres has done that since the read-replica
    recovery-conflict fallback, on any key type, because the key never leaves the process.
    `checkpointable` says the key may also be written to Redis and read back on another pod, which
    needs a type whose order cannot change underneath it and which the checkpoint can encode.

    `reason` is a stable token, never free text, so the ineligible share is countable from logs. That
    share is what decides whether widening the seek path past its current fallback is worth it.
    """

    columns: list[str] | None = None
    checkpointable: bool = False
    reason: str | None = None


def resolve_postgres_keyset(
    *,
    primary_keys: list[str] | None,
    arrow_schema: pa.Schema,
    used_id_pk_fallback: bool,
    has_duplicate_primary_keys: bool,
    is_partitioned: bool,
    parent_primary_key: list[str] | None,
    should_use_incremental_field: bool,
    is_xmin: bool,
    is_duckdb: bool,
    full_table: Table[PostgreSQLColumn],
) -> PostgresKeyset:
    """Decide how far this run can go: no seek, seek only, or seek plus a durable checkpoint."""
    if should_use_incremental_field:
        # v3 moves the watermark only when the run's load completes, so a cut-off attempt restarts from the old
        # watermark unless the handoff checkpoint applies. A keyset seek on top of that would double the work.
        return PostgresKeyset(reason="incremental_sync")
    if is_xmin:
        # An xmin read appends deltas, so restarting it from key 0 would duplicate what it wrote.
        return PostgresKeyset(reason="xmin_sync")
    if is_duckdb:
        # Pages by LIMIT/OFFSET over an unordered query, so no page has an addressable position.
        return PostgresKeyset(reason="duckdb")
    if not primary_keys:
        return PostgresKeyset(reason="no_primary_key")
    if is_partitioned and parent_primary_key != primary_keys:
        # A key found only on the children is unique only within each child, so a seek across children
        # can skip rows. A valid key declared on the parent must hold every partition key column, so
        # Postgres keeps it unique across all children. The parent seeks only on exactly that key, read
        # after `primary_keys`, so an INCLUDE column or a key changed between the two reads cannot seek.
        return PostgresKeyset(reason="partitioned_parent")
    if used_id_pk_fallback and not (
        not has_duplicate_primary_keys and all(_column_is_not_null(full_table, key) for key in primary_keys)
    ):
        # An assumed `id` is neither unique nor NOT NULL until proven. A page boundary inside a run of
        # equal keys drops the rest of that run, and `key > last` never matches a NULL.
        return PostgresKeyset(reason="undeclared_key_not_seekable")

    missing = [key for key in primary_keys if key not in arrow_schema.names]
    if missing:
        # `resolve_table_projection` always retains the primary key, so this should be unreachable.
        # Were it reached, the SELECT would omit the key and the seek would fail looking it up in the
        # cursor description, so fall back to the server cursor rather than crash the read.
        return PostgresKeyset(reason=f"primary_key_not_projected:{missing[0]}")
    unorderable = [
        key
        for key in primary_keys
        if not is_orderable_keyset_type(arrow_schema.field(key).type) and not _is_uuid_column(full_table, key)
    ]
    if unorderable:
        # Seeking in-process on this key stays fine: one connection, one collation, one process. What
        # it cannot do is survive the trip through Redis, where the ordering assumption would have to
        # hold across a deploy rather than across a few minutes.
        return PostgresKeyset(
            columns=primary_keys,
            reason=f"non_orderable_type:{arrow_schema.field(unorderable[0]).type}",
        )
    return PostgresKeyset(columns=primary_keys, checkpointable=True)


@frozen
class _TableChunking:
    """How much of a table one read pulls at a time.

    Two row counts with two different jobs. `batch_rows` sizes what the pipeline receives, from
    the sample's p95. `fetch_rows` sizes a single `FETCH`, from the sample's p99 — a `FETCH` is
    materialised whole, so it has to be sized for the rows a heavy page is made of rather than
    for the table's typical row.
    """

    batch_rows: int
    fetch_rows: int


def _fetch_rows_for(batch_rows: int, wide_row_bytes: int | None) -> int:
    """Rows per `FETCH` that the sample's p99 row says fit in one batch budget.

    The p99 and not the widest row. A `FETCH` is sized for what a page of rows weighs, and one
    outlier says nothing about that — sizing off the maximum lets a single freak row hold the
    whole table to tiny fetches, since this becomes a hard ceiling the reader's own high-water
    mark can shrink below but never grow above. At the p99 a table only fetches small when wide
    rows are common enough to actually fill a page, which is the case that kills the pod.

    No usable measurement keeps the whole-batch `FETCH` this driver has always issued, leaving
    the shrink to the reader's running high-water mark. That is the pre-existing exposure,
    never a new one.
    """
    if not wide_row_bytes or wide_row_bytes <= 0:
        return batch_rows
    return max(1, min(batch_rows, EXTRACT_BATCH_MAX_BYTES // wide_row_bytes))


def _estimated_row_count(
    cursor: psycopg.Cursor, schema: str, table_name: str, logger: FilteringBoundLogger
) -> int | None:
    """Catalog row estimate for one table, or None when neither source has run yet.

    `reltuples` is -1 on a table ANALYZE has never touched, and the stats collector's
    `n_live_tup` is 0 on a fresh standby, so both are checked before giving up.
    """
    try:
        cursor.execute(
            sql.SQL("""
                SELECT c.reltuples, s.n_live_tup
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
                WHERE n.nspname = {schema} AND c.relname = {table}
            """).format(schema=sql.Literal(schema), table=sql.Literal(table_name))
        )
        row = cursor.fetchone()
        if row is None:
            return None
        reltuples, n_live_tup = row
        for estimate in (reltuples, n_live_tup):
            if estimate is not None and estimate > 0:
                return int(estimate)
        return None
    except Exception as e:
        logger.debug(f"_estimated_row_count: Error: {e}", exc_info=e)
        return None


def _size_sample_percent(row_estimate: int | None) -> float | None:
    """Percentage of pages to sample so about `SIZE_SAMPLE_TARGET_ROWS` rows come back.

    None when the catalog cannot say how big the table is; the caller keeps the fixed 1% sample.
    """
    if not row_estimate or row_estimate <= 0:
        return None
    if row_estimate <= SIZE_SAMPLE_TARGET_ROWS:
        return 100.0
    return max(MIN_SIZE_SAMPLE_PERCENT, 100.0 * SIZE_SAMPLE_TARGET_ROWS / row_estimate)


def _get_table_chunk_size(
    cursor: psycopg.Cursor, inner_query: sql.Composed, logger: FilteringBoundLogger
) -> _TableChunking:
    # Under autocommit each statement is its own transaction — a failure can't poison
    # subsequent commands, so no SAVEPOINT is needed. When called inside a shared
    # transaction (e.g. tests or future callers), wrap in a SAVEPOINT so that a
    # QueryCanceled doesn't abort the surrounding transaction.
    use_savepoint = not cursor.connection.autocommit
    savepoint_active = False
    try:
        if use_savepoint:
            cursor.execute("SAVEPOINT _chunk_size_probe")
            savepoint_active = True

        # The extra percentile and the maximum ride along on rows the p95 already materialised,
        # so both cost nothing to learn. The p99 sizes a `FETCH`, because that is the row size a
        # page of rows is actually made of; the maximum is logged rather than used, since one
        # outlier row characterises no page (see `_fetch_rows_for`).
        query = sql.SQL("""
            SELECT
                percentile_cont(0.95) within group (order by subquery.row_size),
                percentile_cont(0.99) within group (order by subquery.row_size),
                max(subquery.row_size)
            FROM (
                SELECT octet_length(t::text) as row_size FROM ({}) as t
            ) as subquery
        """).format(inner_query)

        # Best-effort: the sampled query can fail (e.g. TABLESAMPLE on CockroachDB); fall back.
        _explain_query(cursor, query, logger)
        logger.debug(f"Running query: {query.as_string()}")
        cursor.execute(query)
        row = cursor.fetchone()

        if savepoint_active:
            cursor.execute("RELEASE SAVEPOINT _chunk_size_probe")
            savepoint_active = False

        if row is None:
            logger.debug(f"_get_table_chunk_size: No results returned. Using DEFAULT_CHUNK_SIZE={DEFAULT_CHUNK_SIZE}")
            return _TableChunking(batch_rows=DEFAULT_CHUNK_SIZE, fetch_rows=DEFAULT_CHUNK_SIZE)

        # A sample that measured nothing returns NULL percentiles: an empty table, or a
        # never-analyzed one, which draws no catalog estimate and so falls back to a fixed 1%
        # of pages that a small table usually misses entirely. Reading that as a one-byte row
        # derives a chunk of 150 million, and a chunk is what sizes the `FETCH` when no page cap
        # applies — so the read asks for the whole table in one page on exactly the tables whose
        # row size is unknown. Every other SQL source floors this case the same way.
        row_size_bytes = row[0]
        if not row_size_bytes:
            logger.debug(f"_get_table_chunk_size: Nothing measured. Using DEFAULT_CHUNK_SIZE={DEFAULT_CHUNK_SIZE}")
            return _TableChunking(batch_rows=DEFAULT_CHUNK_SIZE, fetch_rows=DEFAULT_CHUNK_SIZE)
        wide_row_bytes = int(row[1]) if row[1] else None
        largest_row_bytes = int(row[2]) if row[2] else None
        # A row wider than the whole budget floors the division to zero, and a zero-row chunk
        # reads `FETCH FORWARD 0` — an empty page the loop cannot tell from the end of the
        # result set, so the table syncs as empty. One row per batch is what such a table can
        # actually do; the sibling `SQLSourceImplementation.get_chunk_size` already floors it.
        batch_rows = max(1, int(DEFAULT_TABLE_SIZE_BYTES / row_size_bytes))
        chunking = _TableChunking(batch_rows=batch_rows, fetch_rows=_fetch_rows_for(batch_rows, wide_row_bytes))
        measurements = (
            f"_get_table_chunk_size: row_size_bytes={row_size_bytes}. wide_row_bytes={wide_row_bytes}. "
            f"largest_row_bytes={largest_row_bytes}. DEFAULT_TABLE_SIZE_BYTES={DEFAULT_TABLE_SIZE_BYTES}. "
            f"Using CHUNK_SIZE={chunking.batch_rows}, FETCH_ROWS={chunking.fetch_rows}"
        )
        # The page cap sits fractionally below the chunk on any table whose p99 exceeds its p95,
        # which is most of them, so a bare comparison would report nearly every sync. An order of
        # magnitude is the point where the cap starts to matter: the read issues about ten times
        # the `FETCH` calls per batch.
        if chunking.fetch_rows * 10 <= chunking.batch_rows:
            logger.info(measurements)
        else:
            logger.debug(measurements)
        return chunking
    except Exception as e:
        # Best-effort: any failure (including a statement_timeout / QueryCanceled) falls back to
        # DEFAULT_CHUNK_SIZE. The estimation query wraps the sample in `octet_length(t::text)`,
        # which serializes every column to text and so evaluates generated columns and check/domain
        # validator functions — making it strictly more expensive than the real chunked `SELECT *`
        # extraction. A timeout here therefore says nothing about whether extraction will succeed,
        # and the savepoint (when present) keeps the connection usable. The streaming read loop has
        # its own dedicated QueryCanceled handling (`_statement_timeout_as_non_retryable`), so
        # re-raising the cancellation here would only bypass that path and leak a raw, retryable
        # QueryCanceled that Temporal re-attempts forever on tables this query can never complete on.
        if savepoint_active:
            try:
                cursor.execute("ROLLBACK TO SAVEPOINT _chunk_size_probe")
                cursor.execute("RELEASE SAVEPOINT _chunk_size_probe")
            except Exception as rollback_error:
                logger.debug(f"_get_table_chunk_size: Failed to rollback savepoint: {rollback_error}")
        logger.debug(f"_get_table_chunk_size: Error: {e}. Using DEFAULT_CHUNK_SIZE={DEFAULT_CHUNK_SIZE}", exc_info=e)

        return _TableChunking(batch_rows=DEFAULT_CHUNK_SIZE, fetch_rows=DEFAULT_CHUNK_SIZE)


def _role_subject_to_rls(cursor: psycopg.Cursor, schema: str, table_name: str, logger: FilteringBoundLogger) -> bool:
    """Whether row-level security is active for the connecting role on this table."""
    try:
        query = sql.SQL("""
            SELECT row_security_active(c.oid)
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = {schema} AND c.relname = {table}
        """).format(schema=sql.Literal(schema), table=sql.Literal(table_name))
        cursor.execute(query)
        row = cursor.fetchone()
        return bool(row and row[0])
    except psycopg.errors.QueryCanceled:
        raise
    except Exception as e:
        logger.debug(f"_role_subject_to_rls: Error: {e}", exc_info=e)
        return False


def _get_rows_to_sync(
    cursor: psycopg.Cursor,
    count_query: sql.Composed,
    logger: FilteringBoundLogger,
    *,
    should_use_incremental_field: bool = False,
    estimate_on_timeout: Callable[[], int | None] | None = None,
) -> int:
    """Count the rows this run reads. The result feeds progress and the billing limit check only.

    A count with no incremental filter gets `UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS`. When it is
    not done by then, the result is `estimate_on_timeout()`, or 0 (unknown) without one.
    """
    try:
        _explain_query(cursor, count_query, logger)
        logger.debug(f"Running query: {count_query.as_string()}")
        if should_use_incremental_field:
            cursor.execute(count_query)
        else:
            with client_side_deadline(cursor.connection, UNFILTERED_COUNT_CLIENT_DEADLINE_SECONDS):
                cursor.execute(count_query)
        row = cursor.fetchone()

        if row is None:
            logger.debug(f"_get_rows_to_sync: No results returned. Using 0 as rows to sync")
            return 0

        rows_to_sync = row[0] or 0
        rows_to_sync_int = int(rows_to_sync)

        logger.debug(f"_get_rows_to_sync: rows_to_sync_int={rows_to_sync_int}")

        return int(rows_to_sync)
    except ClientDeadlineExceededError as e:
        if should_use_incremental_field:
            raise
        if cursor.connection.broken or cursor.connection.closed:
            # The cancel request had no effect and the socket was shut down. No statement can run
            # on this connection, so the estimate and the remaining setup cannot run either.
            raise
        estimate = estimate_on_timeout() if estimate_on_timeout is not None else None
        logger.debug(f"_get_rows_to_sync: COUNT not done in time ({e}). Using the estimate: {estimate}")
        return estimate or 0
    except psycopg.errors.QueryCanceled as e:
        # QueryCanceled means the COUNT was cancelled — usually the statement_timeout, but possibly a
        # lock_timeout or an admin cancel (we don't inspect which). On incremental syncs re-raise:
        # this COUNT shares its WHERE with the real chunked read, so a cancellation here predicts the
        # extraction will hit the same wall — the caller maps it to the actionable "add an index on
        # your incremental field" message. On full-table syncs the COUNT is a full scan while
        # extraction streams sequentially via a server cursor, so a cancelled count says nothing
        # about whether extraction will succeed. Fall back to an unknown total (0) like the sibling
        # `_get_table_chunk_size` probe rather than failing the whole sync at setup on a best-effort
        # estimate.
        if should_use_incremental_field:
            raise
        logger.debug(f"_get_rows_to_sync: COUNT cancelled on a full-table sync ({e}). Using 0 as rows to sync")
        return 0
    except Exception as e:
        # This COUNT(*) is a best-effort estimate for progress reporting and partition sizing.
        # It shares its FROM/WHERE with the real extraction query, so any genuine problem
        # (missing column, unpopulated materialized view, permissions, bad incremental field)
        # resurfaces there and is classified through the normal retryable/non-retryable path.
        # Capturing it here too would only flood error tracking with handled duplicates of
        # user/upstream conditions we already tolerate, so we log at debug and fall back to 0.
        logger.debug(f"_get_rows_to_sync: Error: {e}. Using 0 as rows to sync", exc_info=e)

        if "temporary file size exceeds temp_file_limit" in str(e):
            raise TemporaryFileSizeExceedsLimitException(
                f"Error: {e}. Please ensure your incremental field has an appropriate index created"
            )

        return 0


def _get_partition_settings(
    cursor: psycopg.Cursor,
    schema: str,
    table_name: str,
    logger: FilteringBoundLogger,
    *,
    is_partitioned: bool | None = None,
) -> PartitionSettings | None:
    # For partitioned tables, a plain COUNT(*) and pg_table_size on the
    # parent would scan every child partition / return 0. Use catalog
    # estimates instead.
    try:
        # Reuse the caller's partition flag when given; saves a redundant catalog round trip.
        if is_partitioned is None:
            is_partitioned = _is_partitioned_table(cursor, schema, table_name)
        if is_partitioned:
            return _get_partition_settings_for_partitioned_table(cursor, schema, table_name, logger)
    except Exception as e:
        logger.debug(f"_get_partition_settings: partition detection failed, falling back: {e}")

    query = sql.SQL("""
        SELECT
            CASE WHEN count(*) = 0 OR pg_table_size({schema_table_name_literal}) = 0 THEN NULL
            ELSE round({bytes_per_partition} / (pg_table_size({schema_table_name_literal}) / count(*))) END,
            COUNT(*)
        FROM {schema}.{table}""").format(
        bytes_per_partition=sql.Literal(DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES),
        schema_table_name_literal=sql.Literal(f'{schema}."{table_name}"'),
        schema=sql.Identifier(schema),
        table=sql.Identifier(table_name),
    )

    try:
        _explain_query(cursor, query, logger)
        logger.debug(f"Running query: {query.as_string()}")
        cursor.execute(query)
    except psycopg.errors.QueryCanceled:
        raise
    except psycopg.errors.UndefinedTable as e:
        # The selected table was dropped or renamed in the source between schema discovery and
        # this best-effort partition-sizing probe. That's a user/upstream condition we already
        # tolerate here (return None -> no partitioning), and the real extraction query — which
        # shares this FROM clause — hits the same missing relation and surfaces it through the
        # normal non-retryable path ("does not exist"). Capturing it here too would only flood
        # error tracking with handled duplicates, so mirror `_get_rows_to_sync` and log at debug.
        logger.debug(f"_get_partition_settings: table does not exist, returning None: {e}")
        return None
    except Exception as e:
        # Partition sizing is a best-effort optimization: returning None just falls back to
        # default partition settings and the sync proceeds. This query shares its FROM with the
        # real extraction query, so any genuine problem (missing table, permissions, upstream
        # extension state, read-replica recovery conflict, or an earlier best-effort query in this
        # same transaction having left it `InFailedSqlTransaction`) resurfaces there and is
        # classified through the normal retryable/non-retryable path. Capturing it here too only
        # floods error tracking with handled duplicates of user/upstream conditions we already
        # tolerate, so log at debug and fall back — mirroring `_get_rows_to_sync`.
        logger.debug(f"_get_partition_settings: returning None due to error: {e}", exc_info=e)

        if "temporary file size exceeds temp_file_limit" in str(e):
            raise TemporaryFileSizeExceedsLimitException(
                f"Error: {e}. Please ensure your incremental field has an appropriate index created"
            )

        return None

    result = cursor.fetchone()

    if result is None or len(result) == 0 or result[0] is None:
        logger.debug(f"_get_partition_settings: query result is None, returning None")
        return None

    partition_size = int(result[0])
    total_rows = int(result[1])
    partition_count = math.floor(total_rows / partition_size)

    if partition_count == 0:
        logger.debug(f"_get_partition_settings: partition_count=1, partition_size={partition_size}")
        return PartitionSettings(partition_count=1, partition_size=partition_size)

    logger.debug(f"_get_partition_settings: partition_count={partition_count}, partition_size={partition_size}")
    return PartitionSettings(partition_count=partition_count, partition_size=partition_size)


class PostgreSQLColumn(Column):
    """Implementation of the `Column` protocol for a PostgreSQL source.

    Attributes:
        name: The column's name.
        data_type: The name of the column's data type as described in
            https://www.postgresql.org/docs/current/datatype.html.
        nullable: Whether the column is nullable or not.
        numeric_precision: The number of significant digits. Only used with
            numeric `data_type`s, otherwise `None`.
        numeric_scale: The number of significant digits to the right of
            decimal point. Only used with numeric `data_type`s, otherwise
            `None`.
    """

    def __init__(
        self,
        name: str,
        data_type: str,
        nullable: bool,
        numeric_precision: int | None = None,
        numeric_scale: int | None = None,
    ) -> None:
        self.name = name
        self.data_type = data_type
        self.nullable = nullable
        self.numeric_precision = numeric_precision
        self.numeric_scale = numeric_scale

    def to_arrow_field(self) -> pa.Field[pa.DataType]:
        """Return a `pyarrow.Field` that closely matches this column."""
        arrow_type: pa.DataType

        match self.data_type.lower():
            case "bigint":
                arrow_type = pa.int64()
            case "integer":
                arrow_type = pa.int32()
            case "smallint":
                arrow_type = pa.int16()
            case "numeric" | "decimal":
                # Use `is None` for the scale half of the guard so that legitimate `NUMERIC(X, 0)`
                # columns (integer-valued numerics, scale == 0) are not mistakenly treated as
                # "missing scale". Precision still uses a truthiness check — precision == 0 is a
                # real pathology (zero-digit budget) and should keep raising from our layer.
                if not self.numeric_precision or self.numeric_scale is None:
                    raise TypeError("expected `numeric_precision` and `numeric_scale` to be `int`, got `NoneType`")

                arrow_type = build_pyarrow_decimal_type(self.numeric_precision, self.numeric_scale)
            case "real":
                arrow_type = pa.float32()
            case "double precision":
                arrow_type = pa.float64()
            case "text" | "varchar" | "character varying":
                arrow_type = pa.string()
            case "date":
                arrow_type = pa.date32()
            case "time" | "time without time zone":
                arrow_type = pa.time64("us")
            case "timestamp" | "timestamp without time zone":
                arrow_type = pa.timestamp("us")
            case "timestamptz" | "timestamp with time zone":
                arrow_type = pa.timestamp("us", tz="UTC")
            case "interval":
                arrow_type = pa.duration("us")
            case "boolean":
                arrow_type = pa.bool_()
            case "bytea":
                arrow_type = pa.binary()
            case "uuid":
                arrow_type = pa.string()
            case "json" | "jsonb":
                arrow_type = pa.string()
            case _ if self.data_type.endswith("[]"):  # Array types
                arrow_type = pa.string()
            case _:
                arrow_type = pa.string()

        return pa.field(self.name, arrow_type, nullable=self.nullable)


def _is_read_replica(cursor: psycopg.Cursor) -> bool:
    try:
        cursor.execute("SELECT pg_is_in_recovery()")
    except Exception as e:
        # Postgres-wire-compatible engines (e.g. DuckDB-backed proxies) accept the connection but
        # don't implement `pg_is_in_recovery` — a Postgres-only replication concept. Such an engine
        # is never a physical hot-standby, so degrade to "not a replica" like the other best-effort
        # probes on this connection (mirrors `_is_unsupported_function_error` callers). The setup
        # connection runs autocommit, so this failed statement can't poison later probes on it.
        if not _is_unsupported_function_error(e, "pg_is_in_recovery"):
            raise
        return False

    row = cursor.fetchone()
    if row is None:
        return False

    return row[0] is True


def _get_table(
    cursor: psycopg.Cursor,
    schema: str,
    table_name: str,
    logger: FilteringBoundLogger,
    probe_unconstrained_numeric_scale: bool = False,
) -> Table[PostgreSQLColumn]:
    """Read column metadata for `schema.table_name`.

    If `probe_unconstrained_numeric_scale` is True, additionally run a `MAX(scale(col))`
    aggregation on unconstrained `numeric` columns (those declared as `numeric` with no
    precision/scale) to pick a source arrow decimal scale that matches the real data.

    The probe is only useful when a fresh delta column is about to be created — either a
    first-ever sync or a post-reset sync with a cleared incremental watermark — because delta
    decimal column types are immutable after creation. On normal incremental syncs the delta
    column already exists and the probed value is discarded, so the caller should gate
    probing on "is a fresh schema being created" (see the equivalent gating on
    `_get_estimated_row_count_for_partitioned_table` in `postgres_source`)."""
    # Raise a generous statement_timeout for the whole discovery phase before issuing any query.
    # The outer 10-minute setup timeout isn't set until `postgres_source` continues after
    # `_get_table` returns, so without this every probe here — the `pg_matviews`/`pg_views` lookups,
    # the metadata SELECT (whose `information_schema.columns` `numeric_*` columns invoke the slow
    # per-column `_pg_numeric_*` functions), and even the `BEGIN` opening a scoping transaction —
    # inherits a short role/server default that some hosted/pooled Postgres set, which cancels the
    # statement with QueryCanceled mid-discovery. Session, not LOCAL: the connection is autocommit,
    # so a LOCAL timeout has nothing to bind to and a scoping transaction's own `BEGIN` would itself
    # run under the short default. Best-effort: engines without statement_timeout (e.g. DuckDB)
    # reject the SET, so clear any aborted transaction and fall back to the default. A genuine
    # connection drop/limit (mirrors `_schemas_from_conn`) fails this statement too, and rolling
    # that back raises a misleading "the connection is lost" that buries the real cause — re-raise
    # instead so the discovery retry recovers on a fresh connection.
    try:
        cursor.execute(
            sql.SQL("SET statement_timeout = {timeout}").format(timeout=sql.Literal(METADATA_STATEMENT_TIMEOUT_MS))
        )
    except psycopg.Error as e:
        if _is_connection_dropped_error(e) or _is_connection_limit_error(e):
            raise
        cursor.connection.rollback()

    is_mat_view_query = sql.SQL(
        "select {table} in (select matviewname from pg_matviews where schemaname = {schema}) as res"
    ).format(schema=sql.Literal(schema), table=sql.Literal(table_name))
    is_mat_view_res = cursor.execute(is_mat_view_query).fetchone()
    is_mat_view = is_mat_view_res is not None and is_mat_view_res[0] is True
    is_view = False
    if not is_mat_view:
        is_view_query = sql.SQL(
            "select {table} in (select viewname from pg_views where schemaname = {schema}) as res"
        ).format(schema=sql.Literal(schema), table=sql.Literal(table_name))
        is_view_res = cursor.execute(is_view_query).fetchone()
        is_view = is_view_res is not None and is_view_res[0] is True

    if is_mat_view:
        # Table is a materialised view, column info doesn't exist in information_schema.columns
        query = sql.SQL("""
            SELECT
                a.attname AS column_name,
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                NOT a.attnotnull AS is_nullable,
                CASE
                    WHEN t.typcategory = 'N' THEN
                        CASE
                            WHEN a.atttypmod = -1 THEN NULL
                            ELSE ((a.atttypmod - 4) >> 16) & 65535
                        END
                    ELSE NULL
                END AS numeric_precision,
                CASE
                    WHEN t.typcategory = 'N' THEN
                        CASE
                            WHEN a.atttypmod = -1 THEN NULL
                            ELSE (a.atttypmod - 4) & 65535
                        END
                    ELSE NULL
                END AS numeric_scale
            FROM pg_attribute a
            JOIN pg_class c ON a.attrelid = c.oid
            JOIN pg_namespace n ON c.relnamespace = n.oid
            JOIN pg_type t ON a.atttypid = t.oid
            WHERE c.relname = {table}
            AND n.nspname = {schema}
            AND a.attnum > 0
            AND NOT a.attisdropped""").format(schema=sql.Literal(schema), table=sql.Literal(table_name))
    else:
        query = sql.SQL("""
            SELECT
                column_name,
                data_type,
                is_nullable,
                numeric_precision,
                numeric_scale
            FROM
                information_schema.columns
            WHERE
                table_schema = {schema}
                AND table_name = {table}""").format(schema=sql.Literal(schema), table=sql.Literal(table_name))

    _explain_query(cursor, query, logger)
    logger.debug(f"Running query: {query.as_string()}")
    cursor.execute(query)
    metadata_rows = cursor.fetchall()

    numeric_data_types = {"numeric", "decimal"}

    # For unconstrained numeric columns (declared as `numeric` with no precision/scale),
    # postgres returns NULL for numeric_precision/numeric_scale in information_schema. Falling
    # back to a static default scale (18) causes the delta column to be created with less scale
    # than the actual data requires, which later breaks merges when a chunk contains values with
    # trailing non-zero digits past that default scale. Probe the actual data for its max used
    # scale so the delta column is sized correctly from the start.
    unconstrained_numeric_columns = [
        name
        for name, data_type, _nullable, _np, numeric_scale_candidate in metadata_rows
        if data_type in numeric_data_types and numeric_scale_candidate is None
    ]
    probed_scales: dict[str, int | None] = {}
    # Alongside scale, we also probe the max integer digits per column so we can size precision
    # to cover BOTH dimensions. Freezing the delta column at `decimal128(38, probed_scale)` when
    # the observed data has `int_digits + scale > 38` would cause later arrow casts to fail — the
    # probe alone cannot protect the integer side because precision is hard-capped at 38 for
    # decimal128.
    probed_int_digits: dict[str, int | None] = {}
    # Only probe when a fresh delta column is about to be created. On incremental syncs the
    # delta column type is already set and probing wastes a full-table aggregation per sync.
    # Skip regular views: `MAX(scale(col))` on a view forces the view definition to execute,
    # which can be arbitrarily expensive for join/aggregate views. Materialized views are
    # already materialized on disk and behave like tables here.
    if unconstrained_numeric_columns and probe_unconstrained_numeric_scale and not is_view:
        try:
            # Own transaction so the 30s `SET LOCAL statement_timeout` below scopes to this
            # aggregation and auto-resets (a self-contained BEGIN/COMMIT under autocommit).
            with cursor.connection.transaction():
                # Scope a short statement_timeout to the probe so a pathologically large table
                # or slow aggregation can't hang schema discovery. Without this the probe would
                # inherit the generous discovery-phase timeout set at the top of `_get_table`,
                # which is deliberately too loose for a full-table aggregation.
                cursor.execute(
                    sql.SQL("SET LOCAL statement_timeout = {timeout}").format(
                        timeout=sql.Literal(30 * 1000)  # 30 seconds
                    )
                )
                # `abs(col)` strips the minus sign before `::text` so negative values don't
                # inflate the measured integer-digit count. `trunc` drops the fractional part;
                # the result is always numeric (never scientific notation), so `length(::text)`
                # is the integer-digit count. Pairs: (MAX(scale), MAX(int_digits)) per column,
                # emitted in the same order as `unconstrained_numeric_columns`.
                select_parts = sql.SQL(", ").join(
                    sql.SQL("MAX(scale({col})), MAX(length(trunc(abs({col}))::text))").format(
                        col=sql.Identifier(col_name)
                    )
                    for col_name in unconstrained_numeric_columns
                )
                probe_query = sql.SQL("SELECT {parts} FROM {table}").format(
                    parts=select_parts,
                    table=sql.Identifier(schema, table_name),
                )
                logger.debug(f"Probing numeric dimensions: {probe_query.as_string()}")
                cursor.execute(probe_query)
                row = cursor.fetchone()
                if row is not None:
                    for i, col_name in enumerate(unconstrained_numeric_columns):
                        probed_scales[col_name] = row[2 * i]
                        probed_int_digits[col_name] = row[2 * i + 1]
        except Exception as e:
            # Probe is best-effort. Fall back to DEFAULT_NUMERIC_SCALE and let the downstream
            # `_process_batch` fallback chain infer the right type at row-fetching time.
            logger.warning(
                "Failed to probe numeric dimensions",
                schema=schema,
                table=table_name,
                error=str(e),
            )
            # `cursor.connection.transaction()` rolls back the BEGIN it opened when the probe
            # raises, but psycopg only logs and swallows a rollback that itself fails (e.g. the
            # client-side deadline above canceled the probe mid-flight) instead of raising —
            # silently leaving the session `InFailedSqlTransaction`. Clear it defensively so every
            # later statement on this connection (the read-replica check, primary key lookup, the
            # actual read) doesn't fail as a downstream symptom of this best-effort probe.
            try:
                cursor.connection.rollback()
            except Exception:
                pass

    columns = []
    for name, data_type, nullable, numeric_precision_candidate, numeric_scale_candidate in metadata_rows:
        if data_type in numeric_data_types:
            if numeric_scale_candidate is not None:
                # Constrained `NUMERIC(p, s)`: trust the declared precision and scale directly.
                numeric_precision = numeric_precision_candidate or DEFAULT_NUMERIC_PRECISION
                numeric_scale = numeric_scale_candidate
            else:
                probed_scale = probed_scales.get(name)
                probed_int = probed_int_digits.get(name)
                # Intentionally fall back to DEFAULT_NUMERIC_SCALE when probed_scale is 0 or
                # missing. A scale of 0 means every row we saw today happens to be integer-valued,
                # but the source column is declared as unconstrained `numeric` — meaning the schema
                # makes no scale promise. Freezing the delta column at scale=0 based on a transient
                # all-integer snapshot would reintroduce this PR's original bug the moment a future
                # sync sees a fractional value. DEFAULT_NUMERIC_SCALE leaves room for that future.
                if probed_scale is not None and probed_scale > 0:
                    # MAX_NUMERIC_SCALE bounds the scale we're willing to write into delta.
                    effective_scale = min(probed_scale, MAX_NUMERIC_SCALE)
                    # Precision must cover BOTH integer digits and scale — if `int_digits +
                    # effective_scale` fits within the decimal128 budget (38), keep precision at
                    # 38 to leave maximum integer headroom for future rows. Otherwise escalate
                    # precision past 38 so `build_pyarrow_decimal_type` promotes the column to
                    # decimal256. That column will then be collapsed to `string` at delta write
                    # time (see `ensure_delta_compatible_arrow_schema` in dlt's deltalake libs) —
                    # a known fidelity loss that's preferable to silently truncating either
                    # integer digits (undersized precision) or fractional digits (undersized
                    # scale).
                    total_needed = (probed_int or 0) + effective_scale
                    if total_needed <= DEFAULT_NUMERIC_PRECISION:
                        numeric_precision = DEFAULT_NUMERIC_PRECISION
                    else:
                        numeric_precision = total_needed
                        logger.warning(
                            "Unconstrained numeric column exceeds decimal128 budget; "
                            "will be stored as string in delta to preserve fidelity",
                            schema=schema,
                            table=table_name,
                            column=name,
                            total_digits_needed=total_needed,
                            integer_digits=probed_int,
                            scale=effective_scale,
                            decimal128_budget=DEFAULT_NUMERIC_PRECISION,
                        )
                    numeric_scale = effective_scale
                else:
                    numeric_precision = DEFAULT_NUMERIC_PRECISION
                    numeric_scale = DEFAULT_NUMERIC_SCALE
        else:
            numeric_precision = None
            numeric_scale = None

        columns.append(
            PostgreSQLColumn(
                name=name,
                data_type=data_type,
                nullable=nullable,
                numeric_precision=numeric_precision,
                numeric_scale=numeric_scale,
            )
        )

    table_type: Literal["materialized_view", "view", "table"] = "table"
    if is_mat_view:
        table_type = "materialized_view"
    elif is_view:
        table_type = "view"

    return Table(name=table_name, parents=(schema,), columns=columns, type=table_type)


@contextmanager
def _tunnel_with_handshake_translation(
    tunnel: Callable[[], _GeneratorContextManager[tuple[str, int]]],
) -> Iterator[tuple[str, int]]:
    """Enter `tunnel()`, translating a bare paramiko handshake EOFError into a classifiable message.

    The `yield` sits outside the `except` so a failure raised by the body can never be
    misattributed to the tunnel handshake.
    """
    with ExitStack() as stack:
        try:
            host, port = stack.enter_context(tunnel())
        except EOFError as e:
            raise Exception(_SSH_HANDSHAKE_EOF_ERROR) from e
        yield host, port


def postgres_source(
    tunnel: Callable[[], _GeneratorContextManager[tuple[str, int]]],
    user: str,
    password: str,
    database: str,
    sslmode: str,
    schema: str,
    table_names: list[str],
    should_use_incremental_field: bool,
    logger: FilteringBoundLogger,
    db_incremental_field_last_value: Optional[Any],
    chunk_size_override: Optional[int] = None,
    team_id: Optional[int] = None,
    incremental_field: Optional[str] = None,
    incremental_field_type: Optional[IncrementalFieldType] = None,
    require_ssl: bool = False,
    tls: TLSOptions | None = None,
    is_initial_sync: bool = False,
    enabled_columns: Optional[list[str]] = None,
    row_filters: Optional[list[ValidatedRowFilter]] = None,
    is_xmin: bool = False,
    xmin_cursor: Optional[SourceCursorManager[XminCursor]] = None,
    activity_attempt: int = 1,
    worker_deaths: int = 0,
    resumable_source_manager: Optional[ResumableSourceManager[KeysetResumeState]] = None,
) -> SourceResponse:
    table_name = table_names[0]
    if not table_name:
        raise ValueError("Table name is missing")

    effective_sslmode = _get_sslmode(require_ssl)

    def _resolve_projection(
        full_table: Table[PostgreSQLColumn], primary_keys: list[str] | None
    ) -> TableProjection[PostgreSQLColumn]:
        return resolve_table_projection(
            full_table,
            enabled_columns=enabled_columns,
            primary_keys=primary_keys,
            incremental_field=incremental_field,
        )

    with _tunnel_with_handshake_translation(tunnel) as (host, port):

        def _open_setup_connection() -> psycopg.Connection:
            try:
                conn = _open_connection(
                    team_id=team_id,
                    tls=tls,
                    host=host,
                    port=port,
                    dbname=database,
                    user=user,
                    password=password,
                    sslmode=effective_sslmode,
                    connect_timeout=15,
                    sslrootcert="/tmp/no.txt",
                    sslcert="/tmp/no.txt",
                    sslkey="/tmp/no.txt",
                    **_TCP_LIVENESS_KWARGS,
                    options=FORCE_UTF8_CLIENT_ENCODING,
                )
            except psycopg.OperationalError as e:
                if (
                    require_ssl
                    and "SSL" in str(e)
                    and not _is_invalid_ssl_negotiation_response(e)
                    and not _is_certificate_rejection(e)
                    and not _is_connection_dropped_error(e)
                ):
                    raise SSLRequiredError(
                        "SSL/TLS connection is required but your database does not support it. "
                        "Please enable SSL/TLS on your PostgreSQL server or contact your database administrator."
                    ) from e
                raise

            # Autocommit so each best-effort probe is its own transaction: one that fails — a
            # read-replica recovery conflict on a slow COUNT(*), or syntax the source rejects like
            # TABLESAMPLE on CockroachDB — can't poison the rest. Replaces the per-probe savepoints.
            conn.autocommit = True
            conn.cursor_factory = deadline_cursor_factory(SETUP_STATEMENT_CLIENT_DEADLINE_SECONDS)
            return conn

        # A hot-standby recovery conflict ("conflict with recovery") cancels or terminates the probe
        # mid-flight, so autocommit alone can't isolate it — the connection is left unusable and
        # every subsequent probe on it fails too. Reconnect and retry the metadata probes a bounded
        # number of times with backoff, mirroring how the read loop recovers from the same conflict.
        # Only once the conflicts are sustained do we raise the non-retryable
        # "successive SerializationFailure errors" abort the read path already uses, rather than
        # letting Temporal re-run setup straight back into the same wall.
        setup_recovery_conflicts = 0
        setup_connection_dropped_errors = 0
        # Captured once at sync start on the row-serving connection (see `_capture_xmin_ceiling`).
        # Re-derived on each setup retry, which is harmless — a later ceiling just reads a slightly
        # wider window. Staged on `xmin_cursor` below, and persisted only once the run's rows are durable.
        xmin_bounds: XminBounds | None = None
        stored_xmin = xmin_cursor.load() if xmin_cursor is not None else None
        while True:
            # Opening the setup connection can itself hit a transient drop ("server closed the
            # connection unexpectedly", idle cull, failover) — the same class of error the read
            # path already recovers from. Retry the connect in-process with bounded backoff,
            # mirroring `offset_chunking`, so a momentary blip during setup doesn't fail the whole
            # activity. Permanent errors (auth failures, SSL-required) re-raise immediately.
            connection = _connect_with_dropped_retry(_open_setup_connection, logger)
            try:
                with connection:
                    with connection.cursor() as cursor:
                        logger.debug("Getting table types...")
                        # Only probe the actual data for numeric scale when a fresh delta column is
                        # about to be created — either a first-ever sync or a post-reset full scan
                        # (watermark cleared). On normal incremental syncs the delta column already
                        # exists, so probing would be a wasted full-table aggregation. Mirrors the
                        # `is_initial_sync or full_table_scan` gating used a few lines below for
                        # partitioned-table row estimation.
                        fresh_schema_being_created = is_initial_sync or db_incremental_field_last_value is None
                        full_table = _get_table(
                            cursor,
                            schema,
                            table_name,
                            logger,
                            probe_unconstrained_numeric_scale=fresh_schema_being_created,
                        )

                        # Session, not LOCAL: under autocommit a LOCAL timeout has no transaction to bind to.
                        # Best-effort: some Postgres-compatible engines and poolers reject `SET
                        # statement_timeout` with FeatureNotSupported, so fall back to the source's
                        # default rather than failing the whole sync — mirroring the metadata-probe
                        # sites in `_get_table`/`_get_columns_for_tables`. A genuine connection
                        # drop/limit stringifies differently and re-raises so the setup retry recovers
                        # on a fresh connection instead of silently losing the timeout guard.
                        try:
                            cursor.execute(
                                sql.SQL("SET statement_timeout = {timeout}").format(
                                    timeout=sql.Literal(1000 * 60 * 10)  # 10 mins
                                )
                            )
                        except psycopg.Error as e:
                            if _is_connection_dropped_error(e) or _is_connection_limit_error(e):
                                raise
                            logger.debug(f"Source does not support setting statement_timeout; using its default: {e}")

                        # Capture the xmin ceiling on this row-serving connection before streaming.
                        if is_xmin:
                            xmin_bounds = _capture_xmin_ceiling(
                                cursor,
                                stored_xmin.ceiling_xid if stored_xmin is not None else None,
                                stored_xmin.num_wraparound if stored_xmin is not None else None,
                                logger,
                            )

                        try:
                            logger.debug("Checking if source is a read replica...")
                            using_read_replica = _is_read_replica(cursor)
                            logger.debug(f"using_read_replica = {using_read_replica}")
                            # DuckDB/duckgres-backed Postgres-wire engines don't implement
                            # `DECLARE CURSOR` (or the `pg_catalog.pg_cursors` check psycopg's
                            # ServerCursor runs before it), so `get_rows` must skip the
                            # server-side cursor read path against them.
                            is_duckdb = _is_duckdb_connection(cursor)
                            logger.debug(f"is_duckdb = {is_duckdb}")
                            logger.debug("Getting primary keys...")
                            primary_keys = _get_primary_keys(cursor, schema, table_name, logger)
                            if primary_keys:
                                logger.debug(f"Found primary keys: {primary_keys}")

                            # Fallback on checking for an `id` field on the table. Resolve the PKs
                            # before building queries so chunk-size sampling and the actual reader
                            # project the same columns.
                            used_id_pk_fallback = False
                            if primary_keys is None and "id" in full_table:
                                logger.debug("Falling back to ['id'] for primary keys...")
                                primary_keys = ["id"]
                                used_id_pk_fallback = True

                            # xmin reads deltas and relies on an idempotent upsert to dedupe a
                            # re-read window after a crash, so it requires a primary key.
                            if is_xmin and not primary_keys:
                                raise XminUnsupportedError(
                                    f"Table {schema}.{table_name} has no primary key, which xmin replication "
                                    "requires. Add a primary key or choose a different sync type."
                                )

                            # Project both the Arrow schema and the SELECT clause so the cursor's row shape
                            # matches what downstream consumers expect.
                            setup_projection = _resolve_projection(full_table, primary_keys)
                            logger.debug(f"Source schema: {setup_projection.table.to_arrow_schema()}")

                            inner_query_with_limit = _build_query(
                                schema,
                                table_name,
                                should_use_incremental_field,
                                setup_projection.table.type,
                                incremental_field,
                                incremental_field_type,
                                db_incremental_field_last_value,
                                add_sampling=True,
                                sample_percent=_size_sample_percent(
                                    _estimated_row_count(cursor, schema, table_name, logger)
                                ),
                                enabled_columns=setup_projection.enabled_columns,
                                primary_keys=primary_keys,
                                xmin_bounds=xmin_bounds,
                            )

                            count_query = _build_count_query(
                                schema,
                                table_name,
                                should_use_incremental_field,
                                incremental_field,
                                incremental_field_type,
                                db_incremental_field_last_value,
                                xmin_bounds=xmin_bounds,
                            )

                            logger.debug("Checking if table is partitioned...")
                            is_partitioned = False
                            parent_primary_key: list[str] | None = None
                            child_partitions: list = []
                            try:
                                is_partitioned = _is_partitioned_table(cursor, schema, table_name)
                                if is_partitioned:
                                    child_partitions = list_child_partitions(cursor, schema, table_name)
                                    parent_primary_key = _parent_primary_key(cursor, schema, table_name)
                            except Exception as e:
                                logger.debug(f"Partition detection failed: {e}")

                            # A single global ceiling can't span a partitioned parent's independent
                            # per-partition xid spaces, so xmin is refused on parents (and hidden in
                            # discovery for them). Partition/window chunking below is gated on
                            # `should_use_incremental_field`, which is False for xmin, so xmin always
                            # takes the non-partitioned single-cursor path.
                            if is_xmin and is_partitioned:
                                raise XminUnsupportedError(
                                    f"Table {schema}.{table_name} is a partitioned parent, which xmin replication "
                                    "does not support. Choose a different sync type."
                                )
                            logger.debug("Getting table chunk size...")
                            if chunk_size_override is not None:
                                chunking = _TableChunking(
                                    batch_rows=chunk_size_override, fetch_rows=chunk_size_override
                                )
                                logger.debug(f"Using chunk_size_override: {chunk_size_override}")
                            else:
                                chunking = _get_table_chunk_size(cursor, inner_query_with_limit, logger)
                            chunk_size = chunking.batch_rows
                            fetch_page_rows = chunking.fetch_rows

                            logger.debug("Getting rows to sync...")
                            # For partitioned tables without an incremental cursor (initial
                            # sync, re-sync, or non-incremental), use pg_class.reltuples
                            # estimate to avoid scanning all partitions with a COUNT(*).
                            # `is_initial_sync` only reflects the first-ever sync; a forced
                            # re-sync keeps initial_sync_complete=True but still scans the
                            # whole table, so we gate on the filter actually being a full
                            # scan (no incremental cursor value).
                            rows_to_sync: int | None = None
                            full_table_scan = db_incremental_field_last_value is None
                            if is_partitioned and (is_initial_sync or full_table_scan):
                                try:
                                    logger.debug(
                                        f"Partitioned table detected (is_initial_sync={is_initial_sync}, "
                                        f"full_table_scan={full_table_scan}), using estimated row count"
                                    )
                                    rows_to_sync = _get_estimated_row_count_for_partitioned_table(
                                        cursor, schema, table_name, logger
                                    )
                                except Exception as e:
                                    logger.debug(f"Estimated row count failed, falling back to exact count: {e}")
                            if rows_to_sync is None:
                                rows_to_sync = _get_rows_to_sync(
                                    cursor,
                                    count_query,
                                    logger,
                                    should_use_incremental_field=should_use_incremental_field,
                                    # The estimate covers the full table, so it stands in only
                                    # for a count of the full table.
                                    estimate_on_timeout=(
                                        (lambda: _estimated_row_count(cursor, schema, table_name, logger))
                                        if xmin_bounds is None
                                        else None
                                    ),
                                )

                            if _role_subject_to_rls(cursor, schema, table_name, logger):
                                logger.warning(
                                    f"Row-level security is active for the sync role on {schema}.{table_name} "
                                    f"(rows visible to this sync: {rows_to_sync}). Grant the role BYPASSRLS "
                                    f"or a permissive policy if it should see all rows."
                                )

                            logger.debug("Getting partition settings...")
                            partition_settings = (
                                _get_partition_settings(
                                    cursor, schema, table_name, logger, is_partitioned=is_partitioned
                                )
                                if should_use_incremental_field
                                else None
                            )

                            # Bounded date/numeric window chunking for partitioned parents keeps
                            # each query small so statement_timeout stays comfortable and partition
                            # pruning can drop empty partitions server-side. Non-partitioned tables
                            # continue through the legacy single-cursor path below.
                            use_window_chunking = (
                                is_partitioned
                                and should_use_incremental_field
                                and is_supported_incremental_type_for_window(incremental_field_type)
                            )
                            # When the parent is range-partitioned on the incremental field, we can
                            # query each child relation directly instead of routing through the parent
                            # and forcing the planner to Append + sort across all children. One cursor
                            # per child = no cross-partition merge sort, trivial pruning, and child-sized
                            # query plans that fit comfortably under statement_timeout.
                            use_per_partition_chunking = False
                            if use_window_chunking and child_partitions:
                                try:
                                    partition_strategy = get_partition_strategy(cursor, schema, table_name)
                                except Exception as e:
                                    partition_strategy = None
                                    logger.debug(f"Partition strategy detection failed: {e}")
                                use_per_partition_chunking = (
                                    partition_strategy is not None
                                    and partition_strategy.strategy == "r"
                                    and incremental_field is not None
                                    and incremental_field in partition_strategy.key_columns
                                )
                            logger.debug(
                                f"Postgres read strategy: use_window_chunking={use_window_chunking}, "
                                f"use_per_partition_chunking={use_per_partition_chunking}, "
                                f"child_partitions={len(child_partitions)}"
                            )

                            has_duplicate_primary_keys = False
                            if used_id_pk_fallback:
                                logger.debug("Checking duplicate primary keys...")
                                try:
                                    has_duplicate_primary_keys = _has_duplicate_primary_keys(
                                        cursor, schema, table_name, primary_keys, logger
                                    )
                                except psycopg.errors.QueryCanceled as e:
                                    # Surface a message about the assumed `id` primary key rather than
                                    # falling through to the generic incremental-field timeout below.
                                    raise _pk_uniqueness_probe_timeout_error() from e
                        except psycopg.errors.QueryCanceled:
                            if should_use_incremental_field:
                                raise QueryTimeoutException(
                                    f"10 min timeout statement reached. Please ensure your incremental field ({incremental_field}) has an appropriate index created"
                                )
                            raise
                        except Exception:
                            raise

                    # If a transient drop killed the connection during one of the best-effort
                    # savepoint probes above, the implicit commit on `with connection:` exit would
                    # otherwise raise a misleading "Explicit commit() forbidden within a Transaction
                    # context" (psycopg leaves the transaction-nesting counter incremented when it
                    # tears a savepoint down on a no-longer-OK connection). Surface the real,
                    # retryable dropped-connection error instead.
                    _raise_if_setup_connection_broken(connection)
                break
            except (psycopg.errors.SerializationFailure, psycopg.errors.QueryCanceled) as e:
                # A hot-standby recovery conflict surfaces as either SerializationFailure (the
                # transaction was aborted — "terminating connection due to conflict with recovery")
                # or QueryCanceled (the statement was canceled — "canceling statement due to conflict
                # with recovery", e.g. a replica reconnect) depending on the conflict and the server.
                # Both are the same transient condition and recover on reconnect. Any other
                # QueryCanceled here is a statement_timeout and must re-raise. QueryCanceled subclasses
                # OperationalError, so this clause must precede the connection-dropped handler below.
                if "conflict with recovery" not in "".join(e.args):
                    raise
                # Connection is dead; close defensively before reconnecting.
                _safe_close_connection(connection)
                setup_recovery_conflicts += 1
                if setup_recovery_conflicts >= _MAX_SETUP_RECOVERY_CONFLICT_RETRIES:
                    raise _recovery_conflict_abort_error(setup_recovery_conflicts) from e
                logger.debug(
                    f"Recovery conflict during table setup ({e}). Reconnecting and retrying "
                    f"(attempt {setup_recovery_conflicts}/{_MAX_SETUP_RECOVERY_CONFLICT_RETRIES})"
                )
                time.sleep(min(2 * setup_recovery_conflicts, 30))
            except _CONNECTION_DROPPED_ERROR_TYPES as e:
                # A transient drop *during* the metadata probes (e.g. a Supavisor pooler "DbHandler
                # exited" or a libpq "server closed the connection unexpectedly" while running
                # `_get_table`) leaves the connection dead. `_connect_with_dropped_retry` only guards
                # the initial connect, so without this the probe-time drop escapes and fails the
                # whole activity. Reconnect and retry the probes in-process with bounded backoff,
                # mirroring the recovery-conflict handler above and the read path's offset-chunking
                # recovery. Permanent errors (auth failures, SSL-required, genuine XX000 internal
                # errors) aren't connection drops, so they re-raise immediately.
                if not _is_connection_dropped_error(e):
                    raise
                _safe_close_connection(connection)
                setup_connection_dropped_errors += 1
                if setup_connection_dropped_errors >= _MAX_SETUP_CONNECTION_DROPPED_RETRIES:
                    raise
                logger.debug(
                    f"Connection dropped during table setup ({e}). Reconnecting and retrying "
                    f"(attempt {setup_connection_dropped_errors}/{_MAX_SETUP_CONNECTION_DROPPED_RETRIES})"
                )
                time.sleep(min(2 * setup_connection_dropped_errors, 30))

    # Resolved here, in setup scope, so the read path and the `SourceResponse` below cannot disagree
    # about whether this run seeks or checkpoints.
    keyset = resolve_postgres_keyset(
        primary_keys=primary_keys,
        arrow_schema=setup_projection.table.to_arrow_schema(),
        used_id_pk_fallback=used_id_pk_fallback,
        has_duplicate_primary_keys=has_duplicate_primary_keys,
        is_partitioned=is_partitioned,
        parent_primary_key=parent_primary_key,
        should_use_incremental_field=should_use_incremental_field,
        is_xmin=xmin_bounds is not None,
        is_duckdb=is_duckdb,
        full_table=full_table,
    )
    if keyset.reason is not None:
        # Logged for every run that can't checkpoint, so the ineligible share and its breakdown by
        # reason stay measurable.
        logger.info(f"Postgres keyset resume unavailable: reason={keyset.reason}")
    if is_partitioned and keyset.columns is not None:
        # Each page merges every child's key index, so page cost grows with the child count.
        logger.info(f"Partitioned parent reads by keyset seek: child_partitions={len(child_partitions)}")

    # Every full load over a seekable key pages by keyset, which lets a drained worker resume rather
    # than restart the read. It also avoids the read-replica failure of a server cursor: the cursor
    # idles in an open transaction through every Delta merge, and a replica that cancels reads during
    # that idle kills each attempt at the same place. Seeking pages in autocommit, so nothing idles
    # and a conflict resumes at the last key.
    takes_keyset_path = keyset.columns is not None
    can_checkpoint = resumable_source_manager is not None and keyset.checkpointable

    def keyset_resume_key(key_length: int) -> tuple[Any, ...] | None:
        if not can_checkpoint or resumable_source_manager is None or not resumable_source_manager.can_resume():
            return None
        resume_key = keyset_last_key(resumable_source_manager.load_state(), key_length=key_length)
        if resume_key is not None:
            logger.debug(f"Postgres keyset resume: {keyset.columns} > {resume_key}")
        return resume_key

    def keyset_checkpoint(last_key: tuple[Any, ...]) -> None:
        if can_checkpoint and resumable_source_manager is not None:
            resumable_source_manager.save_state(keyset_state(last_key))

    def get_rows(chunk_size: int) -> Iterator[Any]:
        binary_reporter = BinaryColumnReporter(logger)
        with _tunnel_with_handshake_translation(tunnel) as (host, port):
            cursor_factory = psycopg.ServerCursor if not using_read_replica and not is_duckdb else None

            def get_connection() -> psycopg.Connection:
                try:
                    connection = _open_connection(
                        team_id=team_id,
                        tls=tls,
                        host=host,
                        port=port,
                        dbname=database,
                        user=user,
                        password=password,
                        sslmode=effective_sslmode,
                        connect_timeout=15,
                        sslrootcert="/tmp/no.txt",
                        sslcert="/tmp/no.txt",
                        sslkey="/tmp/no.txt",
                        cursor_factory=cursor_factory,
                        **_TCP_LIVENESS_KWARGS,
                        options=FORCE_UTF8_CLIENT_ENCODING,
                    )
                except psycopg.OperationalError as e:
                    if (
                        require_ssl
                        and "SSL" in str(e)
                        and not _is_invalid_ssl_negotiation_response(e)
                        and not _is_certificate_rejection(e)
                        and not _is_connection_dropped_error(e)
                    ):
                        raise SSLRequiredError(
                            "SSL/TLS connection is required but your database does not support it. "
                            "Please enable SSL/TLS on your PostgreSQL server or contact your database administrator."
                        ) from e
                    raise
                connection.adapters.register_loader("json", JsonAsStringLoader)
                connection.adapters.register_loader("jsonb", JsonAsStringLoader)
                connection.adapters.register_loader("int4range", RangeAsStringLoader)
                connection.adapters.register_loader("int8range", RangeAsStringLoader)
                connection.adapters.register_loader("numrange", RangeAsStringLoader)
                connection.adapters.register_loader("tsrange", RangeAsStringLoader)
                connection.adapters.register_loader("tstzrange", RangeAsStringLoader)
                connection.adapters.register_loader("daterange", RangeAsStringLoader)
                connection.adapters.register_loader("date", SafeDateLoader)
                connection.adapters.register_loader("timestamp", SafeTimestampLoader)
                connection.adapters.register_loader("timestamptz", SafeTimestamptzLoader)
                connection.adapters.register_loader("time", SafeTimeLoader)
                connection.adapters.register_loader("timetz", SafeTimetzLoader)
                connection.adapters.register_loader("inet", NetworkAsStringLoader)
                connection.adapters.register_loader("cidr", NetworkAsStringLoader)
                connection.adapters.register_loader("text", LenientTextLoader)
                connection.adapters.register_loader("varchar", LenientTextLoader)
                connection.adapters.register_loader("bpchar", LenientTextLoader)
                connection.adapters.register_loader("name", LenientTextLoader)
                # Bump statement_timeout for the streaming connection. A server
                # cursor FETCH inherits the session statement_timeout, and on
                # wide/partitioned scans the source's default (often 30-60s)
                # kills the fetch before rows come back.
                #
                # Also pin DateStyle to ISO so text-mode date/timestamp values always
                # arrive as YYYY-MM-DD regardless of the server's configured DateStyle.
                # A non-ISO source (e.g. German/SQL/Postgres styles) would otherwise send
                # "04/01/2022" or "15.01.2024", which the Safe*Loaders can't parse.
                connection.server_cursor_factory = _STREAM_SERVER_CURSOR
                try:
                    # Use psycopg.Cursor directly to bypass cursor_factory (which may be
                    # ServerCursor and requires a `name` arg, breaking an unnamed cursor()).
                    with (
                        client_side_deadline(connection, STREAM_SESSION_SETUP_CLIENT_DEADLINE_SECONDS),
                        UserServerCursor(connection) as setup_cursor,
                    ):
                        setup_cursor.execute(sql.SQL("SET DateStyle TO 'ISO, MDY'"))
                        setup_cursor.execute(
                            sql.SQL("SET statement_timeout = {timeout}").format(
                                timeout=sql.Literal(SYNC_STATEMENT_TIMEOUT_MS)
                            )
                        )
                except ClientDeadlineExceededError:
                    # A server that does not answer a `SET` does not answer the read either.
                    _safe_close_connection(connection)
                    raise
                except Exception as e:
                    logger.debug(f"Failed to set statement_timeout on sync connection: {e}")
                # The SET above opens an implicit transaction in psycopg's default
                # non-autocommit mode, leaving the connection INTRANS. Commit so the
                # connection is returned IDLE: callers that flip on autocommit (offset
                # chunking) would otherwise hit "can't change autocommit state:
                # connection in transaction". SET statement_timeout has session scope,
                # so committing preserves it.
                try:
                    with client_side_deadline(connection, STREAM_SESSION_SETUP_CLIENT_DEADLINE_SECONDS):
                        connection.commit()
                except ClientDeadlineExceededError:
                    _safe_close_connection(connection)
                    raise
                return connection

            def refreshed_projection() -> TableProjection[PostgreSQLColumn]:
                """Re-read the catalog on a streaming connection, right before the read query.

                A probe that fails keeps the setup projection, which is where this read would
                have started anyway. See `resolve_table_projection` for why the read resolves
                again. This costs one connect per sync, because every read path below builds its
                query before it opens a connection of its own.
                """
                try:
                    with _connect_with_dropped_retry(get_connection, logger) as probe_connection:
                        # `get_connection` may bind ServerCursor as the factory, which needs a
                        # name, so take an unnamed client cursor directly.
                        with (
                            client_side_deadline(probe_connection, STREAM_STATEMENT_CLIENT_DEADLINE_SECONDS),
                            UserServerCursor(probe_connection) as probe_cursor,
                        ):
                            fresh_table = _get_table(probe_cursor, schema, table_name, logger)
                except Exception as e:
                    logger.debug(f"Could not re-read the catalog before streaming: {e}", exc_info=e)
                    return setup_projection
                return _resolve_projection(fresh_table, primary_keys)

            read_projection = refreshed_projection()
            arrow_schema = read_projection.table.to_arrow_schema()
            if xmin_bounds is not None:
                # The forced `_ph_xmin` projection isn't part of the discovered columns, so add it
                # to the Arrow schema (as the leading field, matching the SELECT) for a clean zip.
                arrow_schema = arrow_schema.insert(0, pa.field(XMIN_PROJECTED_COLUMN, pa.int64(), nullable=False))

            def offset_chunking(
                offset: int,
                chunk_size: int,
                *,
                from_recovery_conflict: bool = False,
                keyset_primary_keys: list[str] | None = None,
                checkpoint: Callable[[tuple[Any, ...]], None] | None = None,
                initial_last_key: tuple[Any, ...] | None = None,
            ):
                # If the db is a read replica and we're running into `conflict with recovery errors,
                # we create a new query for each chunk. This is due to how the primary replicates
                # over, we often run into errors when vacuums are happening.
                #
                # `keyset_primary_keys` pages by seeking past the last key read instead of by OFFSET,
                # for a read whose own query orders nothing (see `_build_keyset_query`).
                if keyset_primary_keys is not None:
                    logger.debug(
                        f"Using keyset chunking to read from read replica. keys = {keyset_primary_keys}, "
                        f"chunk_size = {chunk_size}"
                    )
                else:
                    logger.debug(
                        f"Using offset chunking to read from read replica. offset = {offset}, chunk_size = {chunk_size}"
                    )

                query = _build_query(
                    schema,
                    table_name,
                    should_use_incremental_field,
                    read_projection.table.type,
                    incremental_field,
                    incremental_field_type,
                    db_incremental_field_last_value,
                    enabled_columns=read_projection.enabled_columns,
                    primary_keys=primary_keys,
                    row_filters=row_filters,
                    xmin_bounds=xmin_bounds,
                    offset_paging_keys=primary_keys,
                )

                last_key: tuple[Any, ...] | None = initial_last_key
                # An xmin read leads its seek with the cursor, which comes back under the projected
                # alias rather than a column name, so the two lists differ for it.
                keyset_result_columns: list[str] = []
                if keyset_primary_keys is not None:
                    keyset_result_columns = (
                        [XMIN_PROJECTED_COLUMN, *keyset_primary_keys]
                        if xmin_bounds is not None
                        else keyset_primary_keys
                    )

                def build_page_query(limit: int) -> sql.Composed:
                    if keyset_primary_keys is not None:
                        page = _build_keyset_query(
                            schema,
                            table_name,
                            keyset_primary_keys,
                            last_key,
                            incremental_field=incremental_field,
                            enabled_columns=read_projection.enabled_columns,
                            row_filters=row_filters,
                            xmin_bounds=xmin_bounds,
                        )
                        return page + sql.SQL(" LIMIT {limit}").format(limit=sql.Literal(limit))
                    return query + sql.SQL(" LIMIT {limit} OFFSET {offset}").format(
                        limit=sql.Literal(limit),
                        offset=sql.Literal(offset),
                    )

                # The most rows one page may ask for. A sustained recovery conflict shrinks it.
                page_limit = chunk_size
                successive_errors = 0
                successive_conn_errors = 0
                floor_retries = 0
                lock_retries = 0
                plan_checked = False
                # Open lazily inside the loop so a recovery conflict (or connection drop) raised by
                # the connect itself is caught by the handlers below. A hot standby can cancel the
                # connection's own startup with "conflict with recovery" when we reconnect
                # mid-recovery — opening outside the loop let that escape the whole fallback even
                # though it's the same transient condition the loop already retries.
                connection: psycopg.Connection | None = None
                column_names: list[str] = []

                def handle_recovery_conflict(e: BaseException) -> None:
                    # Shared bookkeeping for a recovery conflict hit either while reading a chunk
                    # (SerializationFailure) or while (re)connecting for one (the standby cancels the
                    # connection's own startup). Shrink the chunk toward the floor first; only once
                    # stuck at the floor count down to the non-retryable abort.
                    nonlocal page_limit, successive_errors, floor_retries
                    successive_errors += 1
                    reduced_page_limit = _next_recovery_conflict_chunk_size(page_limit, successive_errors)
                    if reduced_page_limit < page_limit:
                        page_limit = reduced_page_limit
                        logger.debug(f"Reducing chunk size to {page_limit} to reduce load on read replica")
                        floor_retries = 0
                    elif page_limit <= _MIN_RECOVERY_CONFLICT_CHUNK_SIZE:
                        floor_retries += 1
                        if floor_retries >= _MAX_READ_RECOVERY_CONFLICT_RETRIES:
                            _safe_close_connection(connection)
                            raise _recovery_conflict_abort_error(floor_retries) from e
                    time.sleep(min(2 * successive_errors, 30))

                def keyset_key_of(row: tuple[Any, ...]) -> tuple[Any, ...]:
                    return checked_keyset_key(
                        tuple(row[column_names.index(key)] for key in keyset_result_columns),
                        keyset_result_columns,
                    )

                def fetch_page(requested_rows: int) -> list[tuple[Any, ...]]:
                    """Read the next page and move the read position past it. Empty at the end."""
                    nonlocal connection, last_key, offset, column_names, plan_checked
                    nonlocal successive_errors, successive_conn_errors, floor_retries, lock_retries
                    while True:
                        try:
                            if connection is None or connection.closed:
                                logger.debug("Opening Postgres connection for offset chunking...")
                                connection = get_connection()
                                # Autocommit so each LIMIT/OFFSET query runs as its own statement and no
                                # transaction stays open across the slow delta-merge that happens between
                                # yields. A held transaction is what gets the backend culled by
                                # idle_in_transaction_session_timeout, producing the "server conn
                                # crashed?" ProtocolViolation on the next fetch.
                                connection.autocommit = True

                            # Use psycopg.Cursor directly to bypass cursor_factory: on a
                            # non-read-replica source it is ServerCursor (set in get_rows),
                            # which requires a `name` and makes an unnamed connection.cursor()
                            # raise "ServerCursor.__init__() missing 1 required positional
                            # argument: 'name'". This LIMIT/OFFSET fetchall path wants an
                            # unnamed client cursor.
                            with UserServerCursor(connection) as cursor:
                                query_with_limit_sql = build_page_query(min(requested_rows, page_limit))
                                logger.debug(f"Postgres query: {query_with_limit_sql}")
                                # Check the first page that actually seeks. Page 1 carries no `key >`
                                # predicate, so its plan says nothing about how the walk behaves.
                                if keyset_primary_keys is not None and last_key is not None and not plan_checked:
                                    plan_checked = True
                                    _check_keyset_page_plan(cursor, query_with_limit_sql, logger)
                                # A client cursor reads the full page inside `execute`.
                                with client_side_deadline(connection, STREAM_STATEMENT_CLIENT_DEADLINE_SECONDS):
                                    cursor.execute(query_with_limit_sql)

                                page_columns = [column.name for column in cursor.description or []]
                                rows: list[tuple[Any, ...]] = cursor.fetchall()

                            if not rows:
                                return []

                            if not column_names:
                                column_names = page_columns
                            elif page_columns != column_names:
                                # One batch can hold rows from several pages, and it reads every row
                                # with the columns of the first page.
                                positions = [
                                    page_columns.index(name) if name in page_columns else None for name in column_names
                                ]
                                rows = [
                                    tuple(row[position] if position is not None else None for position in positions)
                                    for row in rows
                                ]

                            if keyset_primary_keys is not None:
                                last_key = keyset_key_of(rows[-1])
                            else:
                                offset += len(rows)

                            successive_errors = 0
                            successive_conn_errors = 0
                            floor_retries = 0
                            lock_retries = 0
                            return rows
                        except psycopg.errors.SerializationFailure as e:
                            if "due to conflict with recovery" not in "".join(e.args):
                                raise
                            logger.debug(f"SerializationFailure error: {e}. Retrying chunk at offset {offset}")
                            handle_recovery_conflict(e)
                        except psycopg.errors.QueryCanceled as e:
                            # A chunk hit the 10-min statement_timeout. QueryCanceled
                            # subclasses OperationalError, so this clause must precede the
                            # connection-dropped handler below.
                            # Retrying won't help, so map it to the same non-retryable
                            # QueryTimeoutException the server-cursor and windowed paths
                            # raise instead of leaking a raw, retryable QueryCanceled that
                            # Temporal keeps re-attempting.
                            _safe_close_connection(connection)
                            timeout_error = _statement_timeout_as_non_retryable(
                                e,
                                should_use_incremental_field=should_use_incremental_field,
                                incremental_field=incremental_field,
                            )
                            if timeout_error is not None:
                                raise timeout_error from e
                            if from_recovery_conflict:
                                # We only reach offset chunking here because the read replica just
                                # canceled our reads with a recovery conflict. Hitting the statement
                                # timeout on top of that means the chunked fallback can't finish a chunk
                                # either, and a whole-activity retry just re-reads from the start into the
                                # same conflicting, overloaded replica — so stop retrying. QueryTimeoutException
                                # is already non-retryable (see source.py), unlike the raw QueryCanceled.
                                raise QueryTimeoutException(
                                    "Reading from your read replica timed out: Postgres canceled the initial "
                                    "read with a recovery conflict, and the chunked fallback read still couldn't "
                                    "finish within the 10 minute statement timeout. Increase "
                                    "max_standby_streaming_delay or enable hot_standby_feedback on the replica, "
                                    "or sync from the primary database instead."
                                ) from e
                            if keyset_primary_keys is not None:
                                raise _keyset_page_timeout_error(keyset_primary_keys) from e
                            raise _full_table_timeout_error() from e
                        except psycopg.errors.LockNotAvailable as e:
                            # A server cursor takes ACCESS SHARE once, at its DECLARE. A seek walk takes
                            # it per page, so its cumulative chance of landing on a concurrent ACCESS
                            # EXCLUSIVE is far higher. Without this clause `LockNotAvailable` reaches the
                            # dropped-connection handler as an `OperationalError`, matches neither of its
                            # predicates, and fails the whole activity. Retrying the same page is safe
                            # because the read position does not move until a page is fetched in full.
                            _safe_close_connection(connection)
                            lock_retries += 1
                            if lock_retries > _MAX_KEYSET_PAGE_LOCK_RETRIES:
                                raise
                            logger.debug(
                                f"Keyset page blocked on a lock ({e}). Retrying the same page "
                                f"({lock_retries}/{_MAX_KEYSET_PAGE_LOCK_RETRIES})"
                            )
                            time.sleep(min(2 * lock_retries, 30))
                            continue
                        except _CONNECTION_DROPPED_ERROR_TYPES as e:
                            if _is_recovery_conflict_error(e):
                                # A recovery conflict raised by the (re)connect itself surfaces as a plain
                                # OperationalError ("connection failed: ... conflict with recovery"), not a
                                # SerializationFailure, so it bypasses the handler above. Same transient
                                # condition — drop the dead connection so the loop reopens at the same
                                # offset, and route it through the shared recovery-conflict retry.
                                logger.debug(f"Recovery conflict on connect ({e}). Retrying chunk at offset {offset}")
                                _safe_close_connection(connection)
                                connection = None
                                handle_recovery_conflict(e)
                                continue
                            if not _is_dropped_or_connect_timeout(e):
                                _safe_close_connection(connection)
                                raise

                            # The upstream connection died (idle cull, failover, etc.) or the
                            # reconnect that bootstraps this fallback timed out establishing the
                            # socket. The read position only moves after a fully fetched page,
                            # so reopening and retrying the same page resumes cleanly.
                            successive_conn_errors += 1
                            _safe_close_connection(connection)
                            if successive_conn_errors >= 10:
                                raise Exception(
                                    f"Hit {successive_conn_errors} successive connection errors. Aborting."
                                ) from e
                            logger.debug(
                                f"Transient connection error ({e}). Reconnecting and retrying chunk at offset {offset} "
                                f"(attempt {successive_conn_errors})"
                            )
                            time.sleep(min(2 * successive_conn_errors, 30))
                            connection = _connect_with_dropped_retry(get_connection, logger)
                            connection.autocommit = True
                        except Exception:
                            _safe_close_connection(connection)
                            raise

                try:
                    # A page is one statement and it is resident in full, so it is sized like any
                    # other fetch. A batch then spans as many pages as its byte budget holds.
                    # A seek page is also a round trip, so only a run of wide rows shrinks it, and
                    # a worker death halves it. A LIMIT/OFFSET walk is the fallback on a replica
                    # that cancels reads, and it scans its whole offset on every page, so it keeps
                    # the more careful sizing and its page.
                    seeks = keyset_primary_keys is not None
                    for rows in fetch_row_batches(
                        fetch_page,
                        max_rows=chunk_size,
                        max_page_rows=(
                            page_rows_after_worker_deaths(fetch_page_rows, worker_deaths) if seeks else fetch_page_rows
                        ),
                        size_pages_by_average=seeks,
                    ):
                        batch_last_key = keyset_key_of(rows[-1]) if keyset_primary_keys is not None else None

                        yield table_from_iterator(
                            (dict(zip(column_names, row)) for row in rows),
                            restrict_schema_to_columns(arrow_schema, column_names),
                            primary_keys=primary_keys,
                            binary_reporter=binary_reporter,
                        )

                        # Checkpoint only once the consumer comes back for the next batch, never
                        # before the yield. An abandoned walk unwinds at the yield above, which
                        # leaves the checkpoint on the last batch the consumer actually took.
                        # Publishing the key first would have a drained worker commit a batch it
                        # never read, skipping those rows for good, because a resume appends rather
                        # than re-reading. The key is the last row of this batch and not the read
                        # position, which can already be past rows that wait for the next batch.
                        if batch_last_key is not None and checkpoint is not None:
                            checkpoint(batch_last_key)
                finally:
                    _safe_close_connection(connection)

            def connect_for_partition_iteration() -> psycopg.Connection:
                # Each window/partition opens its own connection. A transient drop on that connect —
                # idle cull, failover, an SSL EOF, or a freshly opened socket dying before the setup
                # commit ("the connection is lost") — is the same recoverable class the initial
                # server-cursor connect and the offset-chunking bootstrap already retry in-process.
                # Retry it here too so a blip resumes the next window/partition instead of escaping
                # and failing the whole activity. Only the connect is retried; a drop mid-fetch still
                # propagates, so a partially read window/partition is never re-yielded.
                return _connect_with_dropped_retry(get_connection, logger)

            if is_duckdb:
                # No server-side cursor support (see `is_duckdb` above), so read with the same
                # LIMIT/OFFSET fallback a read replica uses on a recovery conflict — a plain client
                # cursor, no DECLARE required.
                yield from offset_chunking(0, chunk_size)
                return

            if use_per_partition_chunking and incremental_field is not None and incremental_field_type is not None:

                def _build_per_partition_query(child_schema: str, child_name: str) -> sql.Composed:
                    return build_partition_query(
                        child_schema,
                        child_name,
                        should_use_incremental_field,
                        incremental_field,
                        incremental_field_type,
                        db_incremental_field_last_value,
                        enabled_columns=read_projection.enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                    )

                yield from iterate_partitions(
                    get_connection=connect_for_partition_iteration,
                    build_partition_query=_build_per_partition_query,
                    schema=schema,
                    table_name=table_name,
                    child_partitions=child_partitions,
                    chunk_size=chunk_size,
                    fetch_rows=fetch_page_rows,
                    arrow_schema=arrow_schema,
                    logger=logger,
                    incremental_field=incremental_field,
                    incremental_field_type=incremental_field_type,
                    db_incremental_field_last_value=db_incremental_field_last_value,
                    primary_keys=primary_keys,
                    binary_reporter=binary_reporter,
                )
                return

            if use_window_chunking and incremental_field is not None and incremental_field_type is not None:

                def _build_windowed_query(lo: Any, hi: Any) -> sql.Composed:
                    return _build_query(
                        schema,
                        table_name,
                        should_use_incremental_field,
                        read_projection.table.type,
                        incremental_field,
                        incremental_field_type,
                        lo,
                        upper_bound_inclusive=hi,
                        enabled_columns=read_projection.enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                    )

                yield from iterate_date_windows(
                    get_connection=connect_for_partition_iteration,
                    build_windowed_query=_build_windowed_query,
                    schema=schema,
                    table_name=table_name,
                    incremental_field=incremental_field,
                    incremental_field_type=incremental_field_type,
                    db_incremental_field_last_value=db_incremental_field_last_value,
                    child_partitions=child_partitions,
                    chunk_size=chunk_size,
                    fetch_rows=fetch_page_rows,
                    arrow_schema=arrow_schema,
                    logger=logger,
                    using_read_replica=using_read_replica,
                    is_connection_dropped=_is_connection_dropped_error,
                    primary_keys=primary_keys,
                    binary_reporter=binary_reporter,
                )
                return

            keyset_primary_keys = keyset.columns

            # `takes_keyset_path` carries the reasoning, and the `SourceResponse` reads the same
            # variable so the two cannot disagree about whether this run resumes.
            if takes_keyset_path and keyset_primary_keys is not None:
                logger.debug(
                    f"Full-table read by keyset seek instead of a server cursor. attempt={activity_attempt} "
                    f"keys = {keyset_primary_keys}"
                )
                yield from offset_chunking(
                    0,
                    chunk_size,
                    keyset_primary_keys=keyset_primary_keys,
                    checkpoint=keyset_checkpoint,
                    initial_last_key=keyset_resume_key(len(keyset_primary_keys)),
                )
                # Reached only when the walk read the table to the end. An abandoned generator
                # unwinds at its yield and leaves the checkpoint for the next pod to resume from.
                if can_checkpoint and resumable_source_manager is not None:
                    resumable_source_manager.clear_state()
                return

            initial_read_drop_retries = 0
            initial_read_lock_timeout_retries = 0
            while True:
                offset = 0
                try:
                    # Retry transient connection-dropped errors (e.g. "server closed the
                    # connection unexpectedly") on the initial connect, matching the
                    # offset-chunking bootstrap above. Retrying here is always safe: offset
                    # is still 0 and no rows have been yielded, so the unsafe-resume concern
                    # in the except clause below doesn't apply. Permanent errors (auth,
                    # SSL-required) still surface immediately — _is_connection_dropped_error
                    # only matches transient drops.
                    with _connect_with_dropped_retry(get_connection, logger) as connection:
                        with connection.cursor(name=f"posthog_{team_id}_{schema}.{table_name}") as cursor:
                            query = _build_query(
                                schema,
                                table_name,
                                should_use_incremental_field,
                                read_projection.table.type,
                                incremental_field,
                                incremental_field_type,
                                db_incremental_field_last_value,
                                enabled_columns=read_projection.enabled_columns,
                                primary_keys=primary_keys,
                                row_filters=row_filters,
                                xmin_bounds=xmin_bounds,
                            )
                            logger.debug(f"Postgres query: {query.as_string()}")

                            cursor.execute(query)

                            column_names = [column.name for column in cursor.description or []]
                            read_schema = restrict_schema_to_columns(arrow_schema, column_names)

                            for rows in fetch_row_batches(
                                cursor.fetchmany,
                                max_rows=chunk_size,
                                max_page_rows=fetch_page_rows,
                            ):
                                dicts = [dict(zip(column_names, row)) for row in rows]
                                # The batcher still holds this list, so only clearing it in place
                                # frees the tuples before the Arrow build. `del` would drop the
                                # local name and leave the batcher's reference holding the rows.
                                rows.clear()
                                yield table_from_iterator(
                                    iter(dicts), read_schema, primary_keys=primary_keys, binary_reporter=binary_reporter
                                )
                                offset += len(dicts)
                    return
                except psycopg.errors.SerializationFailure as e:
                    # If we hit a SerializationFailure and we're reading from a read replica, we fallback to offset chunking
                    if using_read_replica and "conflict with recovery" in "".join(e.args):
                        # Paging by OFFSET needs a query whose order is total, the precondition the
                        # connection-dropped handler below also enforces. A full-table read reaches
                        # this server cursor only when the table has no seekable key, so it orders
                        # nothing and cannot page. An xmin read still has its cursor to page on, and
                        # it appends, so restarting it would duplicate the rows it already wrote.
                        if not should_use_incremental_field and xmin_bounds is None:
                            raise _unorderable_read_abort_error(schema, table_name) from e

                        logger.debug(
                            f"Falling back to offset chunking for table due to SerializationFailure error: {e}."
                        )
                        yield from offset_chunking(offset, chunk_size, from_recovery_conflict=True)
                        return

                    raise
                except psycopg.errors.QueryCanceled as e:
                    # A FETCH against the server cursor exhausted the 10-min
                    # statement_timeout. QueryCanceled subclasses OperationalError, so
                    # this clause must precede the connection-dropped handler below.
                    if _raised_while_closing_generator(e):
                        # Not a real read timeout: the generator is being closed and the
                        # cursor/connection teardown round-trip hit the statement_timeout.
                        # Swallow it so close() completes cleanly instead of masking the
                        # real outcome (e.g. an activity cancellation) with a phantom timeout.
                        _safe_close_connection(connection)
                        return
                    # Retrying is futile (usually a missing index on the incremental
                    # field or a scan too large to finish in time), so map it to the
                    # same non-retryable QueryTimeoutException the offset-chunking and
                    # windowed paths raise instead of leaking a raw, retryable
                    # QueryCanceled that Temporal keeps re-attempting.
                    timeout_error = _statement_timeout_as_non_retryable(
                        e,
                        should_use_incremental_field=should_use_incremental_field,
                        incremental_field=incremental_field,
                    )
                    if timeout_error is not None:
                        raise timeout_error from e
                    raise _full_table_timeout_error() from e
                except psycopg.errors.LockNotAvailable as e:
                    # The server-cursor DECLARE waited past the source's lock_timeout for a lock
                    # another transaction holds (a concurrent DDL / VACUUM FULL takes ACCESS
                    # EXCLUSIVE, which conflicts with our ACCESS SHARE). It's transient — the lock
                    # frees once that transaction ends — so it must stay retryable and is never a
                    # NonRetryableError. LockNotAvailable subclasses OperationalError, so this clause
                    # must precede the connection-dropped handler below. At offset 0 nothing has been
                    # emitted, so re-running the read from scratch is safe for any sync type; retry in
                    # process with bounded backoff instead of failing the activity and flooding error
                    # tracking. Once a row is out, or the conflict is sustained, propagate so Temporal
                    # retries the whole activity.
                    if offset == 0 and initial_read_lock_timeout_retries < _MAX_INITIAL_READ_LOCK_TIMEOUT_RETRIES:
                        initial_read_lock_timeout_retries += 1
                        logger.debug(
                            f"Lock timeout before first row ({e}). Retrying read "
                            f"(attempt {initial_read_lock_timeout_retries}/{_MAX_INITIAL_READ_LOCK_TIMEOUT_RETRIES})."
                        )
                        time.sleep(min(2 * initial_read_lock_timeout_retries, 30))
                        continue
                    raise
                except _CONNECTION_DROPPED_ERROR_TYPES as e:
                    # The server cursor holds a transaction open across the slow
                    # delta-merge between yields; the source can cull the backend
                    # (idle_in_transaction_session_timeout / PgBouncer) and the next
                    # fetch fails with "server conn crashed?". Resume from the current
                    # offset via offset_chunking, which runs in autocommit so it never
                    # holds a transaction open across the merge.
                    if not _is_connection_dropped_error(e):
                        raise
                    # Offset-based resume is only safe when the query has a stable
                    # ORDER BY (added by _build_query for incremental syncs, and by the
                    # xmin branch). A full-table scan has no ORDER BY, so Postgres may
                    # return rows in a different order on the resumed query and OFFSET
                    # would skip or duplicate rows.
                    if not should_use_incremental_field and xmin_bounds is None:
                        # But a drop before the first row was yielded (offset == 0 — e.g. during
                        # the server-cursor DECLARE, which the connect-only
                        # _connect_with_dropped_retry above doesn't cover) is safe to retry by
                        # re-running the read from scratch: nothing has been emitted, so there is
                        # no resume ordering to get wrong. Mirrors the initial-connect retry. Once
                        # any row is out, re-raise and let Temporal restart the whole activity.
                        if offset == 0 and initial_read_drop_retries < _MAX_INITIAL_READ_DROP_RETRIES:
                            initial_read_drop_retries += 1
                            logger.debug(
                                f"Connection dropped before first row ({e}). Retrying full-table read "
                                f"(attempt {initial_read_drop_retries}/{_MAX_INITIAL_READ_DROP_RETRIES})."
                            )
                            time.sleep(min(2 * initial_read_drop_retries, 30))
                            continue
                        raise
                    logger.debug(f"Connection dropped ({e}). Falling back to offset chunking at offset {offset}.")
                    yield from offset_chunking(offset, chunk_size)
                    return

    name = NamingConvention.normalize_identifier(table_name)

    if xmin_cursor is not None and xmin_bounds is not None:
        xmin_cursor.stage(
            XminCursor(
                ceiling_xid=xmin_bounds.upper,
                ceiling_xid8=xmin_bounds.ceiling_xid8,
                num_wraparound=xmin_bounds.num_wraparound,
            )
        )

    # One statement with `ORDER BY <incremental field>` proves the order for the whole run. A read
    # per partition, per window or per LIMIT/OFFSET page issues several statements, so it does not.
    reads_one_ordered_statement = (
        should_use_incremental_field
        and incremental_field is not None
        and xmin_bounds is None
        and not is_duckdb
        and not use_window_chunking
        and not use_per_partition_chunking
    )

    return SourceResponse(
        name=name,
        items=lambda: get_rows(chunk_size),
        primary_keys=primary_keys,
        partition_count=partition_settings.partition_count if partition_settings else None,
        partition_size=partition_settings.partition_size if partition_settings else None,
        rows_to_sync=rows_to_sync,
        has_duplicate_primary_keys=has_duplicate_primary_keys,
        # Both halves, because a run that seeks without a persistable key still cannot hand its
        # position to another pod, and one that could checkpoint but reads through a server cursor
        # has no position to hand over. `supports_resume` defaults to True, so this must be explicit.
        supports_resume=can_checkpoint and takes_keyset_path,
        sort_mode="asc" if reads_one_ordered_statement else None,
    )


# psycopg's `Cursor.execute` accepts `sql.Composable`/`bytes` in addition to `str`, so it
# does not satisfy the narrow `_CursorLike(execute(query: str, ...))` protocol on the base.
# Use `Any` for the cursor type variable.
class PostgresImplementation(SQLSourceImplementation[PostgresSourceConfig, psycopg.Connection, Any]):
    """Minimal `SQLSourceImplementation` stub paired with `PostgresSource`.

    `PostgresSource` overrides `get_schemas` and `source_for_pipeline` end to
    end — multi-schema discovery, `enabled_columns` column selection, CDC
    dispatch, SSL cutoff, and storage-key naming all live there because none of
    them fit `SourceInputs` or the base template. This impl only exists to
    satisfy the `SQLSource` type contract; only the four abstract methods are
    implemented. A deeper migration that pushes Postgres onto the base template
    would extend `SourceInputs` and is tracked as future work.
    """

    @contextmanager
    def connect(
        self,
        config: PostgresSourceConfig,
        *,
        require_ssl: bool = False,
        team_id: int | None = None,
    ) -> Iterator[psycopg.Connection]:
        """Open a single psycopg connection (through the SSH tunnel if configured)."""
        with open_ssh_tunnel(config, team_id) as (host, port):
            with pg_connection(
                host=host,
                port=port,
                database=config.database,
                user=config.user,
                password=config.password,
                require_ssl=require_ssl,
                team_id=team_id,
                tls=tls_options(config),
            ) as conn:
                yield conn

    def get_columns(
        self,
        conn: psycopg.Connection,
        config: PostgresSourceConfig,
        names: list[str] | None,
    ) -> dict[str, list[tuple[str, str, bool]]]:
        discovered = _schemas_from_conn(conn, config.schema, names)
        return {display_name: discovered_schema.columns for display_name, discovered_schema in discovered.items()}

    def get_incremental_filter(self) -> IncrementalFieldFilter:
        return filter_postgres_incremental_fields

    def build_pipeline(self, config: PostgresSourceConfig, inputs: SourceInputs) -> SourceResponse:
        """Postgres syncs go through `PostgresSource.source_for_pipeline`, not this method.

        The production path needs the `ExternalDataSchema` lookup to thread
        `enabled_columns`, `require_ssl` (derived from `source_requires_ssl`),
        `is_initial_sync`, `chunk_size_override`, and the multi-schema /
        CDC-streaming reconciliation into `postgres_source(...)`. None of that is
        available from `SourceInputs` alone, and silently defaulting `require_ssl`
        to `False` here would let new (post-cutoff) sources bypass SSL on the base
        template path. Raise loudly so a refactor that drops the source-level
        override surfaces immediately rather than going to prod unencrypted.
        """
        raise NotImplementedError(
            "PostgresImplementation.build_pipeline is intentionally not implemented — "
            "use PostgresSource.source_for_pipeline which forwards require_ssl, "
            "enabled_columns, chunk_size_override, and CDC reconciliation."
        )
