from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Optional, cast

import structlog
from psycopg import OperationalError
from psycopg.errors import SqlclientUnableToEstablishSqlconnection
from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.facade.codebase_detection import Detection, NotDetectable, detect
from products.warehouse_sources.backend.models.ssh_tunnel import (
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE,
    SSHGatewayClosedBeforeBannerError,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

from posthog.exceptions_capture import capture_exception
from posthog.psycopg_helpers import BINARY_RESULT_ERROR, HOST_RESOLUTION_TIMEOUT_ERROR, TEMPORARY_HOST_RESOLUTION_ERROR

from products.data_warehouse.backend.facade.api import reconcile_postgres_schemas
from products.warehouse_sources.backend.facade.source_config import (
    DataWarehouseSourceCategory,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldSSHTunnelConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    FAST_RETURN_PROBE_TIMEOUT,
    FieldType,
    ResumableSource,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import CursorSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HOST_RESOLUTION_EXHAUSTED_MESSAGE,
    HostNotAllowedError,
    SSHTunnelMixin,
    TemporaryHostResolutionError,
    ValidateDatabaseHostMixin,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
    SourceSchema,
    rank_incremental_fields,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import resolve_detected_primary_keys
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.base import SQLSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.keyset import KeysetResumeState
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.location import resolve_source_location
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import (
    CERTIFICATE_ERRORS,
    TLS_CONFIGURATION_ERRORS,
    TLSConfigurationError,
    ca_certificate_field,
    client_certificate_fields,
    tls_options,
    verify_server_certificate_field,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.postgres import (
    PostgresSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.config import PostgresSetupNames
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline import (
    CLIENT_DEADLINE_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import (
    _CONNECTION_DROPPED_ERROR_SUBSTRINGS,
    _CONNECTION_LIMIT_ERROR_SUBSTRINGS,
    _FULL_TABLE_TIMEOUT_ERROR,
    _POOLER_CONNECTION_DROPPED_ERROR_SUBSTRINGS,
    _SERVER_STARTING_UP_ERROR_SUBSTRINGS,
    _SERVICE_UNAVAILABLE_ERROR_SUBSTRING,
    _SSH_HANDSHAKE_EOF_ERROR,
    XMIN_AS_INCREMENTAL_FIELD_ERROR,
    PostgresImplementation,
    SSLRequiredError,
    _normalize_selected_schema,
    _rls_active_from_conn,
    _xmin_capable_tables_from_conn,
    build_has_new_rows_query,
    filter_postgres_incremental_fields,
    get_connection_metadata as get_postgres_connection_metadata,
    get_foreign_keys as get_postgres_foreign_keys,
    get_leading_index_columns,
    get_postgres_row_count,
    get_primary_key_columns,
    get_schemas as get_postgres_schemas,
    pg_connection,
    postgres_source,
    source_requires_ssl,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.xmin_cursor import (
    XminCursor,
    xmin_cursor_from_legacy,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType, IncrementalField, IncrementalFieldType

_HOST_MISSING_ERROR = "Enter your database's hostname in the host field (for example, db.example.com)."

_HOST_IS_URL_ERROR = (
    "Enter just the hostname in the host field (for example, db.example.com), not a full URL or "
    "connection string. Remove any scheme (like http:// or postgres://) and any username, "
    "password, port, or path."
)

_HOST_HAS_PORT_ERROR = (
    "Enter just the hostname in the host field (for example, db.example.com). Put the port number "
    "in the port field instead."
)

_PORT_OUT_OF_RANGE_ERROR = (
    "The port must be between 1 and 65535. Enter the port your database listens on, usually 5432."
)

# Railway's DATABASE_URL points at the service's private-network host, so it is the value customers
# paste most often. The name only resolves inside Railway's own network, and the DNS failure that
# follows asks them to check a spelling that is already correct, so name the public host instead.
_RAILWAY_INTERNAL_HOST_SUFFIX = ".railway.internal"
_RAILWAY_INTERNAL_HOST_ERROR = (
    "Railway's .railway.internal host only resolves inside Railway's private network. Use the "
    "public TCP proxy host and port Railway shows for your database instead."
)

# ENETUNREACH / EHOSTUNREACH at connect time: the host resolved to a public address PostHog can't
# route to. The common cause is a host that only accepts IPv6 (PostHog egresses over IPv4) — for
# example a Supabase direct-connection host — or a firewall dropping PostHog's IPs. Deterministic
# for the configured host, so give an actionable message instead of the generic connect fallback.
_HOST_UNREACHABLE_ERROR = (
    "PostHog reached the network but couldn't open a connection to the database host. This usually "
    "means the host only accepts IPv6 connections (PostHog connects over IPv4), or a firewall is "
    "blocking PostHog's IP addresses. Use a host that's reachable over IPv4 (for example a "
    "connection pooler), enable your provider's IPv4 add-on, or add PostHog's IP addresses to your "
    "firewall allowlist, then try again."
)

# Wrong username or password reported by libpq's standard wording or the SCRAM exchange. The raw
# driver string is prefixed with "connection to server at <host>, port <port> failed", so surface a
# clean, host-free message on the non-retryable sync path instead of storing that raw prefix.
_INVALID_CREDENTIALS_ERROR = (
    "The database rejected the username or password. Check the user and password configured for "
    "this source, then re-enable the sync."
)

# The role exists but has NOLOGIN, the default for a role made with CREATE ROLE. libpq prefixes
# the refusal with the customer's host and port, so the raw text names nothing they can act on.
_ROLE_CANNOT_LOG_IN_ERROR = (
    "Your database user isn't allowed to sign in. Grant it the LOGIN privilege or use a different "
    "user, then re-enable the sync."
)

# A custom PL/pgSQL `RAISE EXCEPTION` (most often a row-level security policy) denying PostHog's
# sync connection, which carries no authenticated application user. The message is customer-authored
# free text, so this stays deliberately generic rather than naming the specific check that failed.
_CUSTOM_ACCESS_DENIAL_ERROR = (
    "A database function used by one or more of the tables you selected to sync denied the read "
    '(PostgreSQL reported a custom "RAISE EXCEPTION" naming an access denial). This is often a '
    "row-level security policy that expects an authenticated application user, which PostHog's "
    "sync connection doesn't have. Update the policy or function to allow PostHog's connecting "
    "role, or remove the affected tables from the sync, then re-enable the sync."
)

# A DNS-resolution failure for the database host, surfaced by libpq ("could not translate host
# name") or the raw socket wording ("Name or service not known" / "No address associated with
# hostname"). Already non-retryable, but the bare driver text gives the customer nothing to act on,
# so surface actionable guidance on the sync path (the validate path already has its own copy).
_DNS_RESOLUTION_ERROR = (
    "Could not resolve the database host to an address. Check that the host is spelled correctly "
    "and reachable from the public internet, then re-enable the sync."
)

# Same failure at credential-validation time (no sync exists yet), so point at re-entering details
# rather than re-enabling a sync.
_INVALID_CREDENTIALS_VALIDATION_ERROR = (
    "The database rejected the username or password. Check the user and password for this source and try again."
)

_HOST_RESOLUTION_RETRY_MESSAGE = (
    "PostHog couldn't resolve your database host right now. Check the host name, then try again in a moment."
)

# libpq and the raw socket layer word the same DNS failure three different ways, so they share one
# message at validation time.
_DNS_RESOLUTION_VALIDATION_ERROR = (
    "Could not resolve the database host. Check that the host is spelled correctly and reachable "
    "from the public internet."
)

# libpq appends this hint both to a refused connection and to one the network dropped, which is what
# a firewall that hasn't allowlisted PostHog looks like from our side.
_HOST_UNREACHABLE_VALIDATION_ERROR = (
    "Could not connect to the database on the host and port given. Check the host and port are "
    "correct, and that PostHog's IP addresses are allowed through your firewall."
)

_CONNECT_TIMEOUT_VALIDATION_ERROR = "Connection timed out. Check that your database is reachable from the public internet and that PostHog's egress IP addresses are allowed through your firewall (see the docs). For a database that can't be exposed publicly, use the SSH tunnel option."

_DATABASE_NOT_FOUND_VALIDATION_ERROR = (
    "The database named in your connection details doesn't exist on this server. Check the database name is "
    "correct and try again."
)

# Discovery reads pg_class, which lists every relation whatever the role's grants, so zero tables
# after a good connection means the Schema field names an empty or missing schema, or the database
# holds no user tables. Without this the wizard accepts the connection and then dead-ends on an
# empty table list, away from the fields that need fixing.
_NO_TABLES_IN_SCHEMA_VALIDATION_ERROR = (
    "Your database has no tables in the schema you entered. Check the Schema field, or leave it blank "
    "to list tables from every schema."
)
_NO_TABLES_IN_DATABASE_VALIDATION_ERROR = (
    "Your database has no tables to import. Check that the Database field names the database that holds your tables."
)

# A source past the SSL cutoff connects with sslmode=require, so a server built without SSL support
# fails the moment the sync — or a direct query — opens its connection. An SSH tunnel with
# `require_tls` off is the supported way to reach such a server.
_SSL_UNSUPPORTED_ERROR = (
    "Your database doesn't support the encrypted connection PostHog requires. Enable SSL/TLS on "
    "your database server, or connect through an SSH tunnel instead."
)

# libpq reports "server does not support SSL, but SSL was required" without `SSLRequiredError` only
# when the SSL requirement is off, so the sslmode that demanded SSL came from the source's own
# certificate settings (verification or a client certificate). An SSH tunnel doesn't relax those.
_SSL_UNSUPPORTED_BY_CERTIFICATE_SETTINGS_ERROR = (
    "Your database doesn't support encrypted connections, but your certificate settings need one. "
    "Enable SSL/TLS on your database, or clear this source's certificate settings."
)

# The source type the managed-warehouse host exemption is keyed on. It names the listener
# set the exemption applies to, and both the validation and the connect path pass it.
POSTGRES_HOST_CHECK_SOURCE_TYPE = "postgres"

PostgresErrors = {
    **CERTIFICATE_ERRORS,
    # Some servers end the message here, without libpq's "for user <name>".
    "password authentication failed": _INVALID_CREDENTIALS_VALIDATION_ERROR,
    # A proxy/pooler in front of some providers rejects bad credentials during its own
    # database-identification step instead of libpq's "password authentication failed for user",
    # wrapping the rejection in its own sentence ("Failed to identify your database: Your Postgres
    # credentials are incorrect. Please check your username and password and try again."). None of
    # the password keys here substring-match it, so without this key validation falls through to
    # `capture_exception` and a generic fallback message. Match the stable, self-contained sentence.
    "Your Postgres credentials are incorrect": _INVALID_CREDENTIALS_VALIDATION_ERROR,
    # The bounded lookup in front of the connect reports a stalled resolver and a "try again"
    # answer as psycopg errors. Neither is a verdict on the host, so validation asks for a retry
    # rather than capturing a self-recovering failure.
    HOST_RESOLUTION_TIMEOUT_ERROR: _HOST_RESOLUTION_RETRY_MESSAGE,
    TEMPORARY_HOST_RESOLUTION_ERROR: _HOST_RESOLUTION_RETRY_MESSAGE,
    # libpq reports a bad password via SCRAM with a different wording than the line above.
    "error received from server in SCRAM exchange: Wrong password": _INVALID_CREDENTIALS_VALIDATION_ERROR,
    # Supabase/Supavisor poolers report a missing tenant/user during credential validation with
    # "FATAL: (ENOTFOUND) tenant/user <user> not found" — the project is paused/deleted or the
    # pooler username/host is wrong. `get_non_retryable_errors` already handles this on the
    # streaming path; map it here too so validation returns an actionable message instead of
    # surfacing the expected user/upstream condition as captured error noise. Match the stable
    # fragment and exclude the volatile username/host.
    "(ENOTFOUND) tenant/user": (
        "Your database connection pooler couldn't find the tenant or user. This usually means the "
        "database project is paused or deleted, or the pooler username/host is wrong. Check that "
        "your database is active and the connection details are correct."
    ),
    # Supavisor runs an `auth_query` against the tenant's database to fetch the user's password
    # secret. These two "(EAUTHQUERY)" outcomes are permanent, unlike the "secret check timed out"
    # race `postgres.py` retries: the user doesn't exist, or its password is stored in a format the
    # pooler can't verify (no password, or a non-SCRAM hash). Setting the password again stores it
    # as SCRAM.
    "user not found in the database": (
        "Your database doesn't have a user with the username you entered. Check the user for this source and try again."
    ),
    "unsupported or invalid secret format": (
        "Your connection pooler can't check this user's password because of how your database "
        "stores it. Reset the user's password in your database, then try again."
    ),
    # Supabase/Supavisor's shared regional pooler (aws-0-<region>.pooler.supabase.com) can't
    # identify the project from SNI, so the pooler username must embed the project ref (for example
    # "postgres.<project-ref>"). A plain "postgres" username leaves it nothing to route on and it
    # rejects the connection with "FATAL: (ENOIDENTIFIER) no tenant identifier provided".
    # `get_non_retryable_errors` already handles this on the streaming path; map it here too so
    # validation returns an actionable message instead of the generic fallback.
    "no tenant identifier provided": (
        'Your connection pooler couldn\'t identify your project ("no tenant identifier provided"). '
        "On the shared pooler host the username must include your project ref (for example "
        '"postgres.<project-ref>"). Update the username to the pooler username shown in your '
        "Supabase dashboard and try again."
    ),
    # Supavisor refuses a user (the part before the project ref) or database name that is empty,
    # longer than 63 bytes, or not printable, which usually means a connection string was pasted
    # into one of those fields.
    "Invalid format for user or db_name": (
        "Your connection pooler rejected the user or database name. Enter only the pooler user, such as "
        "<role>.<project-ref>, and the database name, such as postgres."
    ),
    # Some multi-tenant Postgres providers route connections by TLS SNI and reject one that
    # carries none, naming the hostname to use instead: "FATAL: this server requires connecting
    # via <hostname>". SNI is only sent when the configured host is a hostname, so this fires
    # when the host is set to a raw IP address. `get_non_retryable_errors` already handles this
    # on the streaming path; map it here too so validation returns an actionable message instead
    # of the generic fallback. The volatile hostname is excluded from the match.
    "requires connecting via": (
        "Your database provider requires connecting through a specific hostname for routing "
        '("requires connecting via ..."). This usually happens when the host is configured as an '
        "IP address instead of a hostname. Update the host to the hostname your database "
        "provider gave you and try again."
    ),
    # Twin of the `get_non_retryable_errors` (sync-time) key below: Neon's proxy routes a
    # connection using the Postgres "endpoint ID" carried in the TLS SNI extension, and SNI is
    # dropped whenever the host is dialed as a bare IP literal. `pinned_host_kwargs` preserves an
    # IP literal as-is, so this fires both for a host entered as a raw IP and for an SSH tunnel,
    # which always connects through its own loopback bind address. Map it here too so credential
    # validation returns an actionable message instead of capturing this expected user/upstream
    # condition.
    "Endpoint ID is not specified": (
        "Your database provider (Neon) couldn't route the connection because it didn't receive "
        'routing information ("Endpoint ID is not specified"). This happens when the host is '
        "configured as an IP address instead of a hostname, or when connecting through an SSH "
        "tunnel, which can't carry that information to Neon. Update the host to the hostname your "
        "database provider gave you, or connect directly instead of through an SSH tunnel, then "
        "try again."
    ),
    # Some poolers (for example Supabase's transaction pooler on port 6543) reject bad credentials
    # during the SASL/SCRAM exchange with "FATAL: SASL authentication failed" instead of libpq's
    # "password authentication failed for user", so none of the password keys above substring-match
    # it. `get_non_retryable_errors` already handles this on the streaming path; map it here too so
    # validation returns an actionable message instead of the generic fallback.
    "SASL authentication failed": (
        'Your database rejected the credentials during authentication ("SASL authentication '
        'failed"). This usually means the username or password is wrong. Some connection poolers '
        "(for example Supabase's transaction pooler) also require a pooler-specific username such "
        "as postgres.<project-ref>. Check your credentials and try again."
    ),
    # Supavisor's own circuit breaker for repeated authentication failures against a tenant.
    # `get_non_retryable_errors` already handles this on the streaming path; map it here too so
    # validation returns an actionable message instead of the generic fallback.
    "too many authentication failures": (
        "Your database's connection pooler has temporarily blocked new connections after repeated "
        'authentication failures ("too many authentication failures"). This usually means the '
        "username or password is wrong. Check your credentials and try again."
    ),
    # A server using `pam` auth in pg_hba.conf words a bad password this way, so the libpq
    # password keys above don't match it.
    "PAM authentication failed": _INVALID_CREDENTIALS_VALIDATION_ERROR,
    # The server requires SCRAM channel binding, but something between PostHog and the database
    # re-terminates the encrypted connection, so the channel-binding data never matches.
    # `get_non_retryable_errors` already handles this on the streaming path; map it here too so
    # validation returns an actionable message instead of the generic fallback.
    "SCRAM channel binding check failed": (
        "Your database rejected the connection during authentication "
        '("SCRAM channel binding check failed"). This usually means something between PostHog and '
        "your database (a connection pooler, proxy, or load balancer) re-terminates the encrypted "
        "connection, which breaks the channel-binding check. Ask your database provider whether the "
        "connection path does this, or turn off the channel-binding requirement on your database, "
        "then try again."
    ),
    # A PgBouncer-style pooler (for example Supabase's on port 6543) rejects a username that isn't
    # in its own user list before Postgres sees it.
    "no such user": (
        "Your connection pooler doesn't recognize this username. Use the username your pooler "
        "expects, such as postgres.<project-ref> for Supabase, then try again."
    ),
    # The role exists but has NOLOGIN, which is the default for a role made with CREATE ROLE.
    "is not permitted to log in": (
        "Your database user isn't allowed to sign in. Grant it the LOGIN privilege or use a "
        "different user, then try again."
    ),
    # Supavisor rejects a client IP outside the project's network restrictions with
    # "FATAL: (EADDRNOTALLOWED) address not in tenant allow_list: ...". `get_non_retryable_errors`
    # already handles this on the streaming path; map it here too so validation returns an
    # actionable message instead of the generic fallback.
    "address not in tenant allow_list": (
        "Your database provider rejected the connection because PostHog's IP address isn't on its IP "
        "allow list. Add PostHog's IP addresses to that allow list, then try again."
    ),
    "could not translate host name": _DNS_RESOLUTION_VALIDATION_ERROR,
    # libpq prefixes a DNS-resolution failure with "could not translate host name ..." (matched
    # above), but the same getaddrinfo failure also surfaces as the raw socket wording with no such
    # prefix — "[Errno -2] Name or service not known" (EAI_NONAME) or its EAI_NODATA sibling
    # "[Errno -5] No address associated with hostname" — e.g. through an SSH tunnel or psycopg's
    # Python-side resolution. `get_non_retryable_errors` already treats both as non-retryable; map
    # them here too so credential validation returns an actionable message instead of surfacing the
    # customer's unresolvable host as captured error noise.
    "Name or service not known": _DNS_RESOLUTION_VALIDATION_ERROR,
    "No address associated with hostname": _DNS_RESOLUTION_VALIDATION_ERROR,
    # A public host PostHog resolved but can't route to (IPv6-only host, or a firewall dropping our
    # IPs). Placed before the "Is the server running..." entry — some libpq versions append that hint
    # to routing failures too, and the IPv4/pooler guidance here is more actionable. `get_non_retryable_errors`
    # already treats both as non-retryable on the streaming path.
    "Network is unreachable": _HOST_UNREACHABLE_ERROR,
    "No route to host": _HOST_UNREACHABLE_ERROR,
    "Is the server running on that host and accepting TCP/IP connections": _HOST_UNREACHABLE_VALIDATION_ERROR,
    'database "': _DATABASE_NOT_FOUND_VALIDATION_ERROR,
    "timeout expired": _CONNECT_TIMEOUT_VALIDATION_ERROR,
    "the database system is starting up": "Your database is starting up or recovering. Wait a moment and try again.",
    "SSL/TLS connection is required": _SSL_UNSUPPORTED_ERROR,
    "server does not support SSL, but SSL was required": _SSL_UNSUPPORTED_BY_CERTIFICATE_SETTINGS_ERROR,
    # The plaintext half of the SNI rejection mapped above: with sslmode=prefer libpq retries
    # without SSL after a failed encrypted attempt, and a provider that requires TLS refuses that
    # too with "FATAL: SSL/TLS connection required. Connect with sslmode=require or higher." The
    # key above ("SSL/TLS connection is required") is our own `SSLRequiredError` copy and carries an
    # extra word the server message lacks, so it never substring-matched this. Placed after the
    # "requires connecting via" entry so the host guidance wins when a message carries both.
    "SSL/TLS connection required": (
        'Your database refused an unencrypted connection ("SSL/TLS connection required"). PostHog '
        "only tries an unencrypted connection after an encrypted one fails, so check that the host "
        "is the hostname your database provider gave you rather than an IP address, then try again."
    ),
    # An invalid SSL-negotiation response means the host/port isn't a PostgreSQL server speaking SSL
    # (wrong port, an HTTP/proxy/edge endpoint, or a TCP proxy fronting a paused/deleted database).
    # Map it to an actionable message so validation stops surfacing this expected user/upstream
    # condition as captured error noise. See `get_non_retryable_errors` for the streaming-path twin.
    "received invalid response to SSL negotiation": "PostHog reached the host and port you configured, but the server didn't respond like a PostgreSQL server speaking SSL. Check that the host and port point at your PostgreSQL server (not an HTTP, proxy, or edge endpoint) and that the database is running.",
    "SSL connection has been closed unexpectedly": "The SSL/TLS connection to your database was closed unexpectedly. Check your database's SSL configuration and that the port is correct.",
    # libpq reports a server-side socket close during the startup handshake with this wording. During
    # credential validation it almost always means the host/port points at something that isn't (or
    # won't accept) a Postgres connection — a wrong port, a service that requires SSL/TLS, or a
    # pooler/firewall/SSH tunnel that drops the connection. Map it to an actionable message so
    # validation stops surfacing this expected user/upstream condition as captured error noise.
    # NB: this is intentionally NOT added to `get_non_retryable_errors` — the same wording is a
    # transient mid-stream drop in the streaming path (`_CONNECTION_DROPPED_ERROR_SUBSTRINGS`) and
    # must stay retryable there.
    "server closed the connection unexpectedly": "Your database closed the connection unexpectedly while connecting. This usually means the host or port is wrong, the server requires SSL/TLS, or a connection pooler, firewall, or SSH tunnel dropped the connection. Check your host, port, and SSL settings.",
    # Supabase/Supavisor reports a saturated session-mode pooler as
    # "FATAL: (EMAXCONNSESSION) max clients reached in session mode - max clients are limited to
    # pool_size: <n>". Every client slot the pooler exposes is in use, so it refuses new connections
    # until one frees up — a config/capacity condition on the customer's pooler, not a PostHog bug.
    # Map it to an actionable message so credential validation stops surfacing it as captured error
    # noise. The volatile pool_size number and the "(EMAXCONNSESSION)" code prefix are excluded from
    # the match. NB: this is intentionally NOT added to `get_non_retryable_errors` — pooler
    # saturation is transient (it clears once connections are returned to the pool), so the streaming
    # path must keep retrying it. See `test_transient_connection_errors_are_retryable`.
    "max clients reached in session mode": (
        "Your database's connection pooler has no free client connections "
        '("max clients reached in session mode"). Raise the pooler\'s client limit (for example '
        "increase pool_size, or switch it to transaction mode) or reduce the number of concurrent "
        "connections to your database, then try again."
    ),
}


_POSTGRES_IMPLEMENTATION = PostgresImplementation()

# Just under the caller's wall-clock bound so the probe query dies server-side first.
_PROBE_STATEMENT_TIMEOUT_MS = int((FAST_RETURN_PROBE_TIMEOUT.total_seconds() - 10) * 1000)

RLS_WARNING_MESSAGE = (
    "Row-level security is active on this table for the sync role, so PostHog can only read "
    "rows the policy permits, and cannot detect how many rows are hidden. "
    "Granting the sync role BYPASSRLS will silence the check."
)

# Stable, classifiable message for a postgres_fdw foreign-server connection failure surfaced during
# setup. Kept clear of the connect-time substrings in `get_non_retryable_errors` so the condition
# stays retryable — see `ForeignServerUnreachableError`.
_FOREIGN_SERVER_UNREACHABLE_ERROR = (
    "A table selected for sync is a postgres_fdw foreign table and PostHog could not connect to the "
    "foreign server it points at. This is usually a transient outage of that downstream server; if it "
    "persists, check that the foreign server is running and reachable from your source database."
)

# Terminal twin of `_FOREIGN_SERVER_UNREACHABLE_ERROR` once the activity's own retry budget is spent
# on a sustained outage. The schedule picks the sync back up on its own, so it must not read like
# the sync needs re-enabling — mirrors `_SSH_FORWARD_FAILED_EXHAUSTED_MESSAGE` below.
_FOREIGN_SERVER_UNREACHABLE_EXHAUSTED_MESSAGE = (
    f"{_FOREIGN_SERVER_UNREACHABLE_ERROR} This kept happening on every retry. This sync is still "
    "enabled and will run again on its next schedule."
)

# Terminal twin of `_FULL_TABLE_TIMEOUT_ERROR` once every retry of a full-table read hit the
# customer's statement timeout. The schema stays enabled, so it must not read like the sync needs
# re-enabling.
_FULL_TABLE_TIMEOUT_EXHAUSTED_MESSAGE = (
    f"{_FULL_TABLE_TIMEOUT_ERROR} This kept happening on every retry. This sync is still enabled and "
    "will run again on its next schedule."
)

# sshtunnel raises BaseSSHTunnelForwarderError("Could not establish session to SSH gateway") when it
# can't open a session to the bastion — the SSH host/port is wrong or unreachable, the bastion is
# down, or its firewall blocks PostHog's IPs. The raw message tells the user nothing actionable, so
# replace it with concrete guidance on both the validate and sync paths.
_SSH_GATEWAY_SESSION_ERROR = "Could not establish session to SSH gateway"
_SSH_GATEWAY_UNREACHABLE_GUIDANCE = (
    "Could not connect to your SSH tunnel — PostHog couldn't open a session to the SSH gateway. "
    "Check that the SSH host and port point to a reachable SSH server (not the database port), that "
    "the bastion is running, and that PostHog's IP addresses are allowed through its firewall"
)
_SSH_GATEWAY_UNREACHABLE_MESSAGE = f"{_SSH_GATEWAY_UNREACHABLE_GUIDANCE}."
# The sync path classifies this non-retryable, which switches the schema off, so the customer has
# to turn it back on once the bastion is reachable again — the setup path has no sync to re-enable.
# Mirrors `_SSH_HANDSHAKE_EOF_ERROR` below, the same gateway-configuration class.
_SSH_GATEWAY_UNREACHABLE_SYNC_MESSAGE = f"{_SSH_GATEWAY_UNREACHABLE_GUIDANCE}, then re-enable the sync."

# sshtunnel raises this once the SSH session is up but no forwarded tunnel came up with it: the
# bastion could not open a channel to the database host and port, or it refuses port forwarding
# altogether. Its own wording names neither, so it leaves the user nothing to act on.
#
# Unlike `_SSH_GATEWAY_SESSION_ERROR` above (the bastion itself — usually static infrastructure),
# what sits on the other end of this channel is the customer's database: the same kind of endpoint
# `ForeignServerUnreachableError` and `_CONNECTION_DROPPED_ERROR_SUBSTRINGS` already treat as
# capable of a brief, self-recovering outage (a restart, a failover, a maintenance window).
# `_connected_ssh_tunnel`'s own ~14 second retry only rules out the shortest blips, so this stays
# retryable rather than disabling an otherwise healthy sync.
_SSH_FORWARD_FAILED_ERROR = "An error occurred while opening tunnels."
_SSH_FORWARD_FAILED_GUIDANCE = (
    "PostHog signed in to your SSH server but couldn't reach the database through it. Check that "
    "the database host and port are reachable from the SSH server, and that the server allows port "
    "forwarding"
)
_SSH_FORWARD_FAILED_MESSAGE = f"{_SSH_FORWARD_FAILED_GUIDANCE}."
# The schema stays enabled for this class, so this only replaces the raw driver text once every
# retry is spent — see `get_retry_exhausted_errors`.
_SSH_FORWARD_FAILED_EXHAUSTED_MESSAGE = (
    f"{_SSH_FORWARD_FAILED_GUIDANCE}, and this kept happening on every retry. This sync is still "
    "enabled and will run again on its next schedule."
)

# Terminal messages for the transient classes in `get_retryable_errors`. Those stay retryable, but
# once every retry is spent the job stores whatever the driver said — a raw libpq or pooler string
# carrying the customer's host and IP and no next action. Each message below names the class and
# what to check, and deliberately carries no connection detail. See `get_retry_exhausted_errors`.
_CONNECTION_DROPPED_EXHAUSTED_MESSAGE = (
    "PostHog's connection to your database kept closing before the sync could finish, and "
    "reconnecting didn't help. The database, a connection pooler, a firewall, or an SSH tunnel is "
    "ending the connection early. Check those for idle or connection lifetime timeouts, restarts, "
    "and failovers. This sync is still enabled and will run again on its next schedule."
)

_CLIENT_DEADLINE_EXHAUSTED_MESSAGE = (
    "Your database stopped answering in the middle of the sync, and it did so again on every retry. "
    "A connection pooler, a firewall, or an overloaded database can hold a query without an answer. "
    "Check those, and check that your database has capacity for the read. This sync is still "
    "enabled and will run again on its next schedule."
)

_SERVER_UNAVAILABLE_EXHAUSTED_MESSAGE = (
    "Your database wasn't accepting connections, and it was still unavailable after every retry. It "
    "reported that it's starting up, recovering, or shutting down. Check that the database is "
    "running and healthy. This sync is still enabled and will run again on its next schedule."
)

# Twin of `_SERVER_UNAVAILABLE_EXHAUSTED_MESSAGE` for a bare proxy/pooler "service temporarily
# unavailable" refusal (see `_SERVICE_UNAVAILABLE_ERROR_SUBSTRING` in postgres.py), which names no
# lifecycle state, so the message doesn't claim one either.
_SERVICE_UNAVAILABLE_EXHAUSTED_MESSAGE = (
    "Your database refused PostHog's connection, reporting that the service was temporarily "
    "unavailable, and it was still refusing connections after every retry. Check your database and "
    "any connection pooler or proxy in front of it for an ongoing outage, maintenance, or failover. "
    "This sync is still enabled and will run again on its next schedule."
)

_CONNECTION_LIMIT_EXHAUSTED_MESSAGE = (
    "Your database had no free connection slots for PostHog, and none freed up before the retries "
    "ran out. Raise the connection limit on the database or its pooler, or reduce how many other "
    "clients connect at the same time. This sync is still enabled and will run again on its next "
    "schedule."
)

# What a customer reads when their database reports a damaged page rather than a damaged row
# length. The driver text is raw Postgres internals (a TOAST chunk number, a block number), so it
# reads like a PostHog defect and names no next action.
_SOURCE_PAGE_CORRUPTION_ERROR = (
    "PostHog couldn't read one of the tables you're syncing because your database reported "
    "damaged data on disk. PostHog only reads from your source, so this has to be repaired on "
    "your database. Check your database server logs, run a consistency check on the table (for "
    "example pg_amcheck), reindex it if an index is damaged, or restore the affected data from a "
    "backup. Then re-enable the sync."
)

_RECOVERY_CONFLICT_EXHAUSTED_MESSAGE = (
    "Your read replica kept canceling PostHog's reads because it had to apply changes from the "
    "primary that removed rows the sync was still reading, and the conflict outlasted every retry. "
    "Increase max_standby_streaming_delay on the replica, enable hot_standby_feedback, or point the "
    "connection at the primary database. This sync is still enabled and will run again on its next "
    "schedule."
)

_SPURIOUS_CANCEL_EXHAUSTED_MESSAGE = (
    "Your database canceled one of PostHog's statements, and the sync kept hitting the same "
    "cancellation on every retry. This can happen when a connection pooler recycles connections "
    "mid-query, or someone or something on your database canceled it. Check your database and "
    "pooler logs around the time of the failure. This sync is still enabled and will run again on "
    "its next schedule."
)

# Twin of `_SPURIOUS_CANCEL_EXHAUSTED_MESSAGE` for a genuine statement_timeout hit by one of the
# cheap, single-table catalog lookups `_get_table` runs during setup (the materialized-view/view
# checks, the column metadata SELECT). Those normally finish in milliseconds, so a timeout here on
# every retry points at something external rather than a doomed query: a connection pooler that ran
# the setup's own `SET statement_timeout` and the next statement on different backends (see
# client_deadline.py's module docstring), or a lock another session holds on the table.
_METADATA_PROBE_TIMEOUT_EXHAUSTED_MESSAGE = (
    "PostHog's own check of this table's metadata hit your database's statement timeout, and it "
    "kept happening on every retry, even though that check normally finishes in milliseconds. This "
    "usually means a connection pooler is routing PostHog's statements to different backend "
    "connections, so the longer timeout PostHog sets never applies to the next one, or something "
    "else is holding a long-running lock on this table. Check your pooler's session affinity and "
    "your database for long-running transactions on this table. This sync is still enabled and "
    "will run again on its next schedule."
)

# Twin of `_METADATA_PROBE_TIMEOUT_EXHAUSTED_MESSAGE` for a sustained lock conflict
# (`psycopg.errors.LockNotAvailable`) rather than a statement timeout: PostHog's read waited past
# the source's lock_timeout for a lock a concurrent DDL change, a VACUUM FULL, or another
# long-running transaction held on the table, and it kept happening on every retry.
_LOCK_TIMEOUT_EXHAUSTED_MESSAGE = (
    "PostHog's read kept hitting your database's lock timeout, and it did so again on every "
    "retry. This usually means another session is holding a long-running lock on this table, such "
    "as a schema change (DDL), a VACUUM FULL, or a long transaction. Check your database for one of "
    "those on this table. This sync is still enabled and will run again on its next schedule."
)

_SERIALIZATION_CONFLICT_EXHAUSTED_MESSAGE = (
    "Your database kept aborting PostHog's read with a transaction serialization conflict, and the "
    "conflict outlasted every retry. This is common on CockroachDB and similar databases under "
    "heavy write load. Check how busy the table is during the sync window, or point the connection "
    "at a replica with less write traffic. This sync is still enabled and will run again on its "
    "next schedule."
)

# psycopg raises this only while it opens a connection. A schema that synced an hour earlier often
# times out once and then syncs again with no change to the source, so a timeout alone is not proof
# that the host is unreachable for good.
_CONNECT_TIMEOUT_ERROR = "connection timeout expired"
_CONNECT_TIMEOUT_EXHAUSTED_MESSAGE = (
    "PostHog couldn't connect to your database before the connection timed out, and it did so again "
    "on every retry. Check that the database is running and reachable from the public internet, and "
    "that PostHog's egress IP addresses are allowed through your firewall. For a database that can't "
    "be exposed publicly, use the SSH tunnel option. This sync is still enabled and will run again on "
    "its next schedule."
)

# Supavisor blocks new connections for a short time after too many failed sign-ins to a project.
# The failures can come from any client of that project, so the block does not prove that PostHog's
# credentials are wrong. When they are wrong, the next attempt after the block clears gets
# "password authentication failed", which stops the sync.
_POOLER_AUTH_CIRCUIT_BREAKER_ERROR = "too many authentication failures"
_POOLER_AUTH_CIRCUIT_BREAKER_EXHAUSTED_MESSAGE = (
    "Your database connection pooler temporarily blocked new connections after too many failed "
    "sign-in attempts, and the block was still active after every retry. Another client with an old "
    "username or password can cause this block. Check the credentials of each client that connects "
    "to this database, including this source. This sync is still enabled and will run again on its "
    "next schedule."
)

# Scaleway's serverless databases put the database UUID in the host name, and its proxy refuses the
# connect with this when it cannot resolve that UUID. The proxy has refused existing databases this
# way for a day and then served them again, so the refusal does not prove the database is gone.
_DATABASE_UUID_NOT_FOUND_ERROR = "No database with this UUID"
_DATABASE_UUID_NOT_FOUND_EXHAUSTED_MESSAGE = (
    "Your database provider couldn't find the database in your host name on any retry. Check that "
    "the database exists and the host is correct; the next sync runs on schedule."
)


@SourceRegistry.register
class PostgresSource(
    CDCSourceMixin[PostgresSourceConfig],
    SQLSource[PostgresSourceConfig],
    ResumableSource[PostgresSourceConfig, KeysetResumeState],
    CursorSource[XminCursor],
    SSHTunnelMixin,
    ValidateDatabaseHostMixin,
):
    # NOTE: DATABASE_URL is ambiguous - MySQL/SQLite projects (Prisma,
    # Rails) use it too. We only read key NAMES, not the scheme, so this
    # is a deliberate precision/recall tradeoff biased toward the most
    # common convention (DATABASE_URL -> Postgres).
    # Neon and Supabase are hosted Postgres, and a project on either still
    # names its connection with the generic signals below. Two sources over
    # one database import the same tables twice.
    # Declared with the base type so the Postgres-compatible sources that subclass this one can set NOT_DETECTABLE.
    codebase_detection: Detection | NotDetectable | None = detect(
        env=(
            "^POSTGRES_",
            "^PG(HOST|DATABASE|USER|PORT)$",
            "^PGPASSWORD$",
            "^PGHOSTADDR$",
            "^PGPASSFILE$",
            "^PGSERVICE$",
            "^PGSERVICEFILE$",
            "^PGSSLMODE$",
            "^PGSSLROOTCERT$",
            "^PGSSLCERT$",
            "^PGSSLKEY$",
            "^PGAPPNAME$",
            "^PGOPTIONS$",
            "^PGCONNECT_TIMEOUT$",
            "^PGTARGETSESSIONATTRS$",
            "^PGCHANNELBINDING$",
            "^PGGSSENCMODE$",
            "^PGREQUIREAUTH$",
            "^PGDATA$",
        ),
        npm=(
            "pg",
            "postgres",
            "pg-promise",
            "pg-pool",
            "pg-native",
            "pg-cursor",
            "pg-query-stream",
            "pg-copy-streams",
            "pg-format",
            "pg-hstore",
            "@sequelize/postgres",
            "@prisma/adapter-pg",
            "@mikro-orm/postgresql",
            "@databases/pg",
            "@effect/sql-pg",
            "slonik",
            "node-pg-migrate",
            "pg-boss",
            "pgvector",
            "@electric-sql/pglite",
        ),
        pypi=(
            "psycopg",
            "psycopg2",
            "psycopg2-binary",
            "asyncpg",
            "pg8000",
            "psycopg-binary",
            "psycopg-c",
            "psycopg-pool",
            "psycopg2cffi",
            "aiopg",
            "pygresql",
            "py-postgresql",
            "pgvector",
        ),
        cargo=(
            "tokio-postgres",
            "postgres",
            "sqlx-postgres",
            "pq-sys",
            "postgres-types",
            "postgres-protocol",
            "postgres-native-tls",
            "tokio-postgres-rustls",
            "deadpool-postgres",
            "bb8-postgres",
            "r2d2_postgres",
            "sea-query-postgres",
            "pgvector",
            "pgrx",
        ),
        cocoapods=("PostgresClientKit",),
        composer=(
            "amphp/postgres",
            "tpetry/laravel-postgresql-enhanced",
            "martin-georgiev/postgresql-for-doctrine",
            "umbrellio/laravel-pg-extensions",
        ),
        go=(
            "github.com/jackc/pgx",
            "github.com/lib/pq",
            "gorm.io/driver/postgres",
            "github.com/go-pg/pg",
            "github.com/uptrace/bun/dialect/pgdialect",
            "github.com/uptrace/bun/driver/pgdriver",
            "github.com/jackc/pgconn",
            "github.com/jackc/pgtype",
            "github.com/jackc/pgerrcode",
            "github.com/jackc/pglogrepl",
            "github.com/pgvector/pgvector-go",
        ),
        hex=("postgrex", "epgsql", "pgo", "geo_postgis"),
        maven=(
            "org.postgresql:postgresql",
            "org.postgresql:r2dbc-postgresql",
            "io.r2dbc:r2dbc-postgresql",
            "io.vertx:vertx-pg-client",
            "com.impossibl.pgjdbc-ng:pgjdbc-ng",
            "com.github.jasync-sql:jasync-postgresql",
            "org.flywaydb:flyway-database-postgresql",
            "net.postgis:postgis-jdbc",
        ),
        pub=("postgres", "postgres_pool", "postgresql2", "postgres_dart", "drift_postgres"),
        rubygems=("pg", "sequel_pg", "pg_search", "activerecord-postgis-adapter", "good_job", "que", "scenic"),
        swiftpm=(
            "github.com/vapor/postgres-nio",
            "github.com/vapor/postgres-kit",
            "github.com/vapor/fluent-postgres-driver",
            "github.com/codewinsdotcom/postgresclientkit",
        ),
        superseded_by=("Neon", "Supabase"),
    )

    # xmin replication is Postgres-only; per-table availability is still decided by
    # `SourceSchema.supports_xmin` at discovery.
    supports_xmin = True

    def cursor_class(self) -> type[XminCursor]:
        return XminCursor

    def cursor_from_legacy(self, sync_type_config: Mapping[str, Any]) -> XminCursor | None:
        return xmin_cursor_from_legacy(sync_type_config)

    def merge_cursors(self, current: XminCursor, candidate: XminCursor) -> XminCursor:
        return max(current, candidate, key=lambda cursor: cursor.ceiling_xid8)

    def resume_covers_run(
        self,
        *,
        incremental_or_append: bool,
        schema_name: str | None = None,
    ) -> bool:
        # Keyset seeking is a full-load path, so an incremental or xmin run resumes from its watermark
        # and keeps the incremental budget.
        return not incremental_or_append

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[KeysetResumeState]:
        return ResumableSourceManager[KeysetResumeState](inputs, KeysetResumeState)

    def __init__(self, source_name: str = "Postgres"):
        super().__init__()
        self.source_name = source_name

    @property
    def get_implementation(self) -> PostgresImplementation:
        return _POSTGRES_IMPLEMENTATION

    def is_unreachable_validation_error(self, error: str) -> bool:
        return error in (
            _CONNECT_TIMEOUT_VALIDATION_ERROR,
            _HOST_UNREACHABLE_ERROR,
            _HOST_UNREACHABLE_VALIDATION_ERROR,
        )

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.POSTGRES

    @property
    def credential_kind(self) -> str | None:
        return "postgresql"

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.POSTGRES,
            category=DataWarehouseSourceCategory.DATABASES,
            keywords=["postgresql", "sql", "rds", "aws rds", "amazon rds", "aurora"],
            caption="Enter your Postgres credentials to automatically pull your Postgres data into the PostHog Data warehouse",
            iconPath="/static/services/postgres.png",
            docsUrl="https://posthog.com/docs/cdp/sources/postgres",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="connection_string",
                        label="Connection string (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="postgresql://user:password@localhost:5432/database",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="host",
                        label="Host",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="db.example.com",
                        caption=(
                            "Must be reachable from the public internet. Add PostHog's egress IP addresses to your "
                            "firewall allowlist (see the docs above) and use a public host. `localhost` and private "
                            "IPs (10.x, 172.16-31.x, 192.168.x) can't be reached. For a database that can't be "
                            "exposed publicly, enable the SSH tunnel below."
                        ),
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="port",
                        label="Port",
                        type=SourceFieldInputConfigType.NUMBER,
                        required=True,
                        placeholder="5432",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="database",
                        label="Database",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="postgres",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="user",
                        label="User",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="postgres",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="password",
                        label="Password",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="schema",
                        sync_setting=True,
                        label="Schema",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="public",
                        secret=False,
                    ),
                    verify_server_certificate_field(),
                    ca_certificate_field(),
                    *client_certificate_fields(),
                    SourceFieldSSHTunnelConfig(name="ssh_tunnel", label="Use SSH tunnel?"),
                ],
            ),
            featured=True,
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # A serverless provider (observed on Xata) refuses the connection while the branch is
            # hibernated. A hibernated branch does not wake on connect: the refusal itself asks for a
            # reactivation, which only the customer can do, so every retry re-hits the same refusal.
            # Match the stable phrase because libpq prefixes it with the customer's host and port.
            # This entry comes first because the finalizer takes the first match, and a multi-address
            # refusal can also carry a generic "Connection refused" or timeout for another address.
            "branch is hibernated": (
                "Your database provider hibernated this branch, so PostHog can't connect. "
                "Reactivate the branch in your provider's dashboard, then re-enable the sync."
            ),
            # xmin can't run against this relation (server < PG13, no primary key, or a partitioned
            # parent) — deterministic, so don't retry. `XminUnsupportedError` matches once Temporal
            # wraps the failure; the message fragment matches the raw activity-level `str(e)`.
            "XminUnsupportedError": None,
            # A server that breaks the wire protocol does so on every run, so a retry only connects to it again.
            BINARY_RESULT_ERROR: None,
            "is already the name of another table of this source": (
                "The history table for this table would have the same name as another table of this source. "
                "Choose the consolidated table only for this table, or rename the other table on your database."
            ),
            "xmin replication": None,
            "NoSuchTableError": None,
            "is not permitted to log in": _ROLE_CANNOT_LOG_IN_ERROR,
            "Tenant or user not found connection to server": None,
            "FATAL: Tenant or user not found": None,
            # Newer Supabase/Supavisor poolers report a missing tenant/user with a different
            # wording than the two lines above ("FATAL: (ENOTFOUND) tenant/user <user> not found").
            # It means the pooler can't resolve the project ref or pooler username — the project is
            # paused/deleted or the credentials are wrong — so it's permanent until the customer
            # fixes their config. Match the stable fragment and exclude the volatile username/host.
            "(ENOTFOUND) tenant/user": (
                "Your database connection pooler couldn't find the tenant or user "
                '("tenant/user not found"). This usually means the database project is paused or '
                "deleted, or the pooler username/host is wrong. Check that your database is active "
                "and the connection details are correct, then re-enable the sync."
            ),
            # The sync-time twins of the permanent "(EAUTHQUERY)" outcomes in `PostgresErrors`. The
            # transient "(eauthquery)" reconnect in postgres.py also matches them, so without these
            # keys a dropped user retries on every run. Supavisor then trips its "(ECIRCUITBREAKER)"
            # credential-fetch block, and the raw text leads with that line but still lists this one.
            "user not found in the database": (
                "Your database doesn't have the user this source connects as. Update the user for this "
                "source, then re-enable the sync."
            ),
            "unsupported or invalid secret format": (
                "Your connection pooler can't check this user's password because of how your database "
                "stores it. Reset the user's password in your database, then re-enable the sync."
            ),
            # Supabase's Supavisor pooler reports a permanent DNS failure resolving its upstream
            # backend as "FATAL: Failed to connect to database: {:error, :nxdomain}" — Erlang's
            # resolver returning "no such domain", unlike the sibling ":etimedout"/":econnrefused"
            # tuples in `_CONNECTION_DROPPED_ERROR_SUBSTRINGS`, which mean a transient blip reaching
            # a backend that still exists. NXDOMAIN means the backend's DNS record is gone, which
            # happens when the underlying project is paused or deleted — permanent until the
            # customer restores it, so don't retry. Match the stable erlang-tuple fragment.
            "{:error, :nxdomain}": (
                "Your database connection pooler couldn't resolve your database's address "
                '("nxdomain"). This usually means the database project is paused or deleted. Check '
                "that your database is active, then re-enable the sync."
            ),
            # Supabase's Supavisor pooler reports a routing failure to its upstream backend as
            # "FATAL: Failed to connect to database: {:error, :enetunreach}" — Erlang's wording for
            # ENETUNREACH, the same OS condition libpq surfaces as "Network is unreachable" (handled
            # below). Unlike the sibling ":etimedout"/":econnrefused" tuples in
            # `_CONNECTION_DROPPED_ERROR_SUBSTRINGS` — a transient blip reaching a backend that's up —
            # there's no route to the backend's network at all, which is deterministic for the
            # configured host (an IPv6-only backend PostHog can't route to, or a firewall dropping our
            # IPs), so retrying re-hits the same wall. Match the stable erlang-tuple fragment.
            "{:error, :enetunreach}": _HOST_UNREACHABLE_ERROR,
            # Supabase/Supavisor poolers reject a connection that carries no tenant identifier with
            # "FATAL: (ENOIDENTIFIER) no tenant identifier provided (external_id or sni_hostname
            # required)". The shared regional pooler host (e.g. aws-0-<region>.pooler.supabase.com)
            # can't identify the project from SNI, so the pooler username must embed the project ref
            # (e.g. "postgres.<project-ref>"). A plain username like "postgres" leaves the pooler with
            # nothing to route on — deterministic until the customer fixes the username, so retrying
            # just re-hits it. Match the stable message and exclude the volatile host/IP/port.
            "no tenant identifier provided": (
                "Your Supabase connection pooler rejected the connection because it couldn't "
                'identify your project ("no tenant identifier provided"). On the shared pooler host '
                "the username must include your project ref (for example "
                '"postgres.<project-ref>"). Update the user for this source to the pooler username '
                "shown in your Supabase dashboard, then re-enable the sync."
            ),
            # Some multi-tenant Postgres providers route connections by TLS SNI and reject one
            # that carries none, naming the hostname to use instead: "FATAL: this server requires
            # connecting via <hostname>". SNI is only sent when the configured host is a hostname
            # (see `pinned_host_kwargs`), so this fires when the host is set to a raw IP address —
            # with sslmode=prefer, libpq then falls back to a second, unencrypted attempt the
            # provider also rejects for requiring SSL/TLS. Deterministic until the customer
            # switches the host to the hostname named in the message, so retrying just re-hits it.
            # Match the stable fragment and exclude the volatile hostname.
            "requires connecting via": (
                "Your database provider requires connecting through a specific hostname for "
                'routing ("requires connecting via ..."). This usually happens when the host is '
                "configured as an IP address instead of a hostname. Update the host for this "
                "source to the hostname your database provider gave you, then re-enable the sync."
            ),
            # Neon's proxy routes a connection using the Postgres "endpoint ID" carried in the TLS
            # SNI extension. SNI is dropped whenever the host is dialed as a bare IP literal.
            # `pinned_host_kwargs` preserves an IP literal as-is, so this fires both for a host
            # entered as a raw IP and for an SSH tunnel, which always connects through its own
            # loopback bind address (`_require_loopback` in mixins.py) regardless of the hostname
            # configured for the source. Deterministic for this host/transport combination, so
            # retrying just re-hits the same rejection. `PostgresErrors` already handles this on
            # the validation path; map it here too so a sync that hits it stops retrying.
            "Endpoint ID is not specified": (
                "Your database provider (Neon) couldn't route the connection because it didn't "
                'receive routing information ("Endpoint ID is not specified"). This happens when '
                "the host is configured as an IP address instead of a hostname, or when connecting "
                "through an SSH tunnel, which can't carry that information to Neon. Update the "
                "host for this source to the hostname your database provider gave you, or connect "
                "directly instead of through an SSH tunnel, then re-enable the sync."
            ),
            "error received from server in SCRAM exchange: Wrong password": _INVALID_CREDENTIALS_ERROR,
            # The server (commonly Supabase's Supavisor transaction pooler on port 6543) rejects the
            # SASL/SCRAM credential exchange with "FATAL: SASL authentication failed" instead of
            # PostgreSQL's "password authentication failed for user" — so none of the password keys
            # above substring-match it and Temporal keeps retrying a credential mismatch that only the
            # customer can fix. It surfaces alone via `str(e)`: when `options` is rejected first, the
            # no-`options` reconnect raises this and the "unsupported startup parameter: options"
            # error is only its chained context (which `str(e)` drops). Auth rejection is
            # deterministic, never a transient blip, so stop retrying.
            "SASL authentication failed": (
                "Your database rejected the credentials during authentication "
                '("SASL authentication failed"). This usually means the username or password is '
                "wrong. Some connection poolers (for example Supabase's transaction pooler) also "
                "require a pooler-specific username such as postgres.<project-ref>. Check your "
                "credentials, then re-enable the sync."
            ),
            # A Postgres server configured with `pam` auth in pg_hba.conf rejects bad credentials with
            # "FATAL: PAM authentication failed for user <user>" instead of PostgreSQL's
            # "password authentication failed for user", so the password key above doesn't
            # substring-match it and Temporal keeps retrying a credential mismatch only the customer
            # can fix. PAM delegates to an external module (system password db, LDAP, etc.); a
            # rejection here is a deterministic auth failure, not a transient blip. Match the stable
            # fragment and exclude the volatile user/host.
            "PAM authentication failed": (
                "Your database rejected the credentials during PAM authentication "
                '("PAM authentication failed"). Your PostgreSQL server authenticates this user '
                "through PAM (for example against the system password database or LDAP), and it "
                "rejected the username or password. Check your credentials, then re-enable the sync."
            ),
            # The server requires SCRAM channel binding, but something between PostHog and the
            # database re-terminates the encrypted connection (a connection pooler, proxy, or load
            # balancer), so the channel-binding data the client computes never matches what the
            # server expects — "FATAL: SCRAM channel binding check failed". This is a property of
            # the network path, not of the password, and every retry reaches the same mismatch.
            "SCRAM channel binding check failed": (
                "Your database rejected the connection during authentication "
                '("SCRAM channel binding check failed"). This usually means something between '
                "PostHog and your database (a connection pooler, proxy, or load balancer) "
                "re-terminates the encrypted connection, which breaks the channel-binding check. "
                "Ask your database provider whether the connection path does this, or turn off the "
                "channel-binding requirement on your database, then re-enable the sync."
            ),
            # Postgres's host-based access control (pg_hba.conf) rejects the connecting host/user/
            # database combination outright, before password auth is even attempted: "FATAL: no
            # pg_hba.conf entry for host <host>, user <user>, database <database>, SSL encryption"
            # (and its "no encryption" sibling, when sslmode=prefer retries without TLS after the
            # SSL attempt is rejected the same way). This is the server administrator's own access
            # rule, not a transient condition — every retry reaches the same rule until the customer
            # adds a matching pg_hba.conf entry. Match the stable prefix and exclude the volatile
            # host/user/database.
            "no pg_hba.conf entry for host": (
                "Your PostgreSQL server's pg_hba.conf doesn't have a rule allowing this connection "
                '("no pg_hba.conf entry for host"). Add an entry that permits the connecting host, '
                "user, and database (over SSL or otherwise), then re-enable the sync."
            ),
            # The matching sibling of the entry above: a pg_hba.conf line *does* match the connecting
            # host/user/database, but its auth method is explicitly "reject" — "FATAL: pg_hba.conf
            # rejects connection for host <host>, user <user>, database <database>, SSL encryption"
            # (and its "no encryption" sibling). Same administrator-authored rule, same permanence:
            # every retry reaches the same explicit rejection until the customer changes the rule.
            # Match the stable prefix and exclude the volatile host/user/database.
            "pg_hba.conf rejects connection for host": (
                "Your PostgreSQL server's pg_hba.conf explicitly rejects this connection "
                '("pg_hba.conf rejects connection for host"). Update the matching rule to allow the '
                "connecting host, user, and database (over SSL or otherwise), then re-enable the sync."
            ),
            "could not translate host name": _DNS_RESOLUTION_ERROR,
            "timeout expired connection to server at": None,
            "password authentication failed for user": _INVALID_CREDENTIALS_ERROR,
            # Some providers (observed on a Neon-style pooler) report the same auth rejection without
            # libpq's "for user" wording, putting the role on its own line instead: "password
            # authentication failed\nuser \"<role>\"". The key above requires "for user" right after
            # "failed", so it doesn't substring-match this variant and Temporal keeps retrying a
            # credential mismatch only the customer can fix. Match the stable, wording-independent
            # fragment shared by both forms.
            "password authentication failed": _INVALID_CREDENTIALS_ERROR,
            # Twin of the `PostgresErrors` (validation-time) key above: a proxy/pooler in front of
            # some providers rejects bad credentials during its own database-identification step
            # instead of libpq's "password authentication failed for user" ("Failed to identify your
            # database: Your Postgres credentials are incorrect. Please check your username and
            # password and try again."). None of the password keys above substring-match it, so
            # without this key Temporal keeps retrying a credential mismatch only the customer can fix.
            "Your Postgres credentials are incorrect": _INVALID_CREDENTIALS_ERROR,
            # AWS RDS Proxy reports bad credentials with its own wording instead of PostgreSQL's
            # "password authentication failed for user" — it validates against Secrets Manager and
            # returns "The password that was provided for the role <role> is wrong." None of the
            # password keys above substring-match this, so without its own key Temporal keeps
            # retrying a credential mismatch that can only be fixed on the customer's side. Match the
            # stable prefix and exclude the volatile role name.
            "The password that was provided for the role": (
                "Your database proxy (for example AWS RDS Proxy) rejected the credentials "
                '("the password that was provided for the role is wrong"). Check that the username '
                "and password configured for this source match what the proxy expects, then "
                "re-enable the sync."
            ),
            "No primary key defined for table": (
                "This table needs a primary key to sync incrementally, but none is set. Choose a primary "
                "key for the table in its sync settings, or switch it to full table replication, then "
                "re-enable the sync."
            ),
            # The schema's sync type wants an incremental cursor (incremental/append) but no
            # incremental field is stored in its config, so `_build_query`/`_build_count_query`
            # raise this before emitting any SQL. The stored config is fixed until the customer
            # changes it, so every retry re-hits the same wall — non-retryable, like the missing
            # primary key above. Reset doesn't clear `incremental_field`, so this isn't a transient
            # reset artifact.
            "incremental_field and incremental_field_type can't be None": (
                "This table is set to sync incrementally but has no incremental field configured, so "
                "PostHog can't build its sync query. Choose an incremental field for the table in its "
                "sync settings, or switch it to full table replication, then re-enable the sync."
            ),
            # `xmin` was picked as a plain incremental/append field instead of through the dedicated
            # xmin replication sync type — `_build_query`/`_build_count_query` raise this before
            # emitting SQL Postgres would reject (`xid >= integer` has no operator). The stored config
            # is fixed until the customer changes it, so every retry re-hits the same wall.
            XMIN_AS_INCREMENTAL_FIELD_ERROR: (
                "This table's incremental field is set to Postgres's internal 'xmin' system column, "
                "which only works with the dedicated xmin replication sync type. Switch this schema to "
                "xmin replication, or choose a different incremental field, then re-enable the sync."
            ),
            "failed: timeout expired": None,
            # NOTE: "SSL connection has been closed unexpectedly" is intentionally NOT listed here.
            # It denotes an established SSL connection being dropped on connect or mid-stream (idle
            # cull by a pooler, failover, network blip) — a transient condition that recovers on a
            # fresh attempt. It is the SSL-flavoured sibling of the libpq drops in
            # `_CONNECTION_DROPPED_ERROR_SUBSTRINGS`, where it is listed so the in-process reconnect
            # retries it during schema discovery and sync setup instead of failing the activity.
            # Marking it non-retryable would permanently disable syncs on a transient blip. A
            # genuinely unsupported-SSL source fails at connect time with a different message and is
            # caught via "SSLRequiredError" / "SSL/TLS connection is required".
            # A Neon-style proxy rejects the connection because PostHog's egress IP isn't on the
            # project's configured IP allow list (EADDRNOTALLOWED). Deterministic until the customer
            # updates the allow list, so retrying just re-hits the same rejection. NB: the raw message
            # lowercases "address" ("... FATAL:  (EADDRNOTALLOWED) address not in tenant allow_list:
            # ..."), unlike the capitalized key this replaced, which never matched production traffic.
            "address not in tenant allow_list": (
                "Your database provider rejected the connection because PostHog's IP address is not on "
                'its configured allow list ("address not in tenant allow_list"). Add PostHog\'s egress IP '
                "addresses to your database provider's IP allow list, then re-enable the sync."
            ),
            # Neon words its own IP allow list rejection differently from the Supavisor key above
            # ("This IP address <ip> is not allowed to connect to this endpoint"), and rejects a
            # project that blocks public access with "... from a blocked network". Both are the
            # customer's network policy, so every retry re-hits them until they change it.
            "is not allowed to connect to this endpoint": (
                "Your database provider rejected the connection because PostHog's IP address isn't on its "
                "IP allow list. Add PostHog's egress IP addresses to that allow list, then re-enable the sync."
            ),
            "access this endpoint from a blocked network": (
                "Your database provider blocks connections from the public internet, so PostHog can't "
                "connect. Allow public access for PostHog's IP addresses, then re-enable the sync."
            ),
            # A Neon-style proxy rejects the connection for a specific branch/compute endpoint —
            # observed when the branch is archived, suspended, or otherwise restricted from external
            # connections. Deterministic until the customer changes the branch's connection settings.
            "connection not allowed for branch": (
                "Your database provider rejected the connection for this branch or compute endpoint "
                '("connection not allowed for branch"). This usually means the branch is archived, '
                "suspended, or restricted from external connections. Check your database provider's "
                "dashboard for this branch's connection settings, then re-enable the sync."
            ),
            "FATAL: no such database": None,
            # PlanetScale refuses the connection when the branch named in the credentials was deleted
            # ("FATAL:  branch <id> does not exist"). It must come before the broad "does not exist"
            # key below, which would tell the customer to remove a table instead of fixing the branch.
            "FATAL:  branch ": (
                "Your database provider says the branch this source connects to doesn't exist. It was "
                "most likely deleted. Update the source's connection details to an existing branch, "
                "then re-enable the sync."
            ),
            # A connection pooler (e.g. PgBouncer) rejects the connection because the configured
            # username isn't in its own user list — distinct from Postgres's own
            # "password authentication failed for user", which means the username exists but the
            # password is wrong. Deterministic until the customer fixes the pooler username, so
            # retrying just re-hits it. Match without "FATAL:" since the driver pads the severity
            # with a variable number of spaces.
            "no such user": (
                "Your database connection pooler rejected the connection because it doesn't "
                'recognize the configured username ("no such user"). Check the username for this '
                "source against your pooler's configuration, then re-enable the sync."
            ),
            # A relation or column the sync reads was dropped or renamed on the source, so the
            # streaming query fails with SQLSTATE 42P01 ("relation ... does not exist") or 42703
            # ("column ... does not exist"). The stored schema/query is fixed until the customer
            # changes it, so every retry replays the same statement. Already non-retryable through
            # this bucket; the actionable message replaces the raw psycopg text, which echoes the
            # relation name and a SQL fragment back into `latest_error`. This key is a broad
            # substring match (case-insensitive `does not exist` anywhere in the driver text), so it
            # can also catch other dropped Postgres objects (e.g. a type or role); the message is
            # worded to not overclaim it's always a table or column.
            "does not exist": (
                "Something this sync depends on (a table, column, or other object) no longer exists in "
                "your source database. Remove it from the source's selected tables, or reset and re-sync "
                "this table, then re-enable the sync."
            ),
            "timestamp too small": None,
            "QueryTimeoutException": None,
            # Activity-layer twin of the `QueryTimeoutException` key above. That key only matches once
            # Temporal wraps the failure (the stringified ApplicationError carries the class name); the
            # activity-level check sees the raw `str(e)`, which is the bare message with no class name.
            # Without a message key the timeout goes unrecognised there and the activity burns its full
            # retry budget re-running the same futile statement-timeout query before the workflow gives
            # up. Match the index-guidance fragment every postgres statement-timeout message shares.
            "has an appropriate index": None,
            # Activity-layer twin for `_schema_discovery_timeout_error` (schema discovery's own
            # statement-timeout classification, distinct from the incremental-field message above).
            # Same reasoning: match the raw `str(e)` fragment so the activity-level check recognises
            # it too, instead of burning the retry budget re-scanning the same oversized catalog.
            "listing table columns while discovering the database schema": None,
            "TemporaryFileSizeExceedsLimitException": None,
            "Name or service not known": _DNS_RESOLUTION_ERROR,
            # Sibling getaddrinfo failure to "Name or service not known" (EAI_NONAME): EAI_NODATA
            # surfaces as "[Errno -5] No address associated with hostname". Both mean the customer's
            # database host doesn't resolve to an address — a config/DNS issue on their side that
            # retrying won't fix.
            "No address associated with hostname": _DNS_RESOLUTION_ERROR,
            # A resolved-but-unroutable host (ENETUNREACH) — an IPv6-only host PostHog can't reach
            # over IPv4, or a firewall dropping our egress IPs. Already non-retryable, but the bare
            # driver text ("connection to server at <host> ... Network is unreachable") gives the
            # customer nothing to act on and echoes their host/IP back into `latest_error`. Surface
            # the same actionable guidance the validate path and the Supavisor `:enetunreach` twin
            # above already use.
            "Network is unreachable": _HOST_UNREACHABLE_ERROR,
            # `InsufficientPrivilege` is the psycopg exception class name. It only appears once
            # Temporal wraps the activity failure (`ApplicationError` stringifies as
            # "InsufficientPrivilege: ..."), so it matches at the workflow layer but NOT in the
            # activity-level check, where `error_msg = str(e)` is the raw psycopg message —
            # PostgreSQL's SQLSTATE 42501 text "permission denied for table/view/... <name>".
            # Match that message substring so the role-lacks-SELECT case is caught at both layers
            # and we stop retrying instead of re-reading into the same denial every attempt.
            "InsufficientPrivilege": None,
            # A row-level security policy (or other PL/pgSQL function) can deny a read with a
            # custom `RAISE EXCEPTION` (SQLSTATE P0001, psycopg's `RaiseException`) instead of
            # Postgres's own `InsufficientPrivilege`. The message is customer-authored free text
            # with no fixed wording, so matching the bare exception class would also catch a
            # transient custom raise (a lock wait, a maintenance window) and wrongly auto-disable
            # a healthy sync — match only phrasing that names an access denial. These substrings
            # are also the raw psycopg message, so the same keys stop the in-activity retry loop
            # in `_handle_import_error` (no Temporal wrapping/class name needed there), not just
            # future scheduled runs.
            "access denied": _CUSTOM_ACCESS_DENIAL_ERROR,
            "not authorized": _CUSTOM_ACCESS_DENIAL_ERROR,
            "unauthorized": _CUSTOM_ACCESS_DENIAL_ERROR,
            # A view selected for sync calls a function the connecting role can't execute (SQLSTATE
            # 42501) — most often a view that decrypts secrets via Supabase Vault / pgsodium
            # (`crypto_aead_det_decrypt`). Distinct from the table/view SELECT denial below: granting
            # SELECT won't help, so it needs its own EXECUTE-oriented message and must precede the
            # generic "permission denied for" so that message is the one selected.
            "permission denied for function": (
                "PostHog's database role isn't allowed to execute a function used by one or more of the "
                'tables or views you selected to sync (PostgreSQL reported "permission denied for function"). '
                "This often happens when a view decrypts secrets (for example Supabase Vault's "
                "crypto_aead_det_decrypt). Grant the connecting role EXECUTE on that function, or remove the "
                "view that uses it from the sync, then re-enable the sync."
            ),
            # A selected table lives in a schema the connecting role can't access (SQLSTATE 42501,
            # "permission denied for schema <name>") — most often a non-public schema like `extensions`
            # holding an extension's objects. USAGE on the schema is a prerequisite for reading anything
            # inside it, so granting SELECT on the table alone won't help — distinct from the table/view
            # SELECT denial below, and it must precede the generic "permission denied for" so this
            # USAGE-oriented message is the one selected.
            "permission denied for schema": (
                "PostHog's database role isn't allowed to access a schema that contains one or more of the "
                'tables you selected to sync (PostgreSQL reported "permission denied for schema"). Grant the '
                "connecting role USAGE on that schema and SELECT on the tables in it (for example: "
                "GRANT USAGE ON SCHEMA <schema> TO <role>), or remove those tables from the sync, then "
                "re-enable the sync."
            ),
            "permission denied for": (
                "PostHog's database role isn't allowed to read one or more of the tables you selected to sync "
                '(PostgreSQL reported "permission denied"). Grant the connecting role SELECT on those tables '
                "(for example: GRANT SELECT ON <table> TO <role>), then re-enable the sync."
            ),
            # A custom "app.*" session GUC the connecting role doesn't set — raised (SQLSTATE 42704)
            # by a row-level security policy, view, or connection pooler that reads a per-session
            # setting the application is expected to set (e.g. `current_setting('app.client_id')`).
            # PostHog only ever sets standard parameters (client_encoding, statement_timeout,
            # DateStyle, idle_in_transaction_session_timeout), so an unrecognized `app.*` parameter is
            # always the customer's own setup and is permanent until they change it — retrying just
            # re-hits it. Match the stable "app." namespace prefix; the parameter name after it varies.
            'unrecognized configuration parameter "app.': (
                "Your database expects a session setting that PostHog doesn't provide (PostgreSQL "
                'reported "unrecognized configuration parameter"). This usually comes from a row-level '
                "security policy, view, or connection pooler that reads a custom setting (for example "
                "app.current_tenant). Make that setting optional in your database (for example with "
                "current_setting('setting_name', true)), or remove the affected tables from this sync, "
                "then re-enable the sync."
            ),
            # A row-level security policy on this table (or another table its policy queries) is
            # self-referential, so Postgres can't evaluate it and raises SQLSTATE 42P17 on every
            # read attempt. The raw psycopg message ("infinite recursion detected in policy for
            # relation <name>") is what the activity-level check sees via `str(e)`; match that,
            # excluding the volatile relation name. `InvalidObjectDefinition` — the psycopg
            # exception class name — only appears once Temporal wraps the activity failure, and
            # a wrapped message contains both substrings, so this key must come first: finalization
            # (`update_external_data_job_model`) takes the friendly message from the first matching
            # dict entry, and a `None` class-name match ahead of it would shadow the actionable one.
            # The policy is fixed until the customer edits it, so retrying re-hits the same
            # recursion every attempt.
            "infinite recursion detected in policy": (
                "A row-level security policy on one of your tables refers back to itself (or to "
                "another table whose policy loops back to it), so PostgreSQL can't evaluate it "
                '("infinite recursion detected in policy"). Fix the policy definition to remove the '
                "self-reference, or grant the connecting role BYPASSRLS, then re-enable the sync."
            ),
            "InvalidObjectDefinition": None,
            "Connection refused": None,
            # EHOSTUNREACH — the routing sibling of "Network is unreachable" above. Same
            # unroutable-host class (IPv6-only host, or a firewall dropping our IPs), so surface the
            # same actionable guidance instead of the raw driver text (which echoes the host/IP).
            "No route to host": _HOST_UNREACHABLE_ERROR,
            # The OS-level TCP connect() timing out (strerror(ETIMEDOUT)) instead of getting an
            # immediate refusal or unreachable-route response. Same connect-time host-reachability
            # class as its two siblings above — usually a non-routable host (e.g. a private RDS
            # endpoint) or a firewall silently dropping PostHog's egress IPs — and won't change on
            # retry until the customer fixes the network path.
            "Connection timed out": None,
            "password authentication failed connection": None,
            # TLS ALPN alert (RFC 7301 "no_application_protocol", alert 120) sent by the server
            # during the TLS handshake. libpq (Postgres 17+) offers the "postgresql" ALPN protocol;
            # an endpoint that negotiates ALPN but doesn't accept it rejects the handshake outright.
            # In practice this means the configured host/port isn't a PostgreSQL server speaking TLS
            # — it's an HTTP/proxy/edge endpoint, or simply the wrong port — so retrying re-runs into
            # the same rejection. The raw psycopg message ("... SSL error: tlsv1 alert no application
            # protocol") only matches when require_ssl=False leaves it unwrapped; with require_ssl=True
            # it's surfaced as SSLRequiredError below instead. Match the stable alert text and exclude
            # the volatile host/port so the condition is caught on both paths. Placed before the
            # generic SSL entries so its accurate message wins if both happen to match.
            "no application protocol": (
                "PostHog couldn't complete a TLS handshake with the host and port you configured — "
                'the server rejected the connection during TLS negotiation ("no application '
                "protocol\"). This usually means the host and port don't point at a PostgreSQL server "
                "speaking TLS (for example an HTTP, proxy, or edge endpoint, or the wrong port). "
                "Check your host and port, then re-enable the sync."
            ),
            # libpq emits "received invalid response to SSL negotiation: <byte>" when the server
            # answers its SSLRequest with a byte that isn't 'S'/'N'. In practice the configured
            # host/port isn't a PostgreSQL server speaking SSL — an HTTP/proxy/edge endpoint, the
            # wrong port, or a TCP proxy fronting a paused/deleted database — so retrying re-runs
            # into the same wall. Surfaced raw on both require_ssl paths (postgres.py deliberately
            # does NOT wrap it as SSLRequiredError, whose "enable SSL" message would be misleading).
            # Placed before the generic SSL entries so its accurate message wins. The volatile
            # trailing byte is excluded from the match.
            "received invalid response to SSL negotiation": (
                "PostHog reached the host and port you configured, but the server didn't respond "
                'like a PostgreSQL server during the SSL handshake ("received invalid response to '
                "SSL negotiation\"). This usually means the host and port don't point at a "
                "PostgreSQL server speaking SSL — for example an HTTP, proxy, or edge endpoint, the "
                "wrong port, or a database that's paused or deleted behind a TCP proxy. Check your "
                "host and port, then re-enable the sync."
            ),
            # The plaintext half of the SNI rejection mapped above: with sslmode=prefer libpq
            # retries without SSL after a failed encrypted attempt, and a provider that requires
            # TLS refuses that too with "FATAL: SSL/TLS connection required. Connect with
            # sslmode=require or higher." The "SSL/TLS connection is required" key below is our own
            # `SSLRequiredError` copy and carries an extra word the server message lacks, so it
            # never substring-matched this, and the failure kept being retried. Placed after the
            # "requires connecting via" entry so the host guidance wins when both wordings arrive
            # together.
            "SSL/TLS connection required": (
                'Your database refused an unencrypted connection ("SSL/TLS connection required"). '
                "PostHog only tries an unencrypted connection after an encrypted one fails, so "
                "check that the host for this source is the hostname your database provider gave "
                "you rather than an IP address, then re-enable the sync."
            ),
            **CERTIFICATE_ERRORS,
            **TLS_CONFIGURATION_ERRORS,
            "SSLRequiredError": None,
            "SSL/TLS connection is required": None,
            _SSH_GATEWAY_SESSION_ERROR: _SSH_GATEWAY_UNREACHABLE_SYNC_MESSAGE,
            # paramiko raises a bare, message-less EOFError when the SSH gateway accepts the TCP
            # connection but drops it mid-handshake (a non-SSH service on the port, the bastion
            # refusing PostHog's IPs, a proxy resetting the stream). sshtunnel doesn't wrap it, so
            # without translation it surfaces as an empty-message crash that matches no rule and
            # retries forever. `postgres_source` re-raises it as `_SSH_HANDSHAKE_EOF_ERROR` — same
            # gateway-configuration class as "Could not establish session to SSH gateway" above.
            _SSH_HANDSHAKE_EOF_ERROR: (
                "Could not connect to your SSH tunnel — the gateway accepted the connection but "
                "closed it during the SSH handshake. Check that the SSH host and port point to an "
                "SSH server (not the database port), that the bastion is running and reachable, and "
                "that PostHog's IP addresses are allowed through its firewall, then re-enable the sync."
            ),
            # Raised by `SSHTunnel.get_tunnel` when `is_auth_valid()` fails — the SSH tunnel private
            # key can't be parsed, or password auth is missing a username/password. The auth config
            # is fixed, so retrying just replays the same invalid credentials. The streaming path
            # already classifies this via `Any_Source_Errors`, but schema discovery only consults
            # the per-source dict, so without this entry discovery keeps retrying and reporting the
            # customer's misconfig as error-tracking noise on every run.
            "SSHTunnel auth is not valid": (
                "Your SSH tunnel credentials are not valid. Check the SSH authentication details "
                "(private key, passphrase, or username and password) on the source's SSH tunnel "
                "configuration, then re-enable the sync."
            ),
            "server login has been failing": (
                "Your database's connection pooler (for example PgBouncer) reported that it has "
                'repeatedly failed to connect to the backend database ("server login has been '
                'failing"). This usually means the database is unreachable, refusing connections, or '
                "the pooler's credentials for the database are wrong. Check that the database is "
                "running and reachable from your pooler, then re-enable the sync."
            ),
            "exceeded the compute time quota": (
                "Your database provider has suspended the database because the account or project "
                'exceeded its compute-time quota ("exceeded the compute time quota"). PostHog can\'t '
                "connect until the database is available again. Upgrade your provider's plan or wait "
                "for the quota to reset, then re-enable the sync."
            ),
            # The same provider family (observed on Neon) blocks the handshake when the project's
            # data-transfer allowance is spent, wording it as a plain libpq ERROR rather than a
            # connection failure. The block only lifts when the customer upgrades the plan or the
            # billing period resets, so a whole-activity retry re-hits it exactly like the
            # compute-time quota above. Match the stable quota phrase and exclude the volatile
            # host/IP and port libpq prefixes it with.
            "exceeded the data transfer quota": (
                "Your database provider blocked the connection because your project exceeded its data "
                "transfer quota. Upgrade your provider's plan or wait for the quota to reset, then "
                "re-enable the sync."
            ),
            # A Neon-style proxy refuses the connection because the compute endpoint itself has been
            # disabled — distinct from the quota entries above, which describe a database that's
            # still enabled but out of allowance. A disabled endpoint doesn't auto-wake on connect
            # like a normally suspended one; only an explicit API/console call re-enables it, so every
            # retry re-hits the same refusal. Match the stable provider sentence; it carries no host
            # or account detail.
            "The endpoint has been disabled": (
                "Your database provider has disabled the compute endpoint, so PostHog can't connect "
                '("The endpoint has been disabled"). This usually happens when a usage limit is '
                "exceeded or the endpoint was disabled manually. Re-enable the endpoint from your "
                "provider's dashboard or API, then re-enable the sync."
            ),
            # The same provider family names some quotas in the refusal and others not at all
            # ("has exceeded the quota"), so the two keys above miss those wordings and the raw
            # libpq line — carrying the customer's host and port — is retried and then stored.
            # Every variant ends in the same provider sentence, so match that instead of each
            # quota name. Placed last so the two entries above keep their more specific copy.
            "quota. Upgrade your plan to increase limits": (
                "Your database provider blocked the connection because your project exceeded a plan "
                "quota. Upgrade the plan or wait for the quota to reset, then re-enable the sync."
            ),
            # A database proxy (observed on Prisma Accelerate) refuses the connection because the
            # account hit a plan limit, reporting "Your account has restrictions: planLimitReached".
            # The restriction is account-level state only the customer can lift (upgrade the plan or
            # contact the provider), so every retry re-hits the same refusal. Match the stable
            # camelCase reason code, which carries no host or account detail.
            "planLimitReached": (
                "Your database provider has restricted the account because a plan limit was reached, "
                "so PostHog can't connect. This usually comes from a database proxy such as Prisma. "
                "Upgrade the plan or contact your provider to lift the restriction, then re-enable "
                "the sync."
            ),
            # The billing sibling of the code above, from the same restriction sentence: the proxy
            # refuses the connection because an invoice is unpaid. Only the customer's billing
            # settles it, so every retry re-hits the refusal. Match the stable camelCase reason code.
            "unpaidPlanInvoice": (
                "Your database provider has restricted the account over an unpaid invoice, so PostHog "
                "can't connect. Settle it with your provider, then re-enable the sync."
            ),
            # Any other restriction reason from that same sentence. The reason codes are the
            # provider's own and open-ended, so without this catch-all the next one burns a job on
            # every schedule and stores the raw refusal — which libpq prefixes with the customer's
            # host and port. Placed after the two specific codes, whose guidance is more actionable,
            # because finalization takes the first matching entry.
            "Your account has restrictions": (
                "Your database provider has restricted the account, so PostHog can't connect. Contact "
                "your provider to lift the restriction, then re-enable the sync."
            ),
            # The provider has put the cluster into read-only mode, so it rejects our read (the
            # server-side cursor runs its SELECT inside a read/write transaction). PlanetScale's
            # pg_readonly reports "invalid statement because cluster is read-only"; the cluster only
            # leaves this state once the customer restores write access (free up storage, upgrade the
            # plan), so a whole-activity retry re-reads into the same wall. Match the stable phrase and
            # exclude the volatile leading "pg_readonly:" prefix and trailing docs URL.
            "cluster is read-only": (
                "Your database provider has put the database cluster into read-only mode, so it's "
                'rejecting PostHog\'s queries ("cluster is read-only"). Providers such as PlanetScale '
                "do this when a storage or usage limit is exceeded. Restore write access to the cluster "
                "(for example free up storage or upgrade your plan), then re-enable the sync."
            ),
            # A physical standby / read replica started with `hot_standby = off` refuses every
            # connection while in recovery, raising SQLSTATE 57P03 "FATAL: the database system is not
            # accepting connections / DETAIL: Hot standby mode is disabled". It will never serve read
            # queries until hot_standby is enabled (a config change + restart) or the replica is
            # promoted to primary, so a whole-activity retry re-hits the same wall every time. Match
            # the stable DETAIL, NOT the broad "the database system is not accepting connections" — that
            # message also fires transiently while a server is starting up, shutting down, or failing
            # over and must stay retryable (see the "the database system is starting up" mapping above).
            "Hot standby mode is disabled": (
                "PostHog connected to a PostgreSQL standby (read replica) that isn't accepting "
                'connections because hot standby is turned off ("Hot standby mode is disabled"). '
                "Enable hot_standby on the replica and restart it, or point this source at the primary "
                "database, then re-enable the sync."
            ),
            # Postgres refuses to scan a temporary or unlogged relation on a hot standby:
            # SQLSTATE 0A000 "cannot access temporary or unlogged relations during recovery".
            # Neither relation type is WAL-logged, so a physical replica never receives their
            # data — this is permanent for as long as the relation stays temporary/unlogged and
            # the connection stays pointed at a standby, unlike "the database system is starting
            # up" above (kept retryable there because it comes from a server not yet accepting
            # connections at all, a condition that clears on its own). Match the stable Postgres
            # message verbatim; it names no volatile detail.
            "cannot access temporary or unlogged relations during recovery": (
                "This relation is temporary or unlogged, and PostgreSQL doesn't replicate temporary "
                'or unlogged relations to read replicas ("cannot access temporary or unlogged '
                'relations during recovery"). Point this source at the primary database. If this is '
                "an unlogged table, change it to a regular (logged) table, then re-enable the sync."
            ),
            # SQLSTATE 57P03 with the message "database <name> is not currently accepting connections":
            # the server is up (it answered with a FATAL) but the target database has datallowconn
            # turned off, or a managed provider has paused/suspended it (e.g. an inactive Supabase
            # project). Deterministic until the customer restores it, so a whole-activity retry re-hits
            # the same refusal — distinct from the transient "the database system is not yet accepting
            # connections" startup refusal kept retryable in postgres.py (which reads "not yet", not "not
            # currently"). Match the stable phrase and exclude the volatile database name.
            "is not currently accepting connections": (
                "The database you selected to sync isn't accepting new connections right now — this "
                "usually means it's paused or set to disallow connections (managed providers such as "
                "Supabase pause inactive projects). Resume or reactivate the database, then re-enable "
                "the sync."
            ),
            # A single recovery conflict ("conflict with recovery") is transient and retried in-process,
            # so it stays retryable. This abort is only raised once those retries are exhausted — by then
            # the condition is sustained and a whole-activity retry just re-reads from offset 0 into the
            # same wall, so it's non-retryable. Substring excludes the volatile retry count.
            "kept canceling reads due to conflict with recovery": (
                "PostHog repeatedly hit Postgres recovery conflicts while reading from your read replica "
                '("canceling statement due to conflict with recovery"). This happens when the replica must '
                "apply changes from the primary that remove rows the sync is still reading. Increase "
                "max_standby_streaming_delay on the replica, enable hot_standby_feedback, or point the "
                "connection at the primary database, then re-enable the sync."
            ),
            # A recovery conflict on a full-table read of a table with no unique, non-NULL key. The
            # re-read can only be paged by seeking on such a key, so there is no safe page order and
            # a whole-activity retry re-reads into the same wall. Non-retryable for that reason,
            # unlike the same conflict on a table that has a key, which stays retryable.
            "no key that can resume a canceled read": (
                "Your read replica canceled the sync's read of this table "
                '("canceling statement due to conflict with recovery"). To resume the read, PostHog '
                "needs a column that is unique and never null, and this table doesn't have one. "
                "Without it, reading the table again would duplicate or miss rows. Add a primary key "
                "to the table, increase max_standby_streaming_delay on the replica, enable "
                "hot_standby_feedback, or point the connection at the primary database, then "
                "re-enable the sync."
            ),
            # Activity-layer twin of the `QueryTimeoutException` key above, for the read-replica path:
            # when a recovery conflict forces the offset-chunking fallback and a chunk then hits the
            # 10-minute statement_timeout, `get_rows` raises `QueryTimeoutException` with this message.
            # The class-name key only matches once Temporal wraps the failure; the activity-level check
            # sees the raw `str(e)`, which is the bare message with no class name. Without a message key
            # the timeout goes unrecognised there and the activity burns its full retry budget re-reading
            # from the start into the same conflicting, overloaded replica before the workflow gives up.
            # Match the stable leading phrase of our own crafted message.
            "Reading from your read replica timed out": None,
            "DiskFull": "Source database ran out of disk space. Free up disk space on your database server or add an index on your incremental field to reduce temp file usage.",
            "No space left on device": "Source database ran out of disk space. Free up disk space on your database server or add an index on your incremental field to reduce temp file usage.",
            # The source server itself ran out of memory (PostgreSQL SQLSTATE 53200, psycopg's
            # `OutOfMemory`) — "out of memory ... Failed on request of size N in memory context ...".
            # We've seen it fire even on the tiny schema-discovery queries in `_get_table` (a few KB
            # in server-side contexts like "MessageContext" / "get_actual_variable_range workspace"),
            # which means the server is memory-starved regardless of our workload — an undersized
            # instance, work_mem set too high, or too many concurrent connections. Retrying re-reads
            # into the same wall, so it's non-retryable like the disk-full siblings above (same class
            # 53 "insufficient resources"). The lowercase message matches both the raw activity-level
            # str(e) and the Temporal-wrapped "OutOfMemory: ..." workflow-level form. The volatile
            # request size and memory-context name are excluded from the match.
            "out of memory": (
                "Your database server ran out of memory while PostHog was reading from it "
                '(PostgreSQL reported "out of memory"). This usually means the server is undersized, '
                "work_mem is set too high, or too many connections are competing for memory. Reduce "
                "memory pressure on your database (for example lower work_mem, reduce concurrent "
                "connections, or increase the instance's memory), then re-enable the sync."
            ),
            # PostgreSQL's allocator rejects a request it can't service, raised via a bare `elog`
            # that carries no specific SQLSTATE and so surfaces as the internal-error class (XX000,
            # psycopg's `InternalError_`): "invalid memory alloc request size <n>". Observed while
            # streaming rows through a server-side cursor (see `get_rows`) with the requested size
            # wrapped to just under UINT64_MAX — the signature of a corrupted length field in the
            # row's own stored data (for example a damaged TOAST pointer), not anything in our query.
            # The corruption lives in the source row, so retrying re-reads into the same wall every
            # time. The volatile request size is excluded from the match.
            "invalid memory alloc request size": (
                "PostgreSQL refused to allocate memory while reading a row from one of your tables "
                '("invalid memory alloc request size"). This usually means that row\'s stored data is '
                "corrupted on the source database (for example a damaged TOAST value), rather than a "
                "problem with the sync. Check this table for data corruption (for example with "
                "pg_amcheck), then repair or remove the affected rows and re-enable the sync."
            ),
            # The same damage reported through the wordings that name the page instead of the
            # allocation: a TOAST row whose out-of-line chunks are gone, an index page that reads
            # back as zeroes, and a heap or index page the server could not read at all. We only
            # ever run `SELECT ... FROM <relation>`, so each one is damage on the customer's side,
            # fixed to the affected page, and every retry re-reads that page into the same error.
            # The volatile chunk and block numbers and relation names are excluded from the match.
            "missing chunk number": _SOURCE_PAGE_CORRUPTION_ERROR,
            "unexpected zero page": _SOURCE_PAGE_CORRUPTION_ERROR,
            "could not read block": _SOURCE_PAGE_CORRUPTION_ERROR,
            # The server failed to open a relation's underlying file at all, rather than failing to
            # read a block from one already open — psycopg's `IoError` (SQLSTATE 58030), raised as
            # `could not open file "base/<db>/<relfilenode>": <errno message>`. Match only the
            # "Input/output error" (EIO) errno text, the signal for a failing disk or filesystem,
            # the same family as the page-level errors above. Matching the bare "could not open
            # file" prefix instead would also catch "Too many open files" (EMFILE/ENFILE), a
            # file-descriptor exhaustion that clears once load on the source drops, so that case
            # must stay retryable. The volatile file path is excluded from the match.
            "Input/output error": _SOURCE_PAGE_CORRUPTION_ERROR,
            # The server's dynamic loader failed to `dlopen()` a native extension library it needs
            # to evaluate a column or function — `UndefinedFile` (SQLSTATE 58P01), observed as
            # PostGIS's library failing to load because the server is missing GEOS, one of its own
            # OS-level dependencies: `could not load library "...": libgeos_c.so.1: cannot open
            # shared object file: No such file or directory`. The missing library lives in the
            # server's own package install, not anything in our query, so every retry dlopens the
            # same absent file. `dlerror()` reports the same "cannot open shared object file:"
            # prefix for any errno, including transient `EMFILE`/`ENFILE` ("Too many open files")
            # when the server has exhausted file descriptors for an otherwise-installed library —
            # the sibling trap the file-descriptor-exhaustion case above guards against. Match the
            # specific "No such file or directory" (`ENOENT`) reason so that case stays retryable,
            # and exclude the volatile library path, which embeds the server's build/version.
            "cannot open shared object file: No such file or directory": (
                "Your PostgreSQL server failed to load a native extension library it needs to read "
                'this data ("could not load library ... cannot open shared object file"). This '
                "usually means the extension (for example PostGIS) is missing one of its own "
                "OS-level dependencies on the database server. Reinstall or repair the extension's "
                "dependencies on your database server, or ask your database provider to, then "
                "re-enable the sync."
            ),
            # Raised when a Postgres numeric value cannot be represented in any Delta-compatible
            # decimal type — the pipeline falls back through the best-fit decimal and
            # `decimal256(76, 32)` before giving up. Only triggers when source data genuinely
            # exceeds Delta Lake's decimal budget (precision > 76 or scale > 32); retrying won't
            # help because the value shape is fixed in the source.
            "Cannot build decimal array from values": "One of your numeric columns contains values that exceed our decimal storage limits (max precision 76, max scale 32). Please constrain the column with a lower precision/scale, cast it to text in a view, or round the values at the source.",
            # Raised when an integer column's source type was widened (e.g. `integer` → `bigint`)
            # after the destination table was created with the narrower type. Delta Lake can't widen
            # an existing column in place, so retrying won't help — the table must be reset and
            # fully re-synced to adopt the new type.
            "Source column type changed": "A column's type changed in your source database (for example an integer column was widened to bigint) and no longer fits the type we stored. We can't widen an existing column in place — please reset and fully re-sync this table to adopt the new type.",
            # Raised by the source Postgres when the incremental query compares an integer/bigint
            # column against a non-integer cursor value, e.g. `WHERE "id" > '1.5'` or
            # `WHERE "id" > '2026-04-26T20:58:57.557000'`. `_build_query` renders the stored
            # `incremental_field_last_value` as a SQL literal, so a fractional/timestamp-shaped
            # cursor produces `InvalidTextRepresentation: invalid input syntax for type integer` (or
            # `bigint`, depending on the column's declared width). This is deterministic — every retry
            # re-runs the identical failing query — and signals a type mismatch between the
            # incremental field and its data. The volatile offending value is excluded from the match.
            # Coercing the cursor here would change sync semantics (risk of skipped/duplicated rows),
            # so stop and ask the user to reset.
            "invalid input syntax for type integer": "PostHog tried to resume this table's incremental sync from a non-integer cursor value against an integer incremental field, which your database rejects. This usually means the incremental field's type doesn't match its data. Please reset and fully re-sync this table, or pick a different incremental field.",
            "invalid input syntax for type bigint": "PostHog tried to resume this table's incremental sync from a non-integer cursor value against a bigint incremental field, which your database rejects. This usually means the incremental field's type doesn't match its data. Please reset and fully re-sync this table, or pick a different incremental field.",
            # Same mechanism as the integer/bigint keys above, but for a column whose declared type
            # changed to boolean at the source after it was picked as the incremental field (e.g. an
            # integer status column altered to `boolean`). `IncrementalFieldType` has no boolean
            # variant, so this never happens for a freshly configured field — only when the source
            # column's type drifted out from under an already-stored cursor. The stored watermark no
            # longer parses against the column's new type, and every retry re-runs the identical
            # failing query, so stop and ask the user to reset.
            "invalid input syntax for type boolean": "PostHog tried to resume this table's incremental sync from a cursor value that your database can no longer parse as a boolean. This usually means the incremental field's column type changed at the source after this sync started. Please reset and fully re-sync this table, or pick a different incremental field.",
            # Raised (ObjectNotInPrerequisiteState, SQLSTATE 55000) when a selected materialized view
            # was created `WITH NO DATA` and never refreshed — every SELECT against it fails until the
            # customer runs `REFRESH MATERIALIZED VIEW`. Deterministic and outside our control, so
            # retrying just re-reads into the same error. Match the stable message fragment and exclude
            # the volatile view name.
            "has not been populated": (
                "One of the materialized views you selected to sync hasn't been populated yet "
                '(PostgreSQL reported "has not been populated"). Run REFRESH MATERIALIZED VIEW on it in '
                "your database so it contains data, then re-enable the sync."
            ),
            # Also ObjectNotInPrerequisiteState (SQLSTATE 55000), raised while reading a selected
            # view whose own definition queries the pg_stat_statements extension (e.g. a
            # slow-queries monitoring view) when that extension's module isn't loaded via the
            # server's `shared_preload_libraries` setting. Loading it needs a postgresql.conf edit
            # and a server restart, which only the customer's database admin can do — deterministic
            # and outside our control, so retrying just re-reads into the same error. The message is
            # a fixed PostgreSQL string with no volatile parts to exclude.
            "pg_stat_statements must be loaded via": (
                "A view you're syncing queries the pg_stat_statements extension, which your "
                "PostgreSQL server hasn't loaded (\"pg_stat_statements must be loaded via "
                "'shared_preload_libraries'\"). Add it to shared_preload_libraries in postgresql.conf "
                "and restart your database server, or remove that view from the sync, then re-enable "
                "the sync."
            ),
            # Raised by Postgres while reading a view/materialized view whose own definition calls
            # `jsonb_each()` (or `jsonb_each_text()`) on a jsonb value that isn't an object for some
            # rows (a JSON array, scalar, or `'null'`). We only ever run `SELECT ... FROM <relation>`;
            # the function lives in the customer's view definition. The failure is deterministic
            # against the source data, so retrying re-evaluates the same view and hits the same row.
            "cannot call jsonb_each on a non-object": "A view you're syncing calls jsonb_each() on a JSON value that isn't an object for at least one row, so Postgres can't evaluate the view and we can't read it. Guard the call in your view definition (for example only call jsonb_each() when jsonb_typeof(col) = 'object'), or remove that view from the sync.",
            "cannot call jsonb_each_text on a non-object": "A view you're syncing calls jsonb_each_text() on a JSON value that isn't an object for at least one row, so Postgres can't evaluate the view and we can't read it. Guard the call in your view definition (for example only call jsonb_each_text() when jsonb_typeof(col) = 'object'), or remove that view from the sync.",
            # Sibling of the jsonb_each case above: a view's own definition deletes a key/path from a
            # jsonb column with the `#-` operator (or `jsonb_delete_path()`) and the column is a scalar
            # jsonb value (not an object or array) for at least one row — Postgres can only delete a
            # path from inside an object or array. We only ever run `SELECT ... FROM <relation>`; the
            # expression lives in the customer's view definition, so it's deterministic against the
            # source data and retrying re-evaluates the same view into the same row.
            "cannot delete path in scalar": "A view you're syncing deletes a key or path from a JSON value with the #- operator (or jsonb_delete_path()), and that value is a scalar for at least one row, so Postgres can't evaluate the view and we can't read it. Guard the call in your view definition (for example only delete the path when jsonb_typeof(col) is 'object' or 'array'), or remove that view from the sync.",
            # A selected relation's own definition calls date_trunc()/extract() with a unit
            # PostgreSQL doesn't support for the interval type (SQLSTATE 0A000) — e.g.
            # `date_trunc('week', some_interval_column)`, since week truncation is only defined
            # for timestamp/timestamptz, not interval. We only ever run `SELECT ... FROM
            # <relation>`; the expression lives in the customer's own generated column or view
            # definition, so it's deterministic against the schema and retrying re-evaluates the
            # same relation into the same wall.
            "not supported for type interval": (
                "A table or view you're syncing has a computed column or definition that calls "
                "date_trunc() or extract() with a unit PostgreSQL doesn't support for interval "
                'values (PostgreSQL reported "not supported for type interval") — for example '
                "truncating to a week on an interval column, which is only supported on "
                "timestamps. Update that column's definition to use a supported unit, or remove "
                "it from the sync, then re-enable the sync."
            ),
            # A selected relation's own definition writes to the database while we read it — a view or
            # trigger that calls a function which runs REFRESH MATERIALIZED VIEW (or INSERT/UPDATE/DELETE).
            # We read inside a read-only transaction and never write to the source, so Postgres rejects
            # the write with SQLSTATE 25006 "cannot execute <stmt> in a read-only transaction". The write
            # lives in the customer's schema and is deterministic, so retrying re-reads into the same
            # wall. Match the stable read-only-transaction phrase and exclude the volatile statement
            # kind and relation name; it appears in both the raw activity-level str(e) and the
            # Temporal-wrapped "ReadOnlySqlTransaction: ..." workflow-level form.
            "in a read-only transaction": (
                "One of the tables or views you selected to sync tries to write to your database while "
                "PostHog is reading it (for example a view or trigger that refreshes a materialized "
                "view), and PostHog reads inside a read-only transaction so the write is rejected "
                '("cannot execute ... in a read-only transaction"). PostHog never writes to your '
                "source. Remove that relation from the sync, or change its definition so reading it "
                "doesn't perform a write, then re-enable the sync."
            ),
            # A selected relation is a postgres_fdw foreign table and the connecting role has no user
            # mapping for the foreign server it points at, so every SELECT fails with
            # "UndefinedObject: user mapping not found for user <user>, server <server>" (SQLSTATE
            # 42704). The mapping is fixed server-side config only the customer can create, so
            # retrying re-reads into the same wall. Match the stable fragment and exclude the volatile
            # user/server names.
            "user mapping not found for": (
                "One of the tables you selected to sync is a foreign table (postgres_fdw), and "
                "PostHog's database role has no user mapping for the foreign server it points at "
                '(PostgreSQL reported "user mapping not found"). Create a user mapping for the '
                "connecting role on that foreign server (CREATE USER MAPPING ...), or remove the "
                "foreign table from the sync, then re-enable the sync."
            ),
            # A selected relation is a postgres_fdw foreign table whose locally-declared enum column
            # doesn't match the data actually stored on the remote server — the remote row holds a
            # label the local enum type doesn't define (SQLSTATE 22P02, "invalid input value for enum
            # <type>: <value>"). Postgres enforces enum labels at write time on ordinary tables, so
            # this can only surface when reading through a foreign table's separately-declared type.
            # The schema drift lives on the customer's side and is deterministic, so retrying re-reads
            # into the same row every time. Match the stable message and exclude the volatile enum
            # type name and offending value.
            "invalid input value for enum": (
                "One of the tables you selected to sync is a foreign table (postgres_fdw) whose "
                "locally-declared enum column doesn't match the data on the remote server "
                '(PostgreSQL reported "invalid input value for enum"). Update the local enum type to '
                "include the value used on the remote server, or remove the foreign table from the "
                "sync, then re-enable the sync."
            ),
            # A selected relation is a postgres_fdw foreign table whose locally-declared character
            # column is narrower than the data actually stored on the remote server (SQLSTATE 22001,
            # "value too long for type character varying(<n>)"). Postgres enforces length constraints
            # at write time on ordinary tables, so this can only surface via a foreign table's
            # separately-declared width. The schema drift lives on the customer's side and is
            # deterministic, so retrying re-reads into the same row every time. Match the stable
            # message and exclude the volatile declared width and the CONTEXT line's column/table names.
            "value too long for type character": (
                "One of the tables you selected to sync is a foreign table (postgres_fdw) whose "
                "locally-declared column is narrower than the data on the remote server "
                '(PostgreSQL reported "value too long for type character..."). Widen the local '
                "column's declared length to match the remote server, or remove the foreign table "
                "from the sync, then re-enable the sync."
            ),
            # A selected relation is a foreign table (postgres_fdw, or a wrapper such as Supabase's
            # "Wrappers" extension) whose locally-declared column is a timestamp/date type, but the
            # remote server returns a value that doesn't parse as one (SQLSTATE 22007). Postgres
            # enforces type validity at write time on ordinary tables, so this can only surface via a
            # foreign table's separately-declared type reading data the remote side never validated
            # against it — for example a text "\N" NULL marker left over from a text-format export
            # that the remote side or wrapper didn't translate to a real NULL. The mismatch lives on
            # the customer's side and is deterministic, so retrying re-reads into the same row every
            # time. Match the stable message and exclude the volatile offending value.
            "invalid input syntax for type timestamp": (
                "One of the tables you selected to sync is a foreign table whose locally-declared "
                "column is a timestamp type, but the remote server returned a value that isn't a "
                'valid timestamp (PostgreSQL reported "invalid input syntax for type timestamp"). '
                'This can happen when a NULL marker from a text-format export (for example "\\N") '
                "wasn't translated to a real NULL. Fix the remote data or the foreign table's column "
                "type, or remove the foreign table from the sync, then re-enable the sync."
            ),
            # A value that isn't a uuid reached a uuid column (InvalidTextRepresentation, SQLSTATE
            # 22P02). Ordinary tables validate uuid values at write time, so the value comes from the
            # customer's side: a foreign table or a view that casts text to uuid, or a row filter on a
            # uuid column. Row filter validation treats uuid as a plain string, so it accepts any
            # value. No query PostHog builds casts to uuid, and uuid is never an incremental field
            # type. Every retry runs the same statement again. The volatile value is excluded.
            "invalid input syntax for type uuid": (
                "PostgreSQL rejected a value that isn't a valid UUID for a uuid column "
                '("invalid input syntax for type uuid"). If this table has a row filter on a uuid '
                "column, change the filter value to a valid UUID. Otherwise the table is likely a view "
                "or foreign table that converts text to uuid, so fix the data or the column type, or "
                "remove the table from the sync. Then re-enable the sync."
            ),
            # Raised (DivisionByZero, SQLSTATE 22012) while Postgres evaluates a row during the main
            # `SELECT ... FROM <relation>` read. We only ever select configured columns and apply the
            # customer's own row filters; the division lives in the relation's own definition — a
            # generated/computed column, or a view that divides by another column or expression that
            # is zero for at least one row. Deterministic against the source data, so every retry
            # re-evaluates the same relation into the same row.
            "division by zero": (
                "A table or view you're syncing has a computed column or definition that divides by "
                'zero for at least one row (PostgreSQL reported "division by zero"). Guard the '
                "division in that column or view definition (for example with a CASE or NULLIF), or "
                "remove it from the sync, then re-enable the sync."
            ),
            # A view, computed column, or RLS policy in the customer's own schema calls a PL/pgSQL
            # function that does `FOREACH var IN ARRAY <expr>`, where `<expr>` evaluates to NULL for
            # at least one row (NullValueNotAllowed, SQLSTATE 22004) — Postgres's FOREACH never
            # accepts a null array. We only ever run `SELECT ... FROM <relation>`; the function lives
            # in the customer's own schema and runs on every row, so it fails identically on every
            # retry. Match the stable error text and exclude the volatile CONTEXT line naming the
            # function and line number.
            "FOREACH expression must not be null": (
                "A view, column, or policy you're syncing calls a function in your database that "
                "loops over an array with FOREACH, and that array is null for at least one row "
                '("FOREACH expression must not be null"). Guard the function against a null array '
                "(for example with COALESCE(expr, '{}')), or remove the affected table or view from "
                "the sync, then re-enable the sync."
            ),
            # A view or computed column in the customer's own schema calls a PL/pgSQL function that
            # enforces its own access check and raises a custom RAISE EXCEPTION when it finds no
            # user context — commonly a Supabase helper keyed off auth.uid(), which Supabase's
            # PostgREST layer populates per-request but a direct database connection like ours never
            # sets. We only ever run `SELECT ... FROM <relation>`; the check lives in the customer's
            # own function and runs on every row, so it fails identically on every retry. Match the
            # stable guard message and exclude the volatile CONTEXT line naming the function and
            # line number.
            "Access denied: No user ID provided": (
                "A view or column you're syncing calls a function in your database that checks for "
                'a signed-in user and rejects the read when none is present ("Access denied: No '
                'user ID provided"). This usually means the function depends on request-scoped auth '
                "context (for example Supabase's auth.uid()) that a direct database connection like "
                "PostHog's never has. Update the function to allow the connecting role through, or "
                "remove the affected view or column from the sync, then re-enable the sync."
            ),
        }

    def get_retryable_errors(self) -> set[str]:
        # `get_rows` already retries a mid-stream drop in-process (reconnect, or fall back to
        # offset chunking) — see `_CONNECTION_DROPPED_ERROR_SUBSTRINGS` /
        # `_POOLER_CONNECTION_DROPPED_ERROR_SUBSTRINGS` in postgres.py. It only reaches here once
        # that in-process handling gives up (e.g. a full-table scan can't safely resume once rows
        # have been yielded, since OFFSET has no stable ORDER BY to resume from, or the drop
        # recurs on every reconnect attempt within `_connect_with_dropped_retry`'s bounded budget).
        # Temporal then retries the whole activity and the failure is transient and
        # self-recovering, so classify it here too — otherwise `_handle_import_error` logs it at
        # `exception` on every occurrence, flooding error tracking with a self-recovering failure
        # (e.g. a cloud provider terminating a backend for maintenance/failover, or a pooler whose
        # connection pool stays saturated longer than the in-process retry budget).
        #
        # `_SERVER_STARTING_UP_ERROR_SUBSTRINGS` covers the connect-time siblings of the same class:
        # a primary/standby booting, replaying WAL after a crash, or a smart/fast shutdown refusing
        # new connections while the source is going down — all retried in-process by the
        # offset-chunking reconnect, same exhausted-budget fallback as above.
        #
        # `_SERVICE_UNAVAILABLE_ERROR_SUBSTRING` is a bare proxy/pooler "service temporarily
        # unavailable" refusal at connect time — no lifecycle state, no capacity limit, just a brief
        # outage on the layer in front of Postgres. Same self-recovering shape, same in-process retry
        # via `_is_dropped_or_connect_timeout` / `_is_dropped_or_connection_limit`.
        #
        # `_CONNECTION_LIMIT_ERROR_SUBSTRINGS` (e.g. "remaining connection slots are reserved") is a
        # connect-time capacity refusal already retried in-process by `_connect_with_dropped_retry` /
        # `_is_dropped_or_connection_limit`. A slot frees the moment another connection closes, so a
        # sustained shortage that outlasts that budget is still transient — the same
        # reaches-here-only-after-internal-retries-exhaust case as the other entries.
        #
        # Reusing the actual substring tuples postgres.py retries on (rather than a hand-picked
        # subset) keeps this in sync as new transient classes are added there — a substring added
        # to one of those tuples without a matching update here would otherwise keep reporting a
        # self-recovering failure to error tracking on every occurrence.
        #
        # "conflict with recovery" is the same class again: `get_rows` only applies its in-process
        # recovery-conflict retry (chunk-shrinking offset/keyset fallback) once it has classified the
        # connection as a read replica. That classification runs on a setup connection, separate from
        # the one that serves the read, so a pooled or multi-node reader endpoint can route the two to
        # different backends and still hit a genuine hot-standby conflict on the read connection while
        # `using_read_replica` is False. The single-conflict message reaching here (as opposed to the
        # "kept canceling reads..."/"no key that can resume..." messages above, which are the
        # exhausted-retry abort and stay non-retryable) is the same self-recovering condition.
        # The bounded lookup in front of every connect raises these two when the resolver does not
        # answer in time or answers "try again". Neither is a verdict on the host, and a fresh
        # attempt recovers, so they belong with the other self-recovering connect failures.
        #
        # `CLIENT_DEADLINE_ERROR` is the client-side statement deadline. It acts only when the
        # server's own statement timeout did not, so it reports a pooler or a server that stopped
        # answering, not a query that is too slow for its index.
        #
        # "canceling statement due to user request" (psycopg's `QueryCanceled`) reaching here is
        # *not* our own client-side deadline — that path always converts an expired deadline's
        # cancel into `ClientDeadlineExceededError` first (see `client_side_deadline`). This is the
        # raw message, so either our own watchdog's cancel request landed on a later statement on
        # the same connection after its own statement already finished (the race
        # `_StatementWatchdog.finish` documents), or something external — a pooler recycling the
        # connection mid-query, or an admin cancel — canceled it. Neither says anything about this
        # query or schema, and a retry runs on a fresh connection, so it's self-recovering like the
        # other entries here rather than a verdict to stop retrying.
        #
        # `_SSH_FORWARD_FAILED_ERROR` reaches here once `_connected_ssh_tunnel`'s own ~14 second
        # retry gives up opening the port forward to the database behind the bastion. See its
        # definition above for why that stays retryable rather than disabling the schema.
        #
        # `_CONNECT_TIMEOUT_ERROR`, `_POOLER_AUTH_CIRCUIT_BREAKER_ERROR` and
        # `_DATABASE_UUID_NOT_FOUND_ERROR` are temporary refusals at connect time. See their
        # definitions above for why none of them disables the schema.
        #
        # "TransactionRetryWithProtoRefreshError" is CockroachDB's serialization-conflict wrapper
        # (its wire protocol is Postgres-compatible, so customers configure it as a plain Postgres
        # source — see the TABLESAMPLE workarounds in postgres.py). It covers every conflict reason
        # CockroachDB nests under it (read-within-uncertainty-interval, write-too-old, ...), unlike
        # "conflict with recovery" above, which is specifically Postgres hot-standby wording and
        # never appears in CockroachDB's message. CockroachDB expects the whole transaction to be
        # retried on conflict, which is exactly what letting this propagate to Temporal's
        # whole-activity retry does, so it's the same self-recovering class as the other entries here.
        #
        # `_FOREIGN_SERVER_UNREACHABLE_ERROR` (see `ForeignServerUnreachableError`) is the same
        # self-recovering shape again, for a postgres_fdw foreign table's own downstream server
        # rather than the direct connection. Without it here, every occurrence of an otherwise
        # transient foreign-server blip would still be logged at `exception` and flood error
        # tracking, the exact failure mode this set exists to avoid.
        #
        # `_FULL_TABLE_TIMEOUT_ERROR` is a full-table read cut off by the customer's own
        # statement_timeout. It stays retryable on purpose, because a full-table read restarts
        # from scratch and can finish on a later attempt. Without it here, `_handle_import_error`
        # reports every attempt as a PostHog exception.
        #
        # "canceling statement due to statement timeout" reaching here is a genuine server-side
        # statement_timeout cancellation that nothing converted first — unlike the data-read path
        # (`get_rows`'s offset chunking and server-cursor FETCH), which always converts this into a
        # more specific exception (`_statement_timeout_as_non_retryable`, `_full_table_timeout_error`,
        # `_keyset_page_timeout_error`) before it can propagate, and unlike the whole-schema catalog
        # scan in `_schemas_from_conn`, which converts it to the non-retryable
        # `_schema_discovery_timeout_error` because its cost scales with the schema. The one place
        # that currently leaves this raw is `_get_table`'s own per-table catalog probes (the
        # materialized-view/view checks, the column metadata SELECT) — each a cheap, single-table
        # lookup that normally finishes in milliseconds, so a timeout there points at something
        # external (a pooler that ran `_get_table`'s own `SET statement_timeout` and the next
        # statement on different backends, or a lock another session holds), not a query doomed to
        # repeat the same failure. A fresh connection on retry can land on a backend without that
        # problem, so it's self-recovering like the other entries here.
        #
        # "canceling statement due to lock timeout" (`psycopg.errors.LockNotAvailable`) is a
        # concurrent DDL/VACUUM FULL holding ACCESS EXCLUSIVE against our ACCESS SHARE — transient,
        # since the lock frees once that other transaction ends. `get_rows`'s server-cursor DECLARE
        # and keyset-page reads already retry it in-process with backoff
        # (`_MAX_INITIAL_READ_LOCK_TIMEOUT_RETRIES`, `_MAX_KEYSET_PAGE_LOCK_RETRIES` in postgres.py)
        # and only re-raise the raw error once that budget is spent; `_has_duplicate_primary_keys`'s
        # cheap pre-read probe doesn't retry in-process at all and re-raises immediately via its own
        # `except psycopg.OperationalError: raise`. Without this entry, every one of those re-raises
        # floods error tracking at `exception` level instead of the self-recovering whole-activity
        # retry this condition actually gets.
        return {
            CLIENT_DEADLINE_ERROR,
            "canceling statement due to user request",
            "canceling statement due to statement timeout",
            "canceling statement due to lock timeout",
            *_CONNECTION_DROPPED_ERROR_SUBSTRINGS,
            *_POOLER_CONNECTION_DROPPED_ERROR_SUBSTRINGS,
            *_SERVER_STARTING_UP_ERROR_SUBSTRINGS,
            _SERVICE_UNAVAILABLE_ERROR_SUBSTRING,
            *_CONNECTION_LIMIT_ERROR_SUBSTRINGS,
            "conflict with recovery",
            "TransactionRetryWithProtoRefreshError",
            HOST_RESOLUTION_TIMEOUT_ERROR,
            TEMPORARY_HOST_RESOLUTION_ERROR,
            _SSH_FORWARD_FAILED_ERROR,
            _CONNECT_TIMEOUT_ERROR,
            _POOLER_AUTH_CIRCUIT_BREAKER_ERROR,
            _DATABASE_UUID_NOT_FOUND_ERROR,
            _FOREIGN_SERVER_UNREACHABLE_ERROR,
            _FULL_TABLE_TIMEOUT_ERROR,
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        # Every substring `get_retryable_errors` keeps retryable, mapped to the message the job
        # stores once Temporal's retries are spent. Without this the terminal `latest_error` is the
        # raw driver text (for example libpq's "connection to server at "<host>" (<ip>), port <port>
        # failed: server closed the connection unexpectedly"), which leaks the customer's connection
        # detail, offers no next action, and reads the same whether a sync dropped once or has been
        # failing all week.
        #
        # Built from the same tuples as `get_retryable_errors` so a substring added there can't
        # silently fall back to raw driver text here.
        return {
            **dict.fromkeys(_CONNECTION_DROPPED_ERROR_SUBSTRINGS, _CONNECTION_DROPPED_EXHAUSTED_MESSAGE),
            **dict.fromkeys(_POOLER_CONNECTION_DROPPED_ERROR_SUBSTRINGS, _CONNECTION_DROPPED_EXHAUSTED_MESSAGE),
            **dict.fromkeys(_SERVER_STARTING_UP_ERROR_SUBSTRINGS, _SERVER_UNAVAILABLE_EXHAUSTED_MESSAGE),
            _SERVICE_UNAVAILABLE_ERROR_SUBSTRING: _SERVICE_UNAVAILABLE_EXHAUSTED_MESSAGE,
            **dict.fromkeys(_CONNECTION_LIMIT_ERROR_SUBSTRINGS, _CONNECTION_LIMIT_EXHAUSTED_MESSAGE),
            "conflict with recovery": _RECOVERY_CONFLICT_EXHAUSTED_MESSAGE,
            "TransactionRetryWithProtoRefreshError": _SERIALIZATION_CONFLICT_EXHAUSTED_MESSAGE,
            CLIENT_DEADLINE_ERROR: _CLIENT_DEADLINE_EXHAUSTED_MESSAGE,
            "canceling statement due to user request": _SPURIOUS_CANCEL_EXHAUSTED_MESSAGE,
            "canceling statement due to statement timeout": _METADATA_PROBE_TIMEOUT_EXHAUSTED_MESSAGE,
            "canceling statement due to lock timeout": _LOCK_TIMEOUT_EXHAUSTED_MESSAGE,
            HOST_RESOLUTION_TIMEOUT_ERROR: HOST_RESOLUTION_EXHAUSTED_MESSAGE,
            TEMPORARY_HOST_RESOLUTION_ERROR: HOST_RESOLUTION_EXHAUSTED_MESSAGE,
            _SSH_FORWARD_FAILED_ERROR: _SSH_FORWARD_FAILED_EXHAUSTED_MESSAGE,
            _CONNECT_TIMEOUT_ERROR: _CONNECT_TIMEOUT_EXHAUSTED_MESSAGE,
            _POOLER_AUTH_CIRCUIT_BREAKER_ERROR: _POOLER_AUTH_CIRCUIT_BREAKER_EXHAUSTED_MESSAGE,
            _DATABASE_UUID_NOT_FOUND_ERROR: _DATABASE_UUID_NOT_FOUND_EXHAUSTED_MESSAGE,
            _FOREIGN_SERVER_UNREACHABLE_ERROR: _FOREIGN_SERVER_UNREACHABLE_EXHAUSTED_MESSAGE,
            _FULL_TABLE_TIMEOUT_ERROR: _FULL_TABLE_TIMEOUT_EXHAUSTED_MESSAGE,
        }

    def get_schemas_for_sync(
        self, config: PostgresSourceConfig, source: "ExternalDataSource", names: list[str]
    ) -> list[SourceSchema]:
        """Introspect the named tables with the TLS requirement the sync enforces."""
        return self.get_schemas(config, source.team_id, names=names, require_ssl=source_requires_ssl(source, config))

    def reconcile_schema_metadata(
        self,
        source: "ExternalDataSource",
        source_schemas: list[SourceSchema],
        team_id: int,
    ) -> list[str]:
        """Delegates to `reconcile_postgres_schemas` so direct-query mode also rebuilds DWH tables."""
        return reconcile_postgres_schemas(source=source, source_schemas=source_schemas, team_id=team_id)

    def get_schemas(
        self,
        config: PostgresSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> list[SourceSchema]:
        schemas = []
        tls = tls_options(config)

        with self.with_ssh_tunnel(config, team_id, POSTGRES_HOST_CHECK_SOURCE_TYPE) as (host, port):
            db_schemas = get_postgres_schemas(
                host=host,
                port=port,
                user=config.user,
                password=config.password,
                database=config.database,
                schema=config.schema,
                names=names,
                require_ssl=require_ssl,
                team_id=team_id,
                tls=tls,
            )
            # Foreign keys are advisory metadata (they pre-populate relationship hints in the
            # table picker). The discovery query joins three `information_schema` views, which
            # can be expensive enough to OOM the source database on schemas with many
            # constraints. Degrade gracefully on any failure — like PK and index discovery
            # below — so optional metadata never breaks schema listing or the import.
            try:
                db_foreign_keys = get_postgres_foreign_keys(
                    host=host,
                    port=port,
                    user=config.user,
                    password=config.password,
                    database=config.database,
                    schema=config.schema,
                    names=names,
                    require_ssl=require_ssl,
                    team_id=team_id,
                    tls=tls,
                )
            except Exception as e:
                structlog.get_logger().warning("Failed to detect foreign keys for Postgres schemas", exc_info=e)
                db_foreign_keys = {}

            if with_counts:
                row_counts = get_postgres_row_count(
                    host=host,
                    port=port,
                    user=config.user,
                    password=config.password,
                    database=config.database,
                    schema=config.schema,
                    names=names,
                    require_ssl=require_ssl,
                    team_id=team_id,
                    tls=tls,
                )
            else:
                row_counts = {}

            table_names_by_schema: dict[str, list[str]] = {}
            table_names_by_source_location: dict[tuple[str, str], str] = {}
            for discovered_schema in db_schemas.values():
                table_names_by_schema.setdefault(discovered_schema.source_schema, []).append(
                    discovered_schema.source_table_name
                )
            for table_name, discovered_schema in db_schemas.items():
                table_names_by_source_location[
                    (discovered_schema.source_schema, discovered_schema.source_table_name)
                ] = table_name

            pk_columns_by_table: dict[str, list[str]] = {}
            # `indexed_columns_by_table` is None when discovery failed (so we default
            # `is_indexed=True` and never warn), and a dict[table -> set] when it
            # succeeded. A successful lookup returns an empty set for tables without
            # indexes — that's how we tell "no indexes" apart from "couldn't check".
            indexed_columns_by_table: dict[str, set[str]] | None = {}
            tables_with_pks: set[str] = set()
            rls_active_by_table: dict[str, bool] = {}
            xmin_capable_tables: set[str] = set()

            try:
                with pg_connection(
                    host=host,
                    port=port,
                    user=config.user,
                    password=config.password,
                    database=config.database,
                    require_ssl=require_ssl,
                    team_id=team_id,
                    tls=tls,
                ) as conn:
                    # PK lookup powers `supports_cdc`. Wrap in try/except so a permissions
                    # quirk on `pg_catalog` (rare) only disables CDC advertising for this
                    # listing instead of breaking schema discovery for everyone — including
                    # non-CDC users.
                    try:
                        for source_schema, source_table_names in table_names_by_schema.items():
                            if not source_table_names:
                                continue
                            source_pk_columns_by_table = get_primary_key_columns(
                                conn, source_schema, source_table_names
                            )
                            for source_table_name, pk_columns in source_pk_columns_by_table.items():
                                display_name = table_names_by_source_location.get((source_schema, source_table_name))
                                if display_name is not None:
                                    pk_columns_by_table[display_name] = pk_columns
                        tables_with_pks = set(pk_columns_by_table.keys())
                    except Exception as e:
                        # Best-effort, like the foreign-key and index lookups: some
                        # Postgres-wire-compatible engines reject our `pg_catalog` PK query
                        # (e.g. a DuckDB/DuckLake backend can't bind `ANY(indkey)` →
                        # "Binder Error: UNNEST not supported here"). Losing the `supports_cdc`
                        # hint is harmless, so warn rather than capturing it as an exception.
                        structlog.get_logger().warning(
                            "Failed to detect primary key columns for Postgres schemas", exc_info=e
                        )
                        pk_columns_by_table = {}
                        tables_with_pks = set()

                    # Index lookup powers the unindexed-incremental-field warning. Isolated
                    # in its own try/except so a failure here doesn't discard PK results
                    # (and vice versa). The helper catches and logs its own per-query errors
                    # and returns None on failure; once any schema returns None we mark the
                    # whole listing as unknown so the UI defaults to no warning rather than
                    # a misleading one.
                    try:
                        for source_schema, source_table_names in table_names_by_schema.items():
                            if not source_table_names:
                                continue
                            source_indexed_by_table = get_leading_index_columns(conn, source_schema, source_table_names)
                            if source_indexed_by_table is None:
                                indexed_columns_by_table = None
                                break
                            if indexed_columns_by_table is None:
                                continue
                            for source_table_name in source_table_names:
                                display_name = table_names_by_source_location.get((source_schema, source_table_name))
                                if display_name is not None:
                                    # Use an empty set when the table has no indexes, so the
                                    # frontend warning fires for those tables.
                                    indexed_columns_by_table[display_name] = source_indexed_by_table.get(
                                        source_table_name, set()
                                    )
                    except Exception as e:
                        structlog.get_logger().warning(
                            "Failed to detect leading index columns for Postgres schemas", exc_info=e
                        )
                        indexed_columns_by_table = None

                    # Row-level security check powers the advisory warning in the table picker.
                    rls_active_by_table = _rls_active_from_conn(conn, config.schema, names)

                    # xmin availability (heap tables + matviews, PG13+). Postgres-only: the generic
                    # `supports_xmin` default stays False for every other source.
                    xmin_capable_tables = _xmin_capable_tables_from_conn(conn, config.schema, names)
            except Exception as e:
                # Connection-level failure for the best-effort PK/index/RLS metadata lookup. The
                # schema listing already succeeded above (`db_schemas`), so degrade quietly — log a
                # warning and drop the optional metadata, consistent with the foreign-key and index
                # lookups in this function. Don't `capture_exception` here: this connection is opened
                # separately from schema discovery and is prone to transient drops (e.g. an SSH-tunnel
                # hiccup raising "server closed the connection unexpectedly"), which would otherwise
                # flood error tracking despite the listing still succeeding.
                structlog.get_logger().warning("Failed to fetch PK/index/RLS metadata for Postgres schemas", exc_info=e)
                pk_columns_by_table = {}
                indexed_columns_by_table = None
                tables_with_pks = set()
                rls_active_by_table = {}
                xmin_capable_tables = set()

        for table_name, discovered_schema in db_schemas.items():
            incremental_field_tuples = filter_postgres_incremental_fields(discovered_schema.columns)
            # None when index discovery failed for the whole listing — default to True so
            # a transient permission/query error never produces a misleading warning.
            indexed_cols = indexed_columns_by_table.get(table_name) if indexed_columns_by_table is not None else None
            incremental_fields: list[IncrementalField] = rank_incremental_fields(
                [
                    {
                        "label": field_name,
                        "type": field_type,
                        "field": field_name,
                        "field_type": field_type,
                        "nullable": nullable,
                        "is_indexed": True if indexed_cols is None else field_name in indexed_cols,
                    }
                    for field_name, field_type, nullable in incremental_field_tuples
                ]
            )
            # `supports_incremental`/`supports_append` must reflect the real cursor fields only —
            # compute them before appending the synthetic xmin entry.
            supports_real_cursor = len(incremental_fields) > 0

            # xmin is advertised synthetically: it's never in information_schema (negative attnum),
            # so `filter_postgres_incremental_fields` can't produce it. It's always unindexed
            # (`xmin::text::bigint` is an expression), so the UI warns about the full seq scan.
            supports_xmin = table_name in xmin_capable_tables
            if supports_xmin:
                incremental_fields.append(
                    {
                        "label": "xmin",
                        "type": IncrementalFieldType.XID,
                        "field": "xmin",
                        "field_type": IncrementalFieldType.XID,
                        "is_indexed": False,
                    }
                )

            schemas.append(
                SourceSchema(
                    name=table_name,
                    supports_incremental=supports_real_cursor,
                    supports_append=supports_real_cursor,
                    supports_cdc=table_name in tables_with_pks,
                    supports_xmin=supports_xmin,
                    incremental_fields=incremental_fields,
                    row_count=row_counts.get(table_name, None),
                    columns=discovered_schema.columns,
                    foreign_keys=db_foreign_keys.get(table_name, []),
                    source_catalog=discovered_schema.source_catalog,
                    source_schema=discovered_schema.source_schema,
                    source_table_name=discovered_schema.source_table_name,
                    detected_primary_keys=resolve_detected_primary_keys(
                        pk_columns_by_table.get(table_name),
                        discovered_schema.columns,
                    ),
                    rls_warning=RLS_WARNING_MESSAGE if rls_active_by_table.get(table_name) else None,
                )
            )

        return schemas

    def validate_credentials(
        self,
        config: PostgresSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        is_ssh_valid, ssh_valid_errors = self.ssh_tunnel_is_valid(config, team_id)
        if not is_ssh_valid:
            return is_ssh_valid, ssh_valid_errors

        # `validate_config` only checks that the key is present, so an API caller can send `"host": null`.
        if not isinstance(config.host, str) or not config.host.strip():
            return False, _HOST_MISSING_ERROR

        # A pasted URL or connection string in the host field otherwise fails DNS resolution with a
        # misleading "check the spelling" message that echoes the raw value back (which can embed
        # credentials). Catch it early with an actionable message that never reflects the input.
        if "://" in config.host:
            return False, _HOST_IS_URL_ERROR

        # A bare "host:port" pasted into the host field (no scheme, so the URL guard above misses it)
        # otherwise fails DNS with a confusing "check the spelling" message that echoes the value
        # back. A bare IPv6 literal has several colons, so guard only the single-colon host:port shape.
        host_value = config.host.strip()
        if host_value.count(":") == 1 and not host_value.startswith("["):
            return False, _HOST_HAS_PORT_ERROR

        # Out of range, the port reaches sshtunnel as a bare AssertionError or libpq as a connection
        # failure, and both end in the generic "check all connection details" message.
        if not 1 <= config.port <= 65535:
            return False, _PORT_OUT_OF_RANGE_ERROR

        # A bastion inside the customer's Railway project can reach the private host, so only reject
        # it for a direct connection.
        if not self.ssh_tunnel_enabled(config) and host_value.lower().endswith(_RAILWAY_INTERNAL_HOST_SUFFIX):
            return False, _RAILWAY_INTERNAL_HOST_ERROR

        valid_host, host_errors = self.is_database_host_valid(
            config.host,
            team_id,
            using_ssh_tunnel=self.ssh_tunnel_enabled(config),
            port=config.port,
            source_type=POSTGRES_HOST_CHECK_SOURCE_TYPE,
        )
        if not valid_host:
            return valid_host, host_errors

        try:
            discovered_schemas = self.get_schemas(
                config,
                team_id,
                names=[schema_name] if schema_name else None,
                api_version=api_version,
                require_ssl=require_ssl,
            )
        except SSLRequiredError as e:
            # Real callers only raise this when `require_ssl` is set (see `_connect_to_postgres`),
            # so the setup-time actionable copy belongs here. A caller that explicitly probed with
            # `require_ssl=False` and still got this exception (only reachable in tests that mock
            # the connection directly) keeps the exception's own wording rather than claiming an SSH
            # tunnel opt-out that was never relevant to the probe just made.
            if require_ssl:
                return False, _SSL_UNSUPPORTED_ERROR
            return False, str(e)
        except (HostNotAllowedError, TLSConfigurationError) as e:
            return False, str(e)
        except TemporaryHostResolutionError as e:
            return False, str(e)
        except OperationalError as e:
            error_msg = " ".join(str(n) for n in e.args)
            for key, value in PostgresErrors.items():
                if key in error_msg:
                    return False, value

            capture_exception(e)
            return False, f"Could not connect to {self.source_name}. Please check all connection details are valid."
        except BaseSSHTunnelForwarderError as e:
            raw = e.value or ""
            if isinstance(e, SSHGatewayClosedBeforeBannerError):
                return False, SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE
            if _SSH_GATEWAY_SESSION_ERROR in raw:
                return False, _SSH_GATEWAY_UNREACHABLE_MESSAGE
            if _SSH_FORWARD_FAILED_ERROR in raw:
                return False, _SSH_FORWARD_FAILED_MESSAGE
            # sshtunnel writes its messages for whoever is reading a traceback, so an unmapped one
            # gives the user nothing and can carry the host it was dialing. Keep it for triage.
            capture_exception(e)
            return (
                False,
                f"Could not connect to {self.source_name} via the SSH tunnel. Please check all connection details are valid.",
            )
        except Exception as e:
            capture_exception(e)
            return False, f"Could not connect to {self.source_name}. Please check all connection details are valid."

        # A table-scoped check (schema_name set) keeps passing for a table that has since been dropped.
        if not schema_name and not discovered_schemas:
            if _normalize_selected_schema(config.schema):
                return False, _NO_TABLES_IN_SCHEMA_VALIDATION_ERROR
            return False, _NO_TABLES_IN_DATABASE_VALIDATION_ERROR

        return True, None

    def validate_credentials_for_access_method(
        self,
        config: PostgresSourceConfig,
        team_id: int,
        access_method: str,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        return self.validate_credentials(
            config, team_id, schema_name=schema_name, api_version=api_version, require_ssl=require_ssl
        )

    def get_connection_metadata(
        self, config: PostgresSourceConfig, team_id: int, require_ssl: bool = False
    ) -> dict[str, object]:
        with self.with_ssh_tunnel(config, team_id, POSTGRES_HOST_CHECK_SOURCE_TYPE) as (host, port):
            return get_postgres_connection_metadata(
                host=host,
                port=port,
                user=config.user,
                password=config.password,
                database=config.database,
                require_ssl=require_ssl,
                team_id=team_id,
                tls=tls_options(config),
            )

    def check_cdc_prerequisites(
        self,
        config: PostgresSourceConfig,
        management_mode: str,
        tables: list[str],
        setup: Mapping[str, Any],
        require_ssl: bool = True,
        team_id: int | None = None,
    ) -> list[str]:
        """Validate Postgres CDC prerequisites against a live connection.

        Pre-creation check — no ExternalDataSource exists yet, so caller passes raw config.
        Defaults require_ssl=True (all new sources are past the SSL cutoff).
        """
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.prerequisite_validator import (
            validate_cdc_prerequisites,
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import (
            _connect_to_postgres,
        )

        names = PostgresSetupNames.from_setup(setup)
        with self.with_ssh_tunnel(config, team_id, POSTGRES_HOST_CHECK_SOURCE_TYPE) as (host, port):
            conn = _connect_to_postgres(
                host=host,
                port=port,
                database=config.database,
                user=config.user,
                password=config.password,
                require_ssl=require_ssl,
                team_id=team_id,
                tls=tls_options(config),
            )
            try:
                # A blank schema means discovery enumerated every schema and named each table
                # `schema.table`, so the validator has to read the schema off each entry.
                schema = config.schema.strip() if isinstance(config.schema, str) and config.schema.strip() else None
                return validate_cdc_prerequisites(
                    conn=conn,
                    management_mode=management_mode,  # type: ignore[arg-type]
                    tables=tables,
                    schema=schema,
                    slot_name=names.slot_name,
                    publication_name=names.publication_name,
                )
            finally:
                conn.close()

    def probe_new_data(self, config: PostgresSourceConfig, inputs: SourceInputs) -> bool | None:
        """One indexed existence check against the same predicate the sync would run.

        Returns None for anything this cannot answer with certainty — a non-incremental schema, a
        cursor Postgres tracks itself (xmin, CDC), or any error reaching the source — so the
        caller runs the full sync.
        """
        # Deferred like the sibling read path below: the source registry imports this module at
        # startup, before the Django app registry is ready to hand out models.
        from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema  # noqa: PLC0415

        if (
            not inputs.should_use_incremental_field
            or inputs.incremental_field is None
            or inputs.incremental_field_type is None
            or inputs.incremental_field_type == IncrementalFieldType.XID
            or inputs.db_incremental_field_last_value is None
        ):
            return None

        try:
            schema = ExternalDataSchema.objects.select_related("source").get(id=inputs.schema_id)
            if schema.is_cdc or schema.is_xmin:
                return None

            location = resolve_source_location(inputs, config_namespace=config.schema, default="public")
            if location.schema is None:
                return None

            query = build_has_new_rows_query(
                schema=location.schema,
                table_name=location.table_name,
                incremental_field=inputs.incremental_field,
                incremental_field_type=inputs.incremental_field_type,
                db_incremental_field_last_value=inputs.db_incremental_field_last_value,
                row_filters=inputs.row_filters,
            )
            require_ssl = source_requires_ssl(schema.source, config)
            with self.get_implementation.connect(config, require_ssl=require_ssl, team_id=inputs.team_id) as conn:
                # Autocommit so a rejected SET (engines without statement_timeout support) is its
                # own statement and cannot poison the probe query's transaction.
                conn.autocommit = True
                with conn.cursor() as cursor:
                    # The caller stops waiting after FAST_RETURN_PROBE_TIMEOUT but cannot
                    # interrupt this thread, so cap the query server-side just under that: on an
                    # unindexed watermark column, proving "no new rows" is a full scan, and the
                    # cap turns it into a clean fallback instead of an orphaned query.
                    try:
                        cursor.execute(f"SET statement_timeout = {_PROBE_STATEMENT_TIMEOUT_MS}")
                    except Exception:
                        pass
                    cursor.execute(query)
                    return cursor.fetchone() is not None
        except Exception as e:
            inputs.logger.debug(f"probe_new_data: falling back to a full sync: {e}", exc_info=e)
            return None

    def source_for_pipeline(  # type: ignore[override]
        self,
        config: PostgresSourceConfig,
        resumable_source_manager: ResumableSourceManager[KeysetResumeState],
        inputs: SourceInputs,
    ) -> SourceResponse:
        from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.exceptions import (
            ForeignServerUnreachableError,
        )

        ssh_tunnel = self.make_ssh_tunnel_func(config, inputs.team_id, POSTGRES_HOST_CHECK_SOURCE_TYPE)

        # This reads sync metadata from PostHog's own database, not the customer's Postgres — a
        # transient failure reaching it (e.g. a DNS blip resolving our host) is a plain Django
        # `OperationalError`, which `_handle_import_error` already classifies as a self-recovering
        # app-DB blip and keeps out of error tracking. Let it propagate as-is: wrapping it would only
        # hide that type from the classifier and turn a benign retry into reported error-tracking noise.
        schema = ExternalDataSchema.objects.select_related("source").get(id=inputs.schema_id)
        schema_metadata = schema.schema_metadata or {}
        source_schema = (
            schema_metadata.get("source_schema") if isinstance(schema_metadata.get("source_schema"), str) else None
        )
        source_table_name = (
            schema_metadata.get("source_table_name")
            if isinstance(schema_metadata.get("source_table_name"), str)
            else None
        )

        # Self-heal qualified rows that don't have schema_metadata yet by splitting the dotted name,
        # so we don't fall through to `config.schema or "public"` + the literal dotted table name.
        if (not source_schema or not source_table_name) and "." in inputs.schema_name:
            inferred_schema, inferred_table = inputs.schema_name.split(".", 1)
            source_schema = source_schema or inferred_schema
            source_table_name = source_table_name or inferred_table

        # A streaming CDC schema's changes are consumed from the buffer. One that is not seeded, still
        # snapshotting or with its data deleted, falls through to a full refresh via postgres_source(),
        # and capture keeps its changes in the buffer until that completes.
        if schema.is_cdc and schema.cdc_mode == "streaming" and schema.initial_sync_complete:
            return self._buffered_cdc_source(schema, inputs)

        require_ssl = source_requires_ssl(schema.source, config)
        table_rebuild_pending = inputs.reset_pipeline or schema.delta_revive_required is not None

        # A rebuild empties the Delta table, so a checkpoint left from the previous run would have the
        # read resume mid-table and append into it — losing every row below the checkpoint silently.
        # Wider than the reset alone: a delta revive wipes the table too, and the pipeline skips its
        # own reset whenever it can resume.
        if table_rebuild_pending:
            resumable_source_manager.clear_state()

        if schema.is_cdc:
            self._record_cdc_snapshot_position(
                schema, inputs, rebuild=table_rebuild_pending, resuming=resumable_source_manager.can_resume()
            )

        # Prefer the per-row `schema_metadata.source_schema` so multi-schema warehouse sources work
        # without needing to encode the schema in `config.schema`. Falls back to `config.schema` for
        # legacy single-schema warehouse sources whose rows haven't been reconciled yet.
        try:
            response = postgres_source(
                tunnel=ssh_tunnel,
                user=config.user,
                password=config.password,
                database=config.database,
                sslmode="prefer",
                schema=source_schema or config.schema or "public",
                table_names=[source_table_name or inputs.schema_name],
                should_use_incremental_field=inputs.should_use_incremental_field,
                logger=inputs.logger,
                incremental_field=inputs.incremental_field,
                incremental_field_type=inputs.incremental_field_type,
                db_incremental_field_last_value=inputs.db_incremental_field_last_value,
                chunk_size_override=schema.chunk_size_override,
                team_id=inputs.team_id,
                require_ssl=require_ssl,
                tls=tls_options(config),
                is_initial_sync=not schema.initial_sync_complete,
                enabled_columns=inputs.enabled_columns,
                row_filters=inputs.row_filters,
                # xmin rides the normal full per-schema path, with no CDC dispatch. On a reset or a
                # pending corrupt-delta revive the activity loads no cursor, because both delete the
                # Delta table before this read and a kept cursor would collapse it to one window.
                is_xmin=schema.is_xmin,
                xmin_cursor=self.get_cursor_manager(inputs) if schema.is_xmin else None,
                activity_attempt=inputs.activity_attempt,
                worker_deaths=inputs.worker_deaths,
                resumable_source_manager=resumable_source_manager,
            )
        except SqlclientUnableToEstablishSqlconnection as e:
            # A setup query (e.g. the duplicate-PK probe) touched a postgres_fdw foreign table and the
            # foreign server it points at refused/failed the connection (SQLSTATE 08001). libpq embeds
            # the downstream error verbatim (e.g. "... Connection refused"), which would otherwise
            # collide with the connect-time non-retryable rules meant for the direct connection and
            # permanently disable the sync on a transient foreign-server blip. Re-raise clear of those
            # substrings so it stays retryable.
            raise ForeignServerUnreachableError(_FOREIGN_SERVER_UNREACHABLE_ERROR) from e
        # `SourceResponse.name` must match `DataWarehouseTable.url_pattern` (both derived from the
        # storage key when present, otherwise the row name) so HogQL reads from where we wrote.
        storage_schema_name = schema.resolved_s3_folder_name or inputs.schema_name
        response.name = NamingConvention.normalize_identifier(storage_schema_name)
        return response
