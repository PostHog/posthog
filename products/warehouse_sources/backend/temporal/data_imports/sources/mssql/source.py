from typing import Optional, cast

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
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql import (
    _DEAD_CONNECTION_ERROR,
    _DEADLOCK_VICTIM_ERROR,
    _SSH_HANDSHAKE_EOF_ERROR,
    _TABLE_NOT_FOUND_ERROR,
    _TRANSIENT_CONNECTION_ERROR,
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

_FIREWALL_BLOCKED_ERROR = (
    "Your SQL Server's firewall is blocking PostHog. Add a firewall rule allowing PostHog's IP "
    "addresses to reach the server (on Azure SQL, use the portal or sp_set_firewall_rule), then "
    "try again. New rules can take a few minutes to take effect."
)

# The two connect-time conditions the sync path maps below, reached through the connect form
# instead. Both need the network cause named, not just the two values: FreeTDS reports a wrong host
# or port and a server it cannot reach at all in the same words.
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

# DB-Lib error 20002 at setup, usually paired with 20017 ("Unexpected EOF from the server"): the server
# dropped the connection mid-handshake. Mirrors the Postgres source's wording for the same failure.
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
    "Adaptive Server is unavailable or does not exist": _SERVER_UNREACHABLE_VALIDATION_ERROR,
    # Same DB-Lib error 20009 as above. FreeTDS 1.5 (bundled by pymssql 2.4.x) renamed every DB-Lib
    # message from "Adaptive Server" to "TDS server"; a worker still on an older pymssql/FreeTDS
    # build can report either wording, so both are matched (see `_SERVER_UNREACHABLE_ERRORS` in
    # mssql.py).
    "TDS server is unavailable or does not exist": _SERVER_UNREACHABLE_VALIDATION_ERROR,
    # Azure SQL error 40615 — the server-level firewall rejected the connecting client IP. The full
    # message echoes the server name and client IP, so match the stable, distinctive phrase instead.
    "is not allowed to access the server": _FIREWALL_BLOCKED_ERROR,
    "connection timed out": _CONNECTION_TIMED_OUT_ERROR,
    # DB-Lib error 20002, the generic connect-time failure `get_non_retryable_errors` below also
    # matches (and leaves unmapped there since the cause varies). Map it here too so a credential
    # check that hits it names the likely causes instead of falling through to `capture_exception`.
    "Adaptive Server connection failed": _CONNECTION_DROPPED_ERROR,
    # Same DB-Lib error 20002, with the FreeTDS 1.5 wording, so see the "TDS server is unavailable"
    # entry above.
    "TDS server connection failed": _CONNECTION_DROPPED_ERROR,
    # pymssql raises this as an `InterfaceError`, not an `OperationalError`, when the login itself
    # succeeded but the driver's post-connect `SET` batch then fails outright (`db_sqlexec` returns
    # FAIL in `_mssql.pyx`) — the same mid-handshake drop class as "Adaptive Server connection
    # failed" above, just surfacing one step later. Unlike that entry, a sync hitting this is kept
    # retryable (see `get_retryable_errors` below) rather than disabled outright.
    "Could not set connection properties": _CONNECTION_DROPPED_ERROR,
    "Lock request time out period exceeded": _LOCK_TIMEOUT_VALIDATION_ERROR,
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
            # DB-Lib error 20017 — the SQL Server closed the TCP connection during query
            # execution (server restart, query timeout, or a brief network interruption).
            # A fresh connection from the next Temporal retry resolves it; keep it out of
            # error tracking so it doesn't surface as noise.
            "Unexpected EOF from the server",
            # pymssql's own InterfaceError, raised when `Cursor.execute` calls `cancel()` to
            # clear pending results and finds the connection already dead (`assert_connected`
            # in pymssql's `_mssql.pyx`). It's the same underlying DBPROCESS-death class as the
            # 20017 case above — the driver's own retry loop tried to reuse a connection that
            # died between opening and the query running — just surfaced through a different
            # internal code path. A fresh connection from the next Temporal retry resolves it.
            # Also matched by `_is_transient_connection_error` so schema discovery (and
            # `validate_credentials`, which shares it) retries in-process instead of surfacing
            # this as captured error-tracking noise.
            _DEAD_CONNECTION_ERROR,
            # DB-Lib error 20047, the same DBPROCESS-death class raised directly (see
            # `_is_transient_connection_error` in mssql.py): the TDS connection died mid-stream
            # during the row read itself, past the point `retry_on_transient_connection_error`
            # covers (that helper only wraps schema discovery). A fresh connection from the next
            # Temporal retry resolves it.
            _TRANSIENT_CONNECTION_ERROR,
            # pymssql's `connect()` wraps this as an `InterfaceError` when the login itself
            # succeeded but the driver's post-connect `SET` batch then fails outright
            # (`db_sqlexec` returns FAIL in `_mssql.pyx`) — the same connection-death class as
            # "Not connected to any MS SQL server" above, just surfacing one step earlier in the
            # handshake. A fresh connection from the next Temporal retry resolves it.
            "Could not set connection properties",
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
            # Azure SQL error 40615 — the server-level firewall rejected PostHog's client IP. This
            # also surfaces "Adaptive Server connection failed" below, but that generic entry has no
            # message; keep this first so the actionable firewall guidance wins. Match the stable
            # phrase, not the volatile server name / client IP the rest of the message echoes.
            "is not allowed to access the server": _FIREWALL_BLOCKED_ERROR,
            "Adaptive Server connection failed": None,
            # Same DB-Lib error 20002, with the wording FreeTDS 1.5 (bundled by pymssql 2.4.x) uses,
            # so see `_SERVER_UNREACHABLE_ERRORS` in mssql.py.
            "TDS server connection failed": None,
            # pymssql DB-Lib error 20009 — the server host can't be reached for the whole
            # connection attempt. On a managed instance this is a persistent connectivity issue
            # (security group doesn't allow PostHog's IPs, the instance is stopped, or the
            # hostname is wrong), not a momentary blip, so retrying the job won't recover it.
            "Adaptive Server is unavailable or does not exist": (
                "PostHog couldn't reach your SQL Server. Check that it's running and that PostHog's IP addresses "
                "are allowed through your firewall, then re-enable the sync."
            ),
            # Same DB-Lib error 20009 as above. FreeTDS 1.5 (bundled by pymssql 2.4.x) renamed every
            # DB-Lib message from "Adaptive Server" to "TDS server"; a worker still on an older
            # pymssql/FreeTDS build can report either wording, so both are matched (see
            # `_SERVER_UNREACHABLE_ERRORS` in mssql.py).
            "TDS server is unavailable or does not exist": (
                "PostHog couldn't reach your SQL Server. Check that it's running and that PostHog's IP addresses "
                "are allowed through your firewall, then re-enable the sync."
            ),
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
            # (e.g. converting the varchar 'SFDR' to int). Our SELECT does no casts and the
            # incremental predicate only ever compares like types, so this conversion lives in the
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
            "Could not establish session to SSH gateway": "Could not connect to your SSH tunnel. Check that the SSH host, port, and credentials are correct, the bastion host is running and reachable, and that PostHog's IP addresses are allowed through its firewall.",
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
        # connection death mid-fetch (DB-Lib 20047, "DBPROCESS is dead or not enabled") recovers on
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
        from pymssql import InterfaceError, OperationalError

        is_ssh_valid, ssh_valid_errors = self.ssh_tunnel_is_valid(config, team_id)
        if not is_ssh_valid:
            return is_ssh_valid, ssh_valid_errors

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
        except (OperationalError, InterfaceError) as e:
            # pymssql's own `connect()` wraps a driver-level connect failure (e.g. "Could not set
            # connection properties") as `InterfaceError` rather than `OperationalError`, so both
            # need the same `MSSQLErrors` lookup rather than just one falling through to
            # `capture_exception` below as unclassified noise.
            error_msg = " ".join(str(n) for n in e.args)
            for key, value in MSSQLErrors.items():
                if key in error_msg:
                    return False, value

            capture_exception(e)
            return False, _GENERIC_CONNECTION_ERROR
        except BaseSSHTunnelForwarderError as e:
            if isinstance(e, SSHGatewayClosedBeforeBannerError):
                return False, SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE
            return (
                False,
                e.value
                or "Could not connect to MS SQL via the SSH tunnel. Please check all connection details are valid.",
            )
        except Exception as e:
            capture_exception(e)
            return False, _GENERIC_CONNECTION_ERROR

        return True, None
