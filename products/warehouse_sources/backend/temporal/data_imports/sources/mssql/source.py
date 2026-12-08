from typing import Optional, cast

import pytds
from sshtunnel import BaseSSHTunnelForwarderError

from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.facade.codebase_detection import detect
from products.warehouse_sources.backend.facade.source_config import (
    DataWarehouseSourceCategory,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigConverter,
    SourceFieldSelectConfigOption,
    SourceFieldSSHTunnelConfig,
)
from products.warehouse_sources.backend.models.ssh_tunnel import (
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE,
    SSHGatewayClosedBeforeBannerError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import FieldType, ResumableSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HostNotAllowedError,
    SSHTunnelMixin,
    TemporaryHostResolutionError,
    ValidateDatabaseHostMixin,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.base import SQLSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mssql import MSSQLSourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.connection import (
    MSSQL_CONNECT_TIMED_OUT_ERROR,
    MSSQL_DOMAIN_LOGIN_ERROR,
    MSSQL_LOGIN_TIMED_OUT_ERROR,
    MSSQL_RESPONSE_TOO_LARGE_ERROR,
    MSSQL_SERVER_CONNECTION_FAILED_ERROR,
    MSSQL_SERVER_UNREACHABLE_ERROR,
    MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql import (
    _DEAD_CONNECTION_ERROR,
    _DEADLOCK_VICTIM_ERROR,
    _DROPPED_CONNECTION_ERRORS,
    _FILTER_VALUE_OUT_OF_RANGE_ERROR,
    _NAMED_INSTANCE_ERROR,
    _REDIRECT_ERROR,
    _SSH_HANDSHAKE_EOF_ERROR,
    _TABLE_NOT_FOUND_ERROR,
    MSSQL_METADATA_TIMEOUT_ERROR,
    MSSQL_ROW_READ_TIMEOUT_ERROR,
    MSSQL_SCHEMA_DISCOVERY_DEADLINE_SECONDS,
    MSSQLImplementation,
    MSSQLMetadataTimeoutError,
    MSSQLResumeState,
    retry_on_transient_connection_error,
    run_metadata_with_deadline,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

_SERVER_UNREACHABLE_SYNC_ERROR = (
    "PostHog couldn't reach your SQL Server. Check that it's running and that PostHog's IP addresses "
    "are allowed through your firewall, then re-enable the sync."
)

_FIREWALL_BLOCKED_ERROR = (
    "Your SQL Server's firewall is blocking PostHog. Add a firewall rule allowing PostHog's IP "
    "addresses to reach the server (on Azure SQL, use the portal or sp_set_firewall_rule), then "
    "try again. New rules can take a few minutes to take effect."
)

# The two connect-time conditions the sync path maps below, reached through the connect form
# instead. Both need the network cause named, not just the two values: a wrong host or port and a
# server that cannot be reached at all fail the TCP connect in the same way.
_SERVER_UNREACHABLE_VALIDATION_ERROR = (
    "Could not reach your SQL Server on the host and port given. Check the host and port are "
    "correct, and that PostHog's IP addresses are allowed through your firewall."
)

_CONNECTION_TIMED_OUT_ERROR = (
    "Connection timed out. Check that your server is reachable from the public internet and that "
    "PostHog's IP addresses are allowed through your firewall. For a server that can't be exposed "
    "publicly, use the SSH tunnel option."
)

_GENERIC_CONNECTION_ERROR = "Could not connect to MS SQL. Please check all connection details are valid."

# sshtunnel reports every failure to reach the gateway with this fixed wording, which names no fix.
_SSH_GATEWAY_SESSION_ERROR = "Could not establish session to SSH gateway"
_SSH_GATEWAY_UNREACHABLE_ERROR = (
    "Could not connect to your SSH tunnel. Check that the SSH host, port, and credentials are correct, the bastion "
    "host is running and reachable, and that PostHog's IP addresses are allowed through its firewall."
)
_SSH_TUNNEL_GENERIC_ERROR = (
    "Could not connect to SQL Server through your SSH tunnel. Check the SSH tunnel settings for this source, then "
    "try again."
)

# `MSSQL_SERVER_CONNECTION_FAILED_ERROR` at setup: the TCP connect succeeded and the peer then dropped
# the connection during the login. Mirrors the Postgres source's wording for the same failure.
_CONNECTION_DROPPED_ERROR = (
    "Your SQL Server closed the connection while PostHog was connecting. Check your host, port, and "
    "encryption settings, and that no firewall or SSH tunnel is dropping the connection."
)

# SQL Server error 1105 in tempdb. tempdb is shared across sessions, so a concurrent workload that
# filled it can release it; scoped to tempdb so a customer database genuinely out of disk isn't matched.
_TEMPDB_ALLOCATION_FAILED_ERROR = "in database 'tempdb' because the '"
_TEMPDB_ALLOCATION_FAILED_EXHAUSTED_MESSAGE = (
    "Your SQL Server's tempdb ran out of space while sorting rows for this sync (SQL Server error "
    "1105), and it was still out of space after every retry. tempdb is shared across all sessions on "
    "your server, so another workload may be holding the space — check tempdb's free space and "
    "autogrowth settings. This sync is still enabled and will run again on its next schedule."
)

# The server has no certificate to encrypt with, and the source is set to require encryption.
# The text is python-tds's own, and it arrives inside `MSSQL_SERVER_CONNECTION_FAILED_ERROR`, so
# its entry comes before that one in each map.
_ENCRYPTION_NOT_SUPPORTED_ERROR = "You requested encryption but it is not supported by server"
_ENCRYPTION_NOT_SUPPORTED_MESSAGE = (
    "Your SQL Server does not support encrypted connections, and this source is set to require "
    'encryption. Enable encryption on the server, or set "Require encryption?" to No.'
)

_RESPONSE_TOO_LARGE_MESSAGE = (
    "SQL Server sent more data than PostHog can read while listing your tables. Check that the host and "
    "port point to your SQL Server. If they do, contact support."
)

_UNSUPPORTED_LOGIN_CHARACTER_MESSAGE = (
    "PostHog can't log in with a user name, password or database name that contains an emoji or another "
    "character outside the Basic Multilingual Plane. Change that value on your SQL Server, then try again."
)

_DOMAIN_LOGIN_MESSAGE = (
    "PostHog can't log in with a Windows domain user (DOMAIN\\user). Create a SQL Server login for "
    "PostHog and use that user name and password, then try again."
)
_NAMED_INSTANCE_MESSAGE = (
    "PostHog can't look up a named instance (host\\instance). Enter the host without the instance name, "
    "and the TCP port that the instance listens on, then try again."
)
_REDIRECT_MESSAGE = (
    "Your SQL Server redirects connections to another host, and PostHog can't follow this redirect. Enter the "
    "host of the server that holds the database. On Azure SQL through an SSH tunnel, set the connection policy "
    "to Proxy. For an availability group, enter the listener or the primary replica. Then try again."
)

# SQL Server error 1222 — the same transient, customer-side lock contention `get_retryable_errors`
# in mssql.py treats as retryable during a sync. `validate_credentials` doesn't go through that
# classification, so without a mapping here it falls through to `capture_exception` as noise.
_LOCK_TIMEOUT_VALIDATION_ERROR = (
    "SQL Server is waiting on a lock held by another session on your database, and the wait timed "
    "out (SQL Server error 1222). This is usually temporary — wait for the other session to finish, "
    "then try again."
)

MSSQLErrors = {
    # SQL Server error 18456 is an authentication failure (wrong username/password, or the login is
    # disabled), not a problem with the database field. Surface the same wording the sibling SQL
    # sources use and match the stable prefix, not the volatile "'<username>'." that follows it.
    "Login failed for user": "Invalid user or password",
    # Azure SQL error 40615 — the server-level firewall rejected the connecting client IP. The full
    # message echoes the server name and client IP, so match the stable, distinctive phrase instead.
    "is not allowed to access the server": _FIREWALL_BLOCKED_ERROR,
    # A TCP connect that timed out also carries `MSSQL_SERVER_UNREACHABLE_ERROR`, so this more
    # specific entry comes first.
    MSSQL_CONNECT_TIMED_OUT_ERROR: _CONNECTION_TIMED_OUT_ERROR,
    MSSQL_SERVER_UNREACHABLE_ERROR: _SERVER_UNREACHABLE_VALIDATION_ERROR,
    # The generic login-time failure `get_non_retryable_errors` below also matches (and leaves
    # unmapped there since the cause varies). Map it here too so a credential check that hits it
    # names the likely causes instead of falling through to `capture_exception`.
    _ENCRYPTION_NOT_SUPPORTED_ERROR: _ENCRYPTION_NOT_SUPPORTED_MESSAGE,
    MSSQL_RESPONSE_TOO_LARGE_ERROR: _RESPONSE_TOO_LARGE_MESSAGE,
    MSSQL_SERVER_CONNECTION_FAILED_ERROR: _CONNECTION_DROPPED_ERROR,
    MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR: _UNSUPPORTED_LOGIN_CHARACTER_MESSAGE,
    MSSQL_DOMAIN_LOGIN_ERROR: _DOMAIN_LOGIN_MESSAGE,
    _REDIRECT_ERROR: _REDIRECT_MESSAGE,
    _NAMED_INSTANCE_ERROR: _NAMED_INSTANCE_MESSAGE,
    "Lock request time out period exceeded": _LOCK_TIMEOUT_VALIDATION_ERROR,
    # The server accepted the login and then closed the connection, on every attempt of the
    # discovery retry.
    _DEAD_CONNECTION_ERROR: _CONNECTION_DROPPED_ERROR,
    **dict.fromkeys(_DROPPED_CONNECTION_ERRORS, _CONNECTION_DROPPED_ERROR),
}

_MSSQL_IMPLEMENTATION = MSSQLImplementation()


@SourceRegistry.register
class MSSQLSource(
    SQLSource[MSSQLSourceConfig],
    ResumableSource[MSSQLSourceConfig, MSSQLResumeState],
    SSHTunnelMixin,
    ValidateDatabaseHostMixin,
):
    codebase_detection = detect(
        env=("^MSSQL_",),
        npm=("mssql", "tedious"),
        pypi=("pymssql", "mssql-python", "mssql-django"),
        cargo=("tiberius",),
        go=("github.com/microsoft/go-mssqldb", "github.com/denisenkom/go-mssqldb"),
        hex=("tds",),
        maven=("com.microsoft.sqlserver:mssql-jdbc", "com.microsoft.sqlserver:mssql-jdbc_auth"),
        rubygems=("tiny_tds", "activerecord-sqlserver-adapter"),
    )

    @property
    def get_implementation(self) -> MSSQLImplementation:
        return _MSSQL_IMPLEMENTATION

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[MSSQLResumeState]:
        return ResumableSourceManager[MSSQLResumeState](inputs, MSSQLResumeState)

    def source_for_pipeline(  # type: ignore[override]
        self,
        config: MSSQLSourceConfig,
        resumable_source_manager: ResumableSourceManager[MSSQLResumeState],
        inputs: SourceInputs,
    ) -> SourceResponse:
        # A reset must not continue from a checkpoint. The read starts from the first row.
        if inputs.reset_pipeline:
            resumable_source_manager.clear_state()
        return self.get_implementation.build_pipeline(config, inputs, resumable_source_manager=resumable_source_manager)

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.MSSQL

    def get_retryable_errors(self) -> set[str]:
        return {
            # python-tds's `ClosedConnectionError`: the SQL Server closed the TCP connection during
            # query execution (server restart, an idle cull, a failover). Every later statement on
            # that connection raises it again. A fresh connection from the next Temporal retry
            # resolves it; keep it out of error tracking so it doesn't surface as noise.
            # `_is_transient_connection_error` matches the same failure by type, so schema
            # discovery (and `validate_credentials`, which shares it) retries in-process instead.
            _DEAD_CONNECTION_ERROR,
            # The same failure when the network dropped the connection instead of the server
            # closing it. python-tds does not wrap the socket error.
            *_DROPPED_CONNECTION_ERRORS,
            # The server accepted the TCP connect and then took longer than the login limit, as a
            # busy server or a slow link does.
            MSSQL_LOGIN_TIMED_OUT_ERROR,
            # SQL Server error 1222. A metadata statement waited longer than the `SET LOCK_TIMEOUT`
            # that `MSSQLImplementation.connect` sets, because another session held a lock on the
            # catalog or on the table. The lock belongs to the customer's own workload and goes
            # away when that transaction ends.
            "Lock request time out period exceeded",
            # The client-side limit on the wait for one batch of rows. The server was reachable
            # and then sent nothing, so the next attempt, which continues from the last
            # checkpoint where the read has one, can succeed.
            MSSQL_ROW_READ_TIMEOUT_ERROR,
            _TEMPDB_ALLOCATION_FAILED_ERROR,
            # SQL Server error 1205. `retry_on_deadlock` already reruns the dispatching query
            # in-process, but a deadlock chosen mid-stream — while `cursor.fetchmany` is pulling
            # later batches of an already-executing read — can't be retried the same way: the
            # cursor's result set is gone, and re-running the query would re-yield rows already
            # handed to the pipeline. That case surfaces here instead, and a fresh attempt from
            # the next Temporal retry (or checkpoint, where the read supports one) recovers it.
            _DEADLOCK_VICTIM_ERROR,
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        return {
            _TEMPDB_ALLOCATION_FAILED_ERROR: _TEMPDB_ALLOCATION_FAILED_EXHAUSTED_MESSAGE,
        }

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # Azure SQL error 40615 — the server-level firewall rejected PostHog's client IP. Match
            # the stable phrase, not the volatile server name / client IP the rest of the message
            # echoes.
            "is not allowed to access the server": _FIREWALL_BLOCKED_ERROR,
            _ENCRYPTION_NOT_SUPPORTED_ERROR: _ENCRYPTION_NOT_SUPPORTED_MESSAGE,
            # The server sent more than a metadata connection reads. The same catalog answers the
            # same way on a retry.
            MSSQL_RESPONSE_TOO_LARGE_ERROR: _RESPONSE_TOO_LARGE_MESSAGE,
            # The peer accepted the TCP connect and then dropped the login. This message can also
            # carry a text that `get_retryable_errors` above matches, such as "Connection reset by
            # peer"; this entry wins because it's checked first (see `import_data_sync.py`).
            MSSQL_SERVER_CONNECTION_FAILED_ERROR: None,
            # The TCP connect failed, so the server host can't be reached for the whole
            # connection attempt. On a managed instance this is a persistent connectivity issue
            # (security group doesn't allow PostHog's IPs, the instance is stopped, or the
            # hostname is wrong), not a momentary blip, so retrying the job won't recover it.
            MSSQL_SERVER_UNREACHABLE_ERROR: _SERVER_UNREACHABLE_SYNC_ERROR,
            MSSQL_UNSUPPORTED_LOGIN_CHARACTER_ERROR: _UNSUPPORTED_LOGIN_CHARACTER_MESSAGE,
            MSSQL_DOMAIN_LOGIN_ERROR: _DOMAIN_LOGIN_MESSAGE,
            _REDIRECT_ERROR: _REDIRECT_MESSAGE,
            _NAMED_INSTANCE_ERROR: _NAMED_INSTANCE_MESSAGE,
            _FILTER_VALUE_OUT_OF_RANGE_ERROR: "One of this table's row filters has a number that is too large for SQL Server. Change the filter value, then re-enable the sync.",
            # SQL Server error 18456 — the login was rejected (wrong username/password, or the login
            # is disabled). Deterministic until the customer fixes the credentials, so retrying just
            # replays the same rejection; surface the same actionable wording as the validation path
            # instead of the raw driver string (which echoes the username back).
            "Login failed for user": "Invalid user or password",
            # SQL Server error 229 — the login PostHog connects with was authenticated but lacks
            # SELECT permission on a table/view being synced. This is a server-side GRANT the
            # customer has to make (db_datareader or an explicit GRANT SELECT); retrying with the
            # same login can never succeed. Match the stable message text, not the object/database
            # names that follow it.
            "The SELECT permission was denied on the object": "Your SQL Server login doesn't have permission to read one of the tables or views being synced. Grant it SELECT access (for example via the db_datareader role or an explicit GRANT SELECT) on the objects you want to import, then re-enable the sync.",
            # SQL Server error 230 — the column-level counterpart of 229: the login has some
            # access to the object but a column-level GRANT/DENY blocks SELECT on one specific
            # column ("...denied on the column 'X' of the object 'Y'..."). Same fix as the
            # object-level case, just scoped to a column, so retrying replays the identical
            # denial. Match the stable phrase, not the volatile column/object/database names.
            "The SELECT permission was denied on the column": "Your SQL Server login doesn't have permission to read one of the columns being synced. Grant it SELECT access on that column (for example via the db_datareader role or an explicit column-level GRANT SELECT), then re-enable the sync.",
            # SQL Server error 208 — the SELECT we run during the sync references an object the
            # server can't resolve. Either the table/view we're syncing was dropped or renamed
            # after schema discovery, or (as seen in practice) the view we select from has a body
            # that references another object the login can't reach (a cross-database table, or one
            # the login lost permission to). Our query is built from validated identifiers
            # discovered via information_schema, so this is the customer's schema/permissions, not
            # a momentary blip — retrying replays the identical 208. Match the stable error text,
            # not the volatile object name / procedure / line number in the rest of the message.
            "Invalid object name": "One of the tables or views you're syncing references a database object that no longer exists or that this login can't access (SQL Server error 208). Check that the object still exists and that the connection user has permission to read it (including any tables a view depends on), then re-sync.",
            "Cannot find the CREDENTIAL": "Cannot find the credential - check that it exists and you have permission to access it",
            # SQL Server error 207, the column-level counterpart of 208: the `SELECT` references a
            # column that doesn't exist — a column dropped or renamed at the source, or a view
            # whose definition selects a column that's no longer present. Fixed source-data shape,
            # so retrying won't help.
            "Invalid column name": "One of the columns being synced no longer exists in your SQL Server. A column was likely dropped or renamed, or a view's definition references a column that's no longer present. Fix the column or view definition at the source, then re-enable the sync.",
            # SQL Server error 209 — a name in the object we select from resolves to more than one
            # column. Our SELECT reads a single qualified object and only ever names columns
            # discovered from information_schema, so the ambiguity is inside a view body: most often
            # a `SELECT *` over a join that went stale when a base table gained a same-named column.
            # The view keeps failing until it is refreshed or rewritten, so retrying replays the
            # identical 209. Match the stable error text, not the column name that follows it.
            "Ambiguous column name": "A view you're syncing has a column name that exists in more than one of the tables it reads, so SQL Server can't resolve it. Fix or refresh the view definition at the source, then re-enable the sync.",
            # SQL Server error 245 — an implicit type conversion fails on a specific row's value
            # (e.g. converting the varchar 'SFDR' to int). Our SELECT converts only text columns to
            # Unicode and the values it compares to the type of their column, so this conversion lives in the
            # view body or a computed column we're reading from. It's fixed by the source data +
            # view definition, so retrying replays the identical 245. Match the stable error text,
            # not the volatile value / data type that follow it.
            "Conversion failed when converting": "A value in one of the tables or views you're syncing can't be converted to the type its query expects (SQL Server error 245) — for example a text value where a number is required. This usually comes from a view definition or computed column that casts or compares mismatched types. Fix the conversion at the source (correct the data or the view), then re-enable the sync.",
            # Raised by the `sshtunnel` library (via the shared `open_ssh_tunnel` helper) when the
            # SSH tunnel can't be brought up — the bastion host is unreachable, the host/port is
            # wrong, the SSH key/credentials are rejected, or a firewall blocks PostHog's IPs. This
            # is the customer's gateway configuration, not a momentary blip; the import retried it
            # across attempts and never recovered. `handle_non_retryable_error` still re-tries a few
            # times across runs before giving up, so a genuinely transient gateway reboot is
            # absorbed. Postgres already treats this identical error as non-retryable.
            _SSH_GATEWAY_SESSION_ERROR: _SSH_GATEWAY_UNREACHABLE_ERROR,
            # paramiko raises a bare, message-less EOFError when the SSH gateway accepts the TCP
            # connection but drops it mid-handshake (a non-SSH service on the port, the bastion
            # refusing PostHog's IPs, a proxy resetting the stream). sshtunnel doesn't wrap it, so
            # without translation it surfaces as an empty-message crash that matches no rule and
            # retries forever. `connect` re-raises it as `_SSH_HANDSHAKE_EOF_ERROR` — same
            # gateway-configuration class as "Could not establish session to SSH gateway" above.
            _SSH_HANDSHAKE_EOF_ERROR: "Could not connect to your SSH tunnel — the gateway accepted the connection but closed it during the SSH handshake. Check that the SSH host and port point to an SSH server (not the database port), that the bastion is running and reachable, and that PostHog's IP addresses are allowed through its firewall, then re-enable the sync.",
            # Raised from the shared `_decimal_array_from_values` fallback in
            # `pipelines/core/arrow_utils.py` when a numeric/decimal/money value exceeds Delta
            # Lake's decimal budget (precision > 76 or scale > 32). Fixed source-data shape —
            # retrying won't help.
            "Cannot build decimal array from values": "One of your numeric columns contains values that exceed our decimal storage limits (max precision 76, max scale 32). Please constrain the column with a lower precision/scale, cast it to text in a view, or round the values at the source.",
            # Raised from the shared `evolve_pyarrow_schema` in `pipelines/core/arrow_utils.py`
            # when an integer column's source type was widened (e.g. `INT` → `BIGINT`) after the
            # destination table was created with the narrower type. Delta Lake can't widen an
            # existing column in place, so retrying won't help — the table must be reset and
            # fully re-synced to adopt the new type.
            "Source column type changed": "A column's type changed in your source database (for example an integer column was widened to bigint) and no longer fits the type we stored. We can't widen an existing column in place — please reset and fully re-sync this table to adopt the new type.",
            # Raised by `get_table_metadata` when INFORMATION_SCHEMA.COLUMNS returns no columns for a
            # table we were asked to sync — the table was dropped or renamed at the source after
            # schema discovery. This is the metadata-lookup counterpart of "Invalid object name"
            # (SQL Server error 208): the lookup returns an empty result set rather than erroring, so
            # our own guard fires before the SELECT. The table is gone from the source, so retrying
            # replays the identical empty lookup. Match the stable prefix, not the schema/table name.
            # Raised by `run_metadata_with_deadline` when the connect or a metadata query gives no
            # answer at all. The next attempt opens the same connection and waits the same time, so
            # a retry inside the job only holds a worker for longer. `handle_non_retryable_error`
            # still tries again on a few later runs before it gives up, which covers a server that
            # was briefly unreachable.
            MSSQL_METADATA_TIMEOUT_ERROR: "Your SQL Server did not answer PostHog's connection or metadata queries in time. Check that the server is running and reachable, including through the SSH tunnel if you use one, and that no long-running transaction is holding locks on the tables being synced.",
            _TABLE_NOT_FOUND_ERROR: "One of the tables you're syncing no longer exists in your SQL Server — it was likely dropped or renamed after it was first discovered. Remove it from the sync or restore it at the source, then re-enable the sync.",
        }

    def get_schemas(
        self,
        config: MSSQLSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Schema discovery opens a fresh connection on its own periodic cadence. A transient TDS
        # connection death mid-fetch (see `_is_transient_connection_error`) recovers on
        # a fresh connection, so retry the whole connect-and-discover cycle in-process rather than
        # failing the discovery activity — and surfacing captured error-tracking noise — on the
        # first blip.
        def discover() -> list[SourceSchema]:
            return super(MSSQLSource, self).get_schemas(
                config,
                team_id,
                with_counts=with_counts,
                names=names,
                force_refresh=force_refresh,
                api_version=api_version,
            )

        return run_metadata_with_deadline(
            lambda: retry_on_transient_connection_error(discover),
            action="listed the tables",
            timeout_seconds=MSSQL_SCHEMA_DISCOVERY_DEADLINE_SECONDS,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.MSSQL,
            category=DataWarehouseSourceCategory.DATABASES,
            # This connector is also how you connect Azure SQL Database, but nothing in the label
            # or name carries "Azure", so a search for it fuzzy-matched unrelated sources instead.
            keywords=["sql server", "sql", "mssql", "azure", "azure sql", "azure sql database"],
            label="Microsoft SQL Server",
            caption="Enter your Microsoft SQL Server/Azure SQL Server credentials to automatically pull your SQL data into the PostHog Data warehouse.",
            iconPath="/static/services/sql-azure.png",
            docsUrl="https://posthog.com/docs/cdp/sources/microsoft-sql-server",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="connection_string",
                        label="Connection string (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="mssql://user:password@localhost:1433/database",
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
                        placeholder="1433",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="database",
                        label="Database",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="msdb",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="user",
                        label="User",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="sa",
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
                        placeholder="Leave blank to import all schemas",
                        secret=False,
                    ),
                    SourceFieldSelectConfig(
                        name="require_encryption",
                        label="Require encryption?",
                        required=True,
                        defaultValue="false",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        caption=(
                            "Refuse to connect unless the connection to your database is encrypted. "
                            "PostHog does not verify the SQL Server certificate."
                        ),
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                    SourceFieldSSHTunnelConfig(name="ssh_tunnel", label="Use SSH tunnel?"),
                ],
            ),
        )

    def validate_credentials(
        self, config: MSSQLSourceConfig, team_id: int, schema_name: Optional[str] = None, api_version: str | None = None
    ) -> tuple[bool, str | None]:
        is_ssh_valid, ssh_valid_errors = self.ssh_tunnel_is_valid(config, team_id)
        if not is_ssh_valid:
            return is_ssh_valid, ssh_valid_errors

        # Before the host check, which would report the whole string as a host it cannot resolve.
        if "\\" in config.host:
            return False, _NAMED_INSTANCE_MESSAGE

        valid_host, host_errors = self.is_database_host_valid(
            config.host, team_id, using_ssh_tunnel=config.ssh_tunnel.enabled if config.ssh_tunnel else False
        )
        if not valid_host:
            return valid_host, host_errors

        try:
            self.get_schemas(config, team_id, api_version=api_version)
        except MSSQLMetadataTimeoutError:
            return False, _CONNECTION_TIMED_OUT_ERROR
        except (HostNotAllowedError, TemporaryHostResolutionError) as e:
            # The host policy refused the host, or its lookup never answered. Both carry their own
            # user-facing wording and neither is a PostHog defect, so they are not captured.
            return False, str(e)
        except (pytds.Error, ConnectionError) as e:
            # The base class, because python-tds raises a closed connection as an `InterfaceError`,
            # which is not a `DatabaseError`. It does not wrap a connection that the network drops.
            error_msg = " ".join(str(n) for n in e.args)
            for key, value in MSSQLErrors.items():
                if key in error_msg:
                    return False, value

            capture_exception(e)
            return False, _GENERIC_CONNECTION_ERROR
        except BaseSSHTunnelForwarderError as e:
            if isinstance(e, SSHGatewayClosedBeforeBannerError):
                return False, SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE
            if _SSH_GATEWAY_SESSION_ERROR in (e.value or ""):
                return False, _SSH_GATEWAY_UNREACHABLE_ERROR
            # Other sshtunnel messages are written for a traceback and can carry the host it dialed.
            capture_exception(e)
            return False, _SSH_TUNNEL_GENERIC_ERROR
        except Exception as e:
            capture_exception(e)
            return False, _GENERIC_CONNECTION_ERROR

        return True, None
