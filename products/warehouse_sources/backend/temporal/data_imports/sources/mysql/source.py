from typing import TYPE_CHECKING, Optional, cast

from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.facade.codebase_detection import detect
from products.warehouse_sources.backend.models.ssh_tunnel import (
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE,
    SSHGatewayClosedBeforeBannerError,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

from posthog.exceptions_capture import capture_exception

from products.data_warehouse.backend.facade.api import reconcile_mysql_schemas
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
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.keyset import KeysetResumeState
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import (
    CERTIFICATE_ERRORS,
    TLS_CONFIGURATION_ERRORS,
    TLSConfigurationError,
    ca_certificate_field,
    client_certificate_fields,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mysql import MySQLSourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql import (
    _PROXY_BACKEND_CONNECTION_REFUSED_ERROR,
    _PROXY_BACKEND_HANDSHAKE_TOKEN,
    _SSH_HANDSHAKE_EOF_ERROR,
    UNAVOIDABLE_FILESORT_LOST_CONNECTION_ERROR,
    MySQLImplementation,
    _is_transient_connect_closed,
    _is_transient_connect_error,
    get_connection_metadata as get_mysql_connection_metadata,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

_MYSQL_IMPLEMENTATION = MySQLImplementation()

# Create-time-only refinement of the connection error shown when a source fails to
# validate. pymysql collapses every connect-level failure into error 2003,
# "Can't connect to MySQL server on '<host>' (<os detail>)", so the generic
# "check all connection details" message can't tell the user whether the host is
# wrong, the port is closed, or a firewall is dropping us — unlike the Postgres
# source, which is granular. We match the OS detail (and the 1049 "Unknown database"
# server error) to give the same actionable messages. Kept out of
# get_non_retryable_errors — which the sync path also consults for retry
# classification — so connection-error retry behaviour is unchanged.
_VALIDATE_CONNECTION_HINTS: list[tuple[str, str]] = [
    *CERTIFICATE_ERRORS.items(),
    (
        "Name or service not known",
        "Host could not be resolved. Check the host is spelled correctly and reachable from PostHog.",
    ),
    (
        "nodename nor servname provided",
        "Host could not be resolved. Check the host is spelled correctly and reachable from PostHog.",
    ),
    (
        "Connection refused",
        "Could not connect to the host on the port given. Check the host and port are correct and the MySQL server is accepting connections.",
    ),
    (
        "timed out",
        "Connection timed out. Check that your database is reachable from the public internet and that PostHog's egress IP addresses are allowed through your firewall (see the docs). For a database that can't be exposed publicly, use the SSH tunnel option.",
    ),
    (
        "No route to host",
        "Could not reach the host. Check the host is correct and that PostHog's IP addresses are allowed through your firewall.",
    ),
    (
        "Network is unreachable",
        "Could not reach the host. Check the host is correct and that PostHog's IP addresses are allowed through your firewall.",
    ),
    ("Unknown database", "Database does not exist. Check the database name is correct."),
]

_CANT_CONNECT_ERROR = "Can't connect to MySQL server on"

_CONNECTION_CLOSED_DURING_CONNECT_ERROR = (
    "Your MySQL server closed the connection while PostHog was connecting. "
    "Check that the server accepts connections from PostHog's IP addresses and is not overloaded, then try again."
)

# The OS details of a 2003 error that do not change between attempts: the server refused the port,
# no route reaches it, or its name does not exist.
_UNREACHABLE_HOST_CONNECT_DETAILS = (
    "Connection refused",
    "No route to host",
    "Network is unreachable",
    "Name or service not known",
    "nodename nor servname provided",
)

_UNREACHABLE_HOST_ERROR = (
    "PostHog couldn't connect to your MySQL server. Check that the host and port are "
    "correct and that the database is reachable from the public internet, with PostHog's "
    "egress IP addresses allowed through your firewall. For a database that can't be "
    "exposed publicly, use the SSH tunnel option, then re-enable the sync."
)

_PROXY_BACKEND_CONNECTION_REFUSED_MESSAGE = (
    "PostHog reached your MySQL/MariaDB endpoint, but it reported that it couldn't connect to its "
    "own backend database (connection refused). This usually means a proxy, load balancer, or "
    "gateway in front of your database is up, but the actual database server behind it is down or "
    "misconfigured. Check that the backend database is running and that the host and port "
    "configured in front of it are correct, then retry the sync."
)

_CANT_CONNECT_EXHAUSTED_MESSAGE = (
    "PostHog couldn't connect to your MySQL server, and it kept failing on every retry. Check that "
    "the server is running and reachable from the public internet, and that PostHog's egress IP "
    "addresses are allowed through your firewall. For a database that can't be exposed publicly, "
    "use the SSH tunnel option. This sync is still enabled and will run again on its next schedule."
)

# Error 1045 is the same failure the Postgres, Supabase, and Neon sources already word this
# way. Keeping one wording means a wrong password reads the same whichever database it is.
_INVALID_CREDENTIALS_ERROR = (
    "The database rejected the username or password. Check the user and password for this source and try again."
)

_HOST_IS_URL_ERROR = (
    "Enter just the hostname in the host field (for example, db.example.com), not a full URL or "
    "connection string. Remove any scheme (like http:// or mysql://) and any username, password, "
    "port, or path."
)

# sshtunnel raises this once the SSH session is up but no forwarded tunnel came up with it: the
# bastion could not open a channel to the database host and port, or it refuses port forwarding
# altogether. What sits on the other end of this channel is the customer's database, the same
# kind of endpoint the unreachable-host and lost-connection entries above already treat as capable
# of a brief, self-recovering outage. `_connected_ssh_tunnel`'s own ~14 second retry only rules out
# the shortest blips, so this stays retryable rather than disabling an otherwise healthy sync —
# mirrors the Postgres source's handling of the same sshtunnel error.
_SSH_FORWARD_FAILED_ERROR = "An error occurred while opening tunnels."
_SSH_FORWARD_FAILED_GUIDANCE = (
    "PostHog signed in to your SSH server but couldn't reach the database through it. Check that "
    "the database host and port are reachable from the SSH server, and that the server allows port "
    "forwarding"
)
_SSH_FORWARD_FAILED_MESSAGE = f"{_SSH_FORWARD_FAILED_GUIDANCE}."
_SSH_FORWARD_FAILED_EXHAUSTED_MESSAGE = (
    f"{_SSH_FORWARD_FAILED_GUIDANCE}, and this kept happening on every retry. This sync is still "
    "enabled and will run again on its next schedule."
)


@SourceRegistry.register
class MySQLSource(
    SQLSource[MySQLSourceConfig],
    ResumableSource[MySQLSourceConfig, KeysetResumeState],
    SSHTunnelMixin,
    ValidateDatabaseHostMixin,
):
    codebase_detection = detect(
        env=("^MYSQL_", "^MYSQLHOST$", "^MYSQLPORT$", "^MYSQLUSER$", "^MYSQLPASSWORD$", "^MYSQLDATABASE$"),
        npm=(
            "mysql",
            "mysql2",
            "@mysql/xdevapi",
            "serverless-mysql",
            "promise-mysql",
            "@types/mysql",
            "@fastify/mysql",
            "@sequelize/mysql",
            "@mikro-orm/mysql",
            "@databases/mysql",
        ),
        pypi=(
            "pymysql",
            "mysqlclient",
            "mysql-connector-python",
            "aiomysql",
            "asyncmy",
            "mysql-connector",
            "mysql-connector-python-rf",
            "mysqlx-connector-python",
            "mysql-python",
            "mysql-replication",
            "django-mysql",
            "flask-mysqldb",
            "flask-mysql",
        ),
        cargo=("mysql", "mysql_async", "sqlx-mysql"),
        cocoapods=("OHMySQL",),
        go=(
            "github.com/go-sql-driver/mysql",
            "gorm.io/driver/mysql",
            "github.com/go-mysql-org/go-mysql",
            "github.com/siddontang/go-mysql",
            "github.com/ziutek/mymysql",
        ),
        hex=("myxql", "mysql", "mariaex"),
        maven=(
            "com.mysql:mysql-connector-j",
            "mysql:mysql-connector-java",
            "io.asyncer:r2dbc-mysql",
            "dev.miku:r2dbc-mysql",
            "io.vertx:vertx-mysql-client",
            "com.github.jasync-sql:jasync-mysql",
            "org.flywaydb:flyway-mysql",
            "org.testcontainers:mysql",
            "org.testcontainers:testcontainers-mysql",
        ),
        pub=("mysql1", "mysql_client"),
        rubygems=("mysql2", "trilogy", "activerecord-trilogy-adapter", "mysql", "ruby-mysql"),
        swiftpm=("github.com/vapor/mysql-kit", "github.com/vapor/mysql-nio", "github.com/vapor/fluent-mysql-driver"),
    )

    def resume_covers_run(
        self,
        *,
        incremental_or_append: bool,
        schema_name: str | None = None,
    ) -> bool:
        # Keyset seeking is a full-load path, and it is the default one here. An incremental run
        # resumes from its watermark like any non-resumable source's does, so it takes the
        # incremental retry budget rather than the much larger resumable one.
        return not incremental_or_append

    @property
    def get_implementation(self) -> MySQLImplementation:
        return _MYSQL_IMPLEMENTATION

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[KeysetResumeState]:
        return ResumableSourceManager[KeysetResumeState](inputs, KeysetResumeState)

    def source_for_pipeline(  # type: ignore[override]
        self,
        config: MySQLSourceConfig,
        resumable_source_manager: ResumableSourceManager[KeysetResumeState],
        inputs: SourceInputs,
    ) -> SourceResponse:
        # A reset must not resume from a stale checkpoint — the full load restarts from the top.
        if inputs.reset_pipeline:
            resumable_source_manager.clear_state()
        return self.get_implementation.build_pipeline(config, inputs, resumable_source_manager=resumable_source_manager)

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.MYSQL

    @property
    def credential_kind(self) -> str | None:
        return "mysql"

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.MYSQL,
            category=DataWarehouseSourceCategory.DATABASES,
            featured=True,
            keywords=["sql", "mariadb", "rds", "aws rds", "amazon rds", "aurora"],
            caption="Enter your MySQL/MariaDB credentials to automatically pull your MySQL data into the PostHog Data warehouse.",
            iconPath="/static/services/mysql.png",
            docsUrl="https://posthog.com/docs/cdp/sources/mysql",
            fields=cast(
                list[FieldType],
                [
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
                        placeholder="3306",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="database",
                        label="Database",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="mysql",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="user",
                        label="User",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="mysql",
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
                        placeholder="Leave blank to include all databases",
                        secret=False,
                    ),
                    SourceFieldSelectConfig(
                        name="using_ssl",
                        label="Use SSL?",
                        required=True,
                        defaultValue="true",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                    SourceFieldSelectConfig(
                        name="verify_server_certificate",
                        label="Verify the server certificate?",
                        required=True,
                        defaultValue="false",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        caption=(
                            "Check that your database's TLS certificate comes from a trusted authority. "
                            "A self-signed certificate or a private authority passes only when you add its "
                            "certificate authority below. Through an SSH tunnel we check the certificate chain but not the "
                            "hostname, because the tunnel presents your database on a local address."
                        ),
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                    ca_certificate_field(),
                    *client_certificate_fields(),
                    SourceFieldSSHTunnelConfig(name="ssh_tunnel", label="Use SSH tunnel?"),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # pymysql wraps a TLS failure in the generic 2003 error below, so these must come first.
            **CERTIFICATE_ERRORS,
            **TLS_CONFIGURATION_ERRORS,
            # pymysql collapses every connect-level failure into error 2003, "Can't connect to MySQL
            # server on '<host>' (<os detail>)". Only the OS details that name a wrong host, port or
            # route stop the sync. A timeout, reset or temporary DNS failure is in the same error
            # code, but the next run often succeeds with no change, so those stay retryable through
            # `_CANT_CONNECT_ERROR` in `get_retryable_errors`. The create-time
            # `_VALIDATE_CONNECTION_HINTS` above stay more granular.
            **dict.fromkeys(_UNREACHABLE_HOST_CONNECT_DETAILS, _UNREACHABLE_HOST_ERROR),
            # A proxy/gateway in front of the real database (e.g. ProxySQL) can accept our
            # connection and then relay its own ECONNREFUSED reaching its backend as a genuine
            # MySQL error packet, arriving as pymysql error 2013 rather than the 2003 "Can't
            # connect" shape the other entries above match. Same root cause as "Connection
            # refused" above — the backend behind the proxy is down or misconfigured — so it is
            # just as deterministic and non-retryable. Excluded from `_is_transient_connect_drop`
            # in mysql.py for the same reason.
            _PROXY_BACKEND_CONNECTION_REFUSED_ERROR: _PROXY_BACKEND_CONNECTION_REFUSED_MESSAGE,
            "No primary key defined for table": (
                "This table needs a primary key to sync incrementally, but none is set. Choose a primary "
                "key for the table in its sync settings, or switch it to full table replication, then "
                "re-enable the sync."
            ),
            # MySQL/MariaDB error 1045 (ER_ACCESS_DENIED_ERROR): the user/password (or the
            # user's host grant) is wrong. Surface it as an auth failure — mirroring the Postgres
            # source — so the user fixes credentials instead of the generic "check connection
            # details" message sending them to check the host/port.
            "Access denied for user": _INVALID_CREDENTIALS_ERROR,
            # TiDB Cloud's own ER_ACCESS_DENIED_ERROR (also 1105) wording, distinct from the
            # standard MySQL "Access denied for user" text above: it points the user at TiDB
            # Cloud's docs on the cluster-tier username prefix a Serverless cluster requires
            # (e.g. `<prefix>.root`). Same root cause — wrong credentials, or a username missing
            # that prefix — so it's non-retryable for the same reason, but needs its own key since
            # neither existing "Access denied" phrase appears in it. Match the stable sentence,
            # excluding TiDB's own docs URL that follows it.
            "Access denied. Please check your user name and password": (
                "TiDB Cloud rejected the username or password. If you're connecting to a TiDB "
                "Cloud Serverless cluster, make sure your username includes the required cluster "
                "prefix (see TiDB Cloud's connection docs). Otherwise check the user and password "
                "for this source and try again."
            ),
            # MySQL/MariaDB error 4151 (ER_ACCOUNT_HAS_BEEN_LOCKED): a DB admin locked the connecting
            # account (`ALTER USER ... ACCOUNT LOCK`, or an automatic lock after too many failed
            # logins under `failed_login_attempts`/`password_lock_time`). Only a DB admin can unlock
            # it, and every retry authenticates as the same locked account, so it fails identically
            # forever. Match the locale-independent error code (the message text is translated on
            # non-English servers).
            "(4151,": "Your MySQL/MariaDB user account is locked (error 4151). Ask your database admin to unlock it (for example with 'ALTER USER ... ACCOUNT UNLOCK'), then retry the sync.",
            # MySQL/MariaDB error 1049 (ER_BAD_DB_ERROR): the configured database doesn't exist on
            # the server — it was renamed or dropped after the source was set up, or the connection
            # was reconfigured to point at a different server. `validate_credentials` already
            # catches this at create time via `_VALIDATE_CONNECTION_HINTS`, but that hint only fires
            # on the create-time probe; a database dropped later only surfaces here, mid-sync. Every
            # retry connects with the same database name and fails identically. Match the
            # locale-independent error code (the database name is volatile and the message text is
            # translated on non-English servers).
            "(1049,": "The database configured for this source no longer exists (MySQL error 1049). It may have been renamed or dropped. Update the database name in your source settings, or restore it, then resync.",
            "sqlstate 42S02": None,  # Table not found error
            # MySQL/MariaDB error 1146 (ER_NO_SUCH_TABLE): a table the sync reads no longer exists
            # in the source — it was renamed or dropped after the schema was set up. The streaming
            # query reissues the same statement on every attempt, so it fails identically forever.
            # Match the locale-independent error code (the table name is volatile and the message
            # text is translated on non-English servers): `(1146,` appears both in the raw pymysql
            # `str(exc)` the import/sync path classifies — `(1146, "Table ... doesn't exist")` — and
            # in the class-name-prefixed `ProgrammingError: (1146, ...)` form the refresh-schemas
            # path builds. The previous `"ProgrammingError: (1146"` key only matched the latter, so
            # sync hit this error retried to the maximum instead of stopping.
            "(1146,": "A table this sync reads no longer exists in your source database (MySQL error 1146). It was most likely renamed or dropped — restore the table, or remove it from the sync, then resync.",
            # MySQL/MariaDB error 1356 (ER_VIEW_INVALID): a view the sync reads is broken — it
            # references tables/columns that were dropped or renamed, or the view's definer lost the
            # rights to read them. The streaming query reissues the same statement every attempt, so
            # it fails identically forever. Match the locale-independent code `(1356,`, which appears
            # both in the raw pymysql `str(exc)` the import/sync path classifies — `(1356, "View ...
            # references invalid table(s) ...")` — and in the class-name-prefixed
            # `OperationalError: (1356, ...)` form the refresh-schemas path builds. The previous
            # `"OperationalError: (1356"` key only matched the latter.
            "(1356,": "A view this sync reads is no longer valid (MySQL error 1356). It references tables or columns that were dropped or renamed, or its definer lost access to them — fix the view definition in your source database, or remove it from the sync, then resync.",
            "Bad handshake": None,
            # Raised by the `sshtunnel` library (via the shared `open_ssh_tunnel` helper) when the
            # SSH tunnel can't be brought up — the bastion host is unreachable, the host/port is
            # wrong, the SSH key/credentials are rejected, or a firewall blocks PostHog's IPs. The
            # main streaming path already classifies this via `Any_Source_Errors`, but the schema-
            # discovery activity only checks the per-source dict, so without this entry it keeps
            # retrying and reporting the customer's gateway misconfig as error-tracking noise.
            # Postgres and MSSQL already treat this identical error as non-retryable.
            "Could not establish session to SSH gateway": "Could not connect to your SSH tunnel. Check that the SSH host, port, and credentials are correct, the bastion host is running and reachable, and that PostHog's IP addresses are allowed through its firewall.",
            # paramiko raises a bare, message-less EOFError when the SSH gateway accepts the TCP
            # connection but drops it mid-handshake (a non-SSH service on the port, the bastion
            # refusing PostHog's IPs, a proxy resetting the stream). sshtunnel doesn't wrap it, so
            # without translation it surfaces as an empty-message crash that matches no rule and
            # retries forever. `connect` re-raises it as `_SSH_HANDSHAKE_EOF_ERROR` — same
            # gateway-configuration class as "Could not establish session to SSH gateway" above.
            _SSH_HANDSHAKE_EOF_ERROR: "Could not connect to your SSH tunnel — the gateway accepted the connection but closed it during the SSH handshake. Check that the SSH host and port point to an SSH server (not the database port), that the bastion is running and reachable, and that PostHog's IP addresses are allowed through its firewall, then re-enable the sync.",
            # `_pinned_ssh_host` (common/mixins.py) re-checks the SSH tunnel host on every connect,
            # since a host that resolved to a public address at setup can drift (DNS change, or a
            # short-TTL record). It rejects the host if it doesn't resolve or resolves to a
            # private/internal address, which is a config problem only the customer can fix, so
            # retrying just re-hits the same rejection. Match the stable prefix and exclude the
            # volatile host/IP details that follow it in `resolution.error`.
            "SSH tunnel host not allowed": (
                "PostHog rejected the SSH tunnel host for this source because it either couldn't "
                "be resolved, or resolves to a private/internal address. Check that the SSH tunnel "
                "host is spelled correctly and reachable from the public internet, then re-enable "
                "the sync."
            ),
            # MySQL/MariaDB error 1129 (ER_HOST_IS_BLOCKED): the server has blocked our import
            # host because aborted/interrupted connections from it exceeded `max_connect_errors`.
            # The block is server-side state that only a DB admin can clear (FLUSH HOSTS /
            # `mysqladmin flush-hosts`, a restart, or raising `max_connect_errors`) — retrying just
            # adds more failed connections and keeps the host blocked. Match only the stable phrase,
            # not the volatile host IP or the `mysqladmin`/`mariadb-admin` wording that varies by server.
            "is blocked because of many connection errors": "Your MySQL/MariaDB server has blocked PostHog's host after too many interrupted connections (error 1129). Ask your database admin to run 'FLUSH HOSTS' (or 'mysqladmin flush-hosts') and consider raising 'max_connect_errors', then retry the sync.",
            # OpenSSL's signature for "tried to speak TLS to an endpoint that replied with
            # non-TLS bytes" — the source has SSL enabled but the server (or a proxy in front
            # of it, e.g. a plain TCP proxy) doesn't speak TLS, or the host/port is wrong. This
            # arrives wrapped as a pymysql OperationalError(2013, 'Lost connection ...'), but it
            # is a deterministic config mismatch, not the transient connection-drop that 2013
            # usually signals — so match only the stable SSL token, never the generic 2013 text.
            "[SSL: WRONG_VERSION_NUMBER]": "We couldn't establish an SSL connection to your MySQL server — it responded as if SSL is not enabled. If your server (or a proxy in front of it) doesn't support SSL, set 'Use SSL?' to No; otherwise check that you're connecting to an SSL-enabled host and port.",
            # Apache Doris FE (its MySQL-protocol-compatible frontend) rejects the handshake with
            # its own ER_UNKNOWN_ERROR (1105) wording when the client requests TLS/SSL but the FE
            # has SSL turned off — the same deterministic config mismatch as the generic
            # WRONG_VERSION_NUMBER case above, just reported in Doris's own text instead of a raw
            # OpenSSL error. Every retry requests the same SSL handshake and gets rejected
            # identically. Match the stable Doris-specific phrase (code 1105 is MySQL's generic
            # catch-all, shared with unrelated Vitess/TiProxy payloads already handled elsewhere).
            "Doris FE MySQL SSL is disabled": "Your Apache Doris server has SSL disabled, but this source requested an SSL connection. Set 'Use SSL?' to No in your source settings, then re-enable the sync — or enable SSL on your Doris FE server.",
            # MySQL error 3159 (ER_SECURE_TRANSPORT_REQUIRED): the server runs with
            # `require_secure_transport=ON` but the source has SSL turned off, so every connect is
            # rejected before auth. Match the locale-independent code, as the message is translated
            # on non-English servers.
            "(3159,": "Your MySQL server only accepts encrypted connections, but SSL is turned off for this source. Set 'Use SSL?' to Yes in your source settings, then re-enable the sync.",
            # Raised from the shared `_decimal_array_from_values` fallback in
            # `pipelines/core/arrow_utils.py` when a numeric/decimal value exceeds Delta Lake's
            # decimal budget (precision > 76 or scale > 32). Fixed source-data shape — retrying
            # won't help.
            "Cannot build decimal array from values": "One of your numeric columns contains values that exceed our decimal storage limits (max precision 76, max scale 32). Please constrain the column with a lower precision/scale, cast it to text in a view, or round the values at the source.",
            # Raised from the shared `evolve_pyarrow_schema` in `pipelines/core/arrow_utils.py`
            # when an integer column's source type was widened (e.g. `INT` → `BIGINT`) after the
            # destination table was created with the narrower type. Delta Lake can't widen an
            # existing column in place, so retrying won't help — the table must be reset and
            # fully re-synced to adopt the new type.
            "Source column type changed": "A column's type changed in your source database (for example an integer column was widened to bigint) and no longer fits the type we stored. We can't widen an existing column in place — please reset and fully re-sync this table to adopt the new type.",
            # MySQL/MariaDB error 1054 (ER_BAD_FIELD_ERROR): a column the sync query references no
            # longer exists in the source table — almost always the configured incremental field
            # after the column was renamed or dropped (schema drift). The streaming query reissues
            # the same WHERE/ORDER BY on every attempt, so it fails identically forever; the COUNT(*)
            # probe already swallows this same error expecting it to be classified here. Match on
            # "Unknown column" alone (not anchored to a `(1054, "` prefix) so it also catches Vitess/
            # PlanetScale's vtgate, which re-wraps the same 1054 error with its own gRPC preamble —
            # e.g. `(1054, 'unknown: target: ...: vttablet: rpc error: code = NotFound desc = Unknown
            # column ... (errno 1054) ...')` — where the message text sits well after `(1054, ` and
            # behind a single quote rather than the double quote pymysql itself uses.
            "Unknown column": "A column referenced during sync no longer exists in your source table (MySQL error 1054). This usually means a column was renamed or dropped — if it's the table's incremental field, update it to a column that exists (or switch to a full re-sync), then resync.",
            # MySQL/MariaDB error 1130 (ER_HOST_NOT_PRIVILEGED): the server has no grant permitting
            # PostHog's connecting host, so the handshake is rejected before any credentials are
            # checked. Only a DB admin can fix this server-side (GRANT for the host, or allow our
            # egress / SSH-tunnel host) — retrying connects from the same host fails identically.
            # Match the stable tail phrase, not the volatile host in the message prefix, and not the
            # vendor name that follows it: MariaDB renders this same error as "...this MariaDB
            # server", not "...this MySQL server", so anchoring on the vendor name missed every
            # MariaDB server.
            "is not allowed to connect to this": "Your MySQL/MariaDB server isn't allowing connections from PostHog's host (error 1130). Ask your database admin to grant access for the connecting host (or allow our IP / SSH-tunnel host), then retry the sync.",
            # MySQL/MariaDB error 1226 (ER_USER_LIMIT_REACHED): the connecting user account has a
            # `MAX_CONNECTIONS_PER_HOUR` resource limit set (via `CREATE USER`/`GRANT ... WITH
            # MAX_CONNECTIONS_PER_HOUR`), and this hour's quota is used up. The counter only resets
            # at the top of the next clock hour, so retrying immediately keeps failing identically
            # and just spends more of the next hour's quota re-attempting — only a DB admin raising
            # or removing the limit fixes it. Match the locale-independent error code (the username
            # and current-value count are volatile).
            "(1226,": "Your MySQL/MariaDB user account has a 'max_connections_per_hour' resource limit configured, and PostHog has used it up for this hour (error 1226). The limit resets at the top of the next hour, but retrying now only spends more of that quota. Ask your database admin to raise or remove the limit on the connecting user, then resync.",
            # MySQL/MariaDB error 1142 (ER_TABLEACCESS_DENIED_ERROR): the connecting user authenticated
            # fine but lacks the SELECT privilege on a table the sync reads — distinct from the 1045
            # login failure already handled above. Only a DB admin can GRANT it, and the streaming query
            # reissues the same statement every attempt, so it fails identically forever. Match the
            # locale-independent error code (the user, host, and table are volatile and the message text
            # is translated on non-English servers), consistent with the other code-prefixed entries.
            "(1142,": "PostHog's database user doesn't have SELECT permission on a table this sync reads (MySQL error 1142). Ask your database admin to grant SELECT on it, or remove that table from the sync, then resync.",
            # MySQL/MariaDB error 1038 (ER_OUT_OF_SORTMEMORY): the server's `sort_buffer_size` is too
            # small to filesort the `ORDER BY <incremental_field>` the incremental query requires. We
            # already try to dodge the sort with the in-activity FORCE INDEX fallback (see
            # `_is_bad_plan_error`); this only escapes once that fallback can't apply — no usable index
            # on the incremental field. Both `sort_buffer_size` and the missing index are static
            # server-side state, so every retry filesorts the same rows and fails identically. Match the
            # locale-independent error code (the trailing message text is translated on non-English
            # servers) so it catches both the raw pymysql string and the wrapped `(1038, ...)` form.
            "(1038,": "Your MySQL/MariaDB server ran out of sort buffer memory while ordering this table by its incremental field (error 1038). We try to avoid the sort by forcing the incremental field's index, but this table has no usable index on that field. Add an index on the incremental field, raise the server's 'sort_buffer_size', or switch this table to a full re-sync, then resync.",
            # MySQL/MariaDB error 3024 (ER_QUERY_TIMEOUT): the server's own `max_execution_time`
            # cap killed the `ORDER BY <incremental_field>` query before the filesort could
            # finish. We already try to dodge the sort with the in-activity FORCE INDEX fallback
            # (see `_is_bad_plan_error`); this only escapes once that fallback can't apply — no
            # usable index on the incremental field. Both `max_execution_time` and the missing
            # index are static server-side state, so every retry filesorts the same rows and
            # fails identically. Match the locale-independent error code (the trailing message
            # text is translated on non-English servers).
            "(3024,": "Your MySQL/MariaDB server's maximum statement execution time was exceeded while ordering this table by its incremental field (error 3024). We try to avoid the sort by forcing the incremental field's index, but this table has no usable index on that field. Add an index on the incremental field, raise the server's 'max_execution_time', or switch this table to a full re-sync, then resync.",
            # MariaDB error 1969 (ER_STATEMENT_TIMEOUT): MariaDB's own `max_statement_time` cap
            # killed the `ORDER BY <incremental_field>` query before the filesort could finish —
            # the same symptom as 3024 above, just MariaDB's variant of the setting. We already
            # try to dodge the sort with the in-activity FORCE INDEX fallback (see
            # `_is_bad_plan_error`); this only escapes once that fallback can't apply — no usable
            # index on the incremental field. Both `max_statement_time` and the missing index are
            # static server-side state, so every retry filesorts the same rows and fails
            # identically. Match the locale-independent error code (the trailing message text is
            # translated on non-English servers).
            "(1969,": "Your MariaDB server's maximum statement execution time was exceeded while ordering this table by its incremental field (error 1969). We try to avoid the sort by forcing the incremental field's index, but this table has no usable index on that field. Add an index on the incremental field, raise the server's 'max_statement_time', or switch this table to a full re-sync, then resync.",
            # MySQL/MariaDB error 2013 (lost connection during query) that escapes the in-activity
            # FORCE INDEX fallback because the incremental field has no usable index (see
            # `MySQLUnavoidableFilesortError` in mysql.py). The un-indexed full-table sort re-times-out
            # every run, so it's deterministic — unlike the generic transient 2013 drop, which stays
            # retryable. Match the stable marker, which carries no host or query text.
            UNAVOIDABLE_FILESORT_LOST_CONNECTION_ERROR: "Your MySQL/MariaDB server closed the connection while ordering this table by its incremental field (error 2013). We try to avoid the sort by forcing the incremental field's index, but this table has no usable index on that field. Add an index on the incremental field, or switch this table to a full re-sync, then resync.",
            # MySQL/MariaDB error 3 (EE_WRITE): the server hit ENOSPC writing a temporary file to
            # its own temp directory (e.g. `/rdsdbdata/tmp/...`) — almost always a large filesort
            # spilling the `ORDER BY <incremental_field>` sort to disk. The server's temp filesystem
            # being full is static customer-side state, so every retry filesorts the same rows and
            # fails identically. Match only the errno marker MySQL/MariaDB itself renders in English
            # (`OS errno 28 -` / `Errcode: 28`), not the trailing OS `strerror(28)` text, which is
            # locale-dependent and translated on non-English servers (e.g. French renders "No space
            # left on device" as "Aucun espace disponible sur le périphérique") — matching that text
            # would leave the sync retrying forever on exactly the servers this entry targets. Also
            # deliberately excludes a Python `OSError` (`[Errno 28] No space left on device`) — a
            # full *worker* disk is our own transient infra problem that must stay retryable, not the
            # customer's server running out of space.
            "OS errno 28 -": "Your MySQL/MariaDB server ran out of disk space while writing a temporary file for this sync ('No space left on device'). Syncing a large table can spill a big sort to the server's temporary directory. Free up disk space on your database server, add an index on this table's incremental field so the sync avoids the large sort, or switch the table to a full re-sync, then resync.",
            "Errcode: 28": "Your MySQL/MariaDB server ran out of disk space while writing a temporary file for this sync ('No space left on device'). Syncing a large table can spill a big sort to the server's temporary directory. Free up disk space on your database server, add an index on this table's incremental field so the sync avoids the large sort, or switch the table to a full re-sync, then resync.",
            # MySQL/MariaDB error 1041 (ER_OUT_OF_RESOURCES): mysqld itself couldn't allocate memory
            # for the connection/query — the host's available memory (or its configured swap) is
            # exhausted, whether by mysqld or another process on the same host. Static server-side
            # resource state, so every retry hits the same wall — the Postgres source treats its
            # equivalent (SQLSTATE 53200 "out of memory") the same way. Match the locale-independent
            # error code (the trailing "ulimit"/swap guidance is MySQL's own, not translated).
            "(1041,": "Your MySQL/MariaDB server ran out of memory (error 1041). This usually means mysqld or another process on the host is using all available memory, or the host needs more swap space. Free up memory on your database server, raise mysqld's memory limit (for example via 'ulimit'), or add swap space, then resync.",
            # pymysql encodes the handshake fields (host, user, password, database) as latin-1;
            # a value carrying a non-latin-1 character — most often an invisible zero-width space
            # (U+200B) pasted in from another app — raises UnicodeEncodeError before any packet is
            # sent, so the connect fails identically on every retry. Match the codec's stable
            # range-256 reason, not the volatile character/position: it appears in the raw str(exc)
            # the sync path classifies and in the " ".join(e.args) form validate_credentials builds
            # (the formatted "codec can't encode character" text is reconstructed in neither).
            "ordinal not in range(256)": "One of your connection details contains an invisible or unsupported character (for example a zero-width space pasted in from another app). Retype the affected field — host, database, user, or password — by hand instead of pasting it, then re-enable the sync.",
            # Vitess/PlanetScale vtgate error 1105 (ER_UNKNOWN_ERROR) raised when the target
            # keyspace ("branch" in PlanetScale) has been deleted or put to sleep. Unlike the other
            # transient 1105 payloads mysql.py already retries in-process (`code = Unavailable`,
            # `reparent operation in progress`), a sleeping branch never wakes on its own — PlanetScale
            # only wakes it from the dashboard or once a billing issue is resolved — and a deleted
            # branch never comes back, so every retry fails identically. Match the stable phrase,
            # excluding the volatile branch id that follows it.
            "branch is missing or sleeping": "The PlanetScale (or Vitess) branch this source connects to has been deleted or put to sleep. Wake it from the PlanetScale dashboard (or resolve any billing issue), or point this source at a database that exists, then resync.",
            # MySQL/MariaDB error 3032 (ER_SERVER_OFFLINE_MODE): a DB admin put the server into
            # offline mode (`SET GLOBAL offline_mode = ON`), typically to drain non-admin clients
            # ahead of maintenance. An already-open connection is allowed to finish its current
            # statement but gets this error on the next one — which is exactly the streaming read
            # this source is mid-way through when it hits this. Only an admin with CONNECTION_ADMIN/
            # SUPER can turn it back off, and every retry reconnects as the same non-admin user, so it
            # fails identically until they do — the same "wait for an admin action" class as the
            # locked-account (4151) and host-blocked (1129) entries above. Match the locale-independent
            # error code (the message text is translated on non-English servers).
            "(3032,": "Your MySQL/MariaDB server is in offline mode (error 3032), which a database admin turned on to block non-admin connections, usually ahead of maintenance. Ask your database admin to turn it back off ('SET GLOBAL offline_mode = OFF'), then retry the sync.",
            # Error 6400 isn't standard MySQL/MariaDB numbering — it's a vendor extension some
            # MySQL-wire-protocol servers (e.g. SingleStore) use for their own health monitor putting
            # the server into offline mode automatically, most often because it's low on disk space.
            # Unlike the admin-triggered (3032,) case above, no person flips this switch, but the
            # effect on the sync is identical: every retry reconnects to the same offline server and
            # fails the same way until the triggering resource problem is resolved. Match the
            # locale-independent code — the reason text and the timestamp that follow it are volatile
            # and vendor-specific.
            "(6400,": "Your database server put itself into offline mode (error 6400) because its own health monitor flagged a resource problem, most often low disk space. Free up disk space (or resolve whatever resource issue the server reported) on your database server — it should come back online on its own once the condition clears — then retry the sync.",
        }

    def get_retryable_errors(self) -> set[str]:
        # `_connect_with_transient_retry` already retries this exact drop in-process (see
        # `_is_transient_connect_drop` in mysql.py) before re-raising once its attempt budget is
        # exhausted; the streaming path's FORCE INDEX fallback does the same for a mid-query drop
        # (see `_is_bad_plan_error`). Either way, Temporal retries the whole activity next and the
        # failure is transient and self-recovering, so don't surface it as tracked exception noise.
        #
        # "Too many connections" (MySQL error 1040) shares the same contract: `_connect_with_transient_retry`
        # retries it in-process too (see `_is_transient_too_many_connections`) — a slot frees the moment
        # another connection closes, mirroring the Postgres source's connection-limit handling.
        #
        # "Can't create a new thread" (MySQL error 1135) is the same class of transient host-capacity
        # condition — the server hit its OS thread/process limit rather than `max_connections` — and is
        # retried in-process the same way (see `_is_transient_cant_create_thread`).
        #
        # A Vitess/PlanetScale shard mid-reparent (see `_is_transient_vitess_reparent`) shares the same
        # contract too: `_retry_on_transient_tablet_unavailable` already retries it in-process during
        # metadata discovery, but a reparent can outlast that bounded in-process budget, so match the
        # stable phrase here as a backstop — Temporal's own activity retry lands on the newly promoted
        # primary once the reparent completes.
        return {
            _CANT_CONNECT_ERROR,
            "Lost connection to MySQL server during query",
            # A proxy in front of the database could not reach its backend and relayed that
            # handshake failure as a 2013. `_retry_on_transient_tablet_unavailable` already retries
            # it in-process during metadata discovery (see `_is_transient_metadata_query_reset`);
            # this is the backstop for a backend outage that outlasts that budget. The refused
            # variant (`_PROXY_BACKEND_CONNECTION_REFUSED_ERROR`) is non-retryable, and the
            # non-retryable match wins.
            _PROXY_BACKEND_HANDSHAKE_TOKEN,
            "Too many connections",
            "Can't create a new thread",
            "reparent operation in progress",
            # TiProxy cannot reach a TiDB backend due to a failover, restart, or momentary
            # network blip. `_connect_with_transient_retry` already retries it in-process (see
            # `_is_transient_tiproxy_unavailable` in mysql.py). This entry is the backstop for
            # the rare case where it exhausts that budget so Temporal's own activity retry
            # can recover it rather than surfacing it as error-tracking noise.
            "TiProxy fails to connect to TiDB",
            # A TiDB-fronting gateway's own 1105 wording for the same "no backend reachable"
            # condition as the TiProxy case above — it found zero TiDB instances to route to
            # rather than failing to reach one it knew about. `_connect_with_transient_retry`
            # already retries it in-process (see `_is_transient_no_available_tidb_instances` in
            # mysql.py); this is the backstop for the rare case where it exhausts that budget.
            "No available TiDB instances, please make sure TiDB is available",
            # A Vitess/PlanetScale vtgate found zero serving tablet endpoints for the target
            # keyspace/shard/tablet-type — the same gRPC `Unavailable` status as `code =
            # Unavailable` above, phrased differently. Both `_connect_with_transient_retry` and
            # `_retry_on_transient_tablet_unavailable` already retry it in-process (see
            # `_is_transient_vitess_no_endpoints` in mysql.py); this is the backstop for the rare
            # case where it exhausts that budget.
            "vtgate connection error: no endpoints",
            # Vitess/PlanetScale vtgate error 1105 raised while a streaming query is in flight:
            # vtgate's own gRPC client to the backend vttablet was already closing (a tablet
            # swap during a failover, reparent, or health-check-triggered pool recycle) when the
            # query's RPC was submitted. Same transient, self-healing class as `code = Unavailable`
            # and "reparent operation in progress" above, but hits mid-stream — a path with no
            # in-process retry wrapper of its own — so there's nothing to backstop; this entry is
            # the only classification. Match the stable gRPC-go message, excluding the volatile
            # keyspace/shard/tablet-type target prefix that precedes it.
            "grpc: the client connection is closing",
            # `_SSH_FORWARD_FAILED_ERROR` reaches here once `_connected_ssh_tunnel`'s own ~14 second
            # retry gives up opening the port forward to the database behind the bastion. See its
            # definition above for why that stays retryable rather than disabling the schema.
            _SSH_FORWARD_FAILED_ERROR,
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        # Without this, the job stores pymysql's raw tuple, which repeats the customer's host.
        return {
            _CANT_CONNECT_ERROR: _CANT_CONNECT_EXHAUSTED_MESSAGE,
            _SSH_FORWARD_FAILED_ERROR: _SSH_FORWARD_FAILED_EXHAUSTED_MESSAGE,
        }

    def reconcile_schema_metadata(
        self,
        source: "ExternalDataSource",
        source_schemas: list[SourceSchema],
        team_id: int,
    ) -> list[str]:
        """Delegates to `reconcile_mysql_schemas` so direct-query mode also rebuilds DWH tables."""
        return reconcile_mysql_schemas(source=source, source_schemas=source_schemas, team_id=team_id)

    def get_connection_metadata(
        self, config: MySQLSourceConfig, team_id: int, require_ssl: bool = False
    ) -> dict[str, object]:
        # `require_ssl` keeps signature parity with Postgres; MySQL SSL is governed by
        # `config.using_ssl` inside `connect`.
        with self.get_implementation.connect(config, team_id=team_id) as conn:
            return get_mysql_connection_metadata(conn, database=config.database)

    def validate_credentials(
        self,
        config: MySQLSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        # `require_ssl` keeps signature parity with Postgres; MySQL SSL is governed by
        # `config.using_ssl` inside `connect`.
        is_ssh_valid, ssh_valid_errors = self.ssh_tunnel_is_valid(config, team_id)
        if not is_ssh_valid:
            return is_ssh_valid, ssh_valid_errors

        # A pasted URL or connection string in the host field otherwise fails DNS resolution with a
        # misleading "check the spelling" message that echoes the raw value back (which can embed
        # credentials). Catch it early with an actionable message that never reflects the input.
        # A scheme-less paste ("db.example.com/mydb", "user:secret@db.example.com") has no "://",
        # so match the path and userinfo separators — neither is legal in a hostname anyway.
        if "/" in config.host or "@" in config.host:
            return False, _HOST_IS_URL_ERROR

        valid_host, host_errors = self.is_database_host_valid(
            config.host, team_id, using_ssh_tunnel=config.ssh_tunnel.enabled if config.ssh_tunnel else False
        )
        if not valid_host:
            return valid_host, host_errors

        try:
            self.get_schemas(config, team_id, api_version=api_version)
        except (HostNotAllowedError, TemporaryHostResolutionError, TLSConfigurationError) as e:
            # The host policy refused the host, its lookup never answered, or the TLS fields contradict
            # each other. Each carries its own user-facing wording and none is a PostHog defect, so they
            # are not captured.
            return False, str(e)
        except BaseSSHTunnelForwarderError as e:
            # sshtunnel surfaces raw library strings (e.g. "Could not establish session to SSH
            # gateway"); map them to the friendly guidance in `get_non_retryable_errors` — which the
            # generic `except Exception` branch below already applies — instead of leaking the
            # internal wording to the wizard.
            ssh_error = e.value or ""
            if isinstance(e, SSHGatewayClosedBeforeBannerError):
                return False, SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE
            if _SSH_FORWARD_FAILED_ERROR in ssh_error:
                # Stays out of `get_non_retryable_errors` — see that constant's definition — so it
                # needs its own check here rather than falling out of the loop below.
                return False, _SSH_FORWARD_FAILED_MESSAGE
            for pattern, friendly_error in self.get_non_retryable_errors().items():
                if friendly_error and pattern in ssh_error:
                    return False, friendly_error
            return (
                False,
                f"Could not connect to {self.get_source_config.name} via the SSH tunnel. Please check all connection details are valid.",
            )
        except Exception as e:
            # Connection/credential failures we already classify as non-retryable during sync
            # (an unreachable host, a refused connection, a blocked host, an SSL mismatch, ...)
            # are expected user/upstream errors, not bugs on our side. Surface the friendly
            # message without reporting them to error tracking — only genuinely unexpected
            # failures get captured. Mirrors the Postgres and MSSQL `validate_credentials` handling.
            error_msg = " ".join(str(arg) for arg in e.args) if e.args else str(e)
            # Refine the generic connect failure into a specific, actionable message first.
            for hint_pattern, hint_message in _VALIDATE_CONNECTION_HINTS:
                if hint_pattern in error_msg:
                    return False, hint_message
            for pattern, friendly_error in self.get_non_retryable_errors().items():
                if pattern in error_msg:
                    return (
                        False,
                        friendly_error
                        or f"Could not connect to {self.get_source_config.name}. Please check all connection details are valid.",
                    )
            # `get_retryable_errors` holds these patterns, not `get_non_retryable_errors`, because a
            # sync retries them. They still are not PostHog defects, so they are not captured.
            if _is_transient_connect_closed(e):
                return False, _CONNECTION_CLOSED_DURING_CONNECT_ERROR
            if _is_transient_connect_error(e):
                return (
                    False,
                    f"Could not connect to {self.get_source_config.name}. Please check all connection details are valid.",
                )

            capture_exception(e)
            return (
                False,
                f"Could not connect to {self.get_source_config.name}. Please check all connection details are valid.",
            )

        return True, None

    def validate_credentials_for_access_method(
        self,
        config: MySQLSourceConfig,
        team_id: int,
        access_method: str,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        return self.validate_credentials(
            config, team_id, schema_name=schema_name, api_version=api_version, require_ssl=require_ssl
        )
