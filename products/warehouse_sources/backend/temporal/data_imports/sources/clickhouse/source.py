from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Optional, cast

from clickhouse_connect.driver.exceptions import ClickHouseError, DatabaseError, OperationalError
from sshtunnel import BaseSSHTunnelForwarderError

from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.facade.codebase_detection import detect
from products.warehouse_sources.backend.facade.source_config import (
    DataWarehouseSourceCategory,
    ReleaseStatus,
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
from products.warehouse_sources.backend.temporal.data_imports.sources.clickhouse.clickhouse import (
    INVALID_ARROW_STREAM_RESPONSE,
    NOT_A_CLICKHOUSE_HTTP_RESPONSE,
    BypassEnvProxy,
    ClickHouseConnectionError,
    _get_client,
    clickhouse_source,
    filter_clickhouse_incremental_fields,
    get_clickhouse_row_count,
    get_connection_metadata as get_clickhouse_connection_metadata,
    get_primary_keys_for_schemas as get_clickhouse_primary_keys_for_schemas,
    get_schemas as get_clickhouse_schemas,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import FieldType, SimpleSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HostNotAllowedError,
    SSHTunnelMixin,
    TemporaryHostResolutionError,
    ValidateDatabaseHostMixin,
    is_team_allowlisted_for_internal_hosts,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
    SourceSchema,
    rank_incremental_fields,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.base import (
    reconcile_source_schema_metadata,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.clickhouse import (
    ClickHouseSourceConfig,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType, IncrementalField

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client as ClickHouseClient

    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

# Shown when we can't map the failure to a specific cause. Names the usual
# culprits so the user has something concrete to check, rather than a bare
# "check your details".
GENERIC_CONNECTION_ERROR = (
    "Could not connect to ClickHouse. Check that the host and port are correct, the HTTPS setting matches "
    "your server, and that PostHog's IP addresses are allowed through any firewall."
)

# A pasted URL or connection string in the host field otherwise fails DNS resolution with a
# misleading "check the spelling" message that echoes the raw value back (which can embed
# credentials). Catch it early with an actionable message that never reflects the input.
_HOST_IS_URL_ERROR = (
    "Enter just the hostname in the host field (for example, play.clickhouse.com), not a full URL or "
    "connection string. Remove any scheme (like https://) and any username, password, port, or path."
)

# A transient gateway/rate-limit response that survived the in-process connect
# retries. The connection details are fine — the server is momentarily busy or
# waking (idle ClickHouse Cloud services routinely 5xx the first request), so
# ask the user to retry rather than implying their credentials are wrong.
_TEMPORARILY_UNAVAILABLE = (
    "ClickHouse is temporarily busy or unavailable and didn't accept the connection. Wait a moment and try again."
)

# Connections that skip the egress proxy don't follow redirects, so a redirecting endpoint
# comes back as a 3xx response code instead of a request to wherever it pointed.
_REDIRECTED = (
    "We reached your ClickHouse host but it redirected us, and redirects aren't followed. Point the source at the "
    "ClickHouse HTTP interface directly rather than at a proxy or load balancer in front of it."
)

# Matches the wording the other database sources use for a rejected login, so the same
# problem reads the same way across Postgres, MySQL and ClickHouse.
_INVALID_CREDENTIALS = (
    "The database rejected the username or password. Check the user and password for this source and try again."
)

# HTTP 530 isn't a real HTTP status — Cloudflare issues it, together with its own "error code"
# in the body, when a host is proxied through a Cloudflare Tunnel (cloudflared) and the tunnel has
# no live connection to the origin. Error 1033 is Cloudflare's own code for that case, not a
# ClickHouse one (ClickHouse's own codes top out around 1002, reserved for wrapped external
# exceptions). cloudflared drops and re-establishes its edge connections routinely (a deploy, a
# network blip, an edge rebalance), so this is read the same as the bare 5xx gateway responses
# below rather than assumed permanent — see get_retryable_errors.
_CLOUDFLARE_TUNNEL_DOWN = (
    "We reached a Cloudflare-proxied address for your ClickHouse host, but Cloudflare couldn't reach the origin "
    "— its Tunnel (cloudflared) has no active connection. Check that the Cloudflare Tunnel on your ClickHouse "
    "host is running and connected, then try again."
)

# clickhouse-connect reports a bare, body-less 407 the same way it does the bare 400/404 above
# ("HTTP driver received HTTP status 407 (for url <url>)"). Our own egress proxy's SSRF refusal
# is also a 407, but it always appends "server response: Egress proxying is denied ..." (see
# _EGRESS_DENIED_PRIVATE_HOST below) — a bare 407 with no such body means some other service
# answered on that host/port and demanded proxy credentials we have no way to supply, the same
# "wrong service is listening there" shape as 400/404.
_PROXY_AUTH_REQUIRED = (
    "We reached your ClickHouse host but it returned a 407 (Proxy Authentication Required), so it isn't "
    "serving the ClickHouse HTTP interface on that host/port — some other proxy or service answered instead. "
    "Please check the host, port, and HTTPS setting (and any tunnel or proxy in front of it)."
)

# PostHog's egress proxy is the SSRF backstop for this source (see `_get_client`'s docstring):
# it independently re-resolves the configured host on every connection and refuses one that
# answers with a private/internal address, even if the host passed this source's own DNS check
# at setup time (a short-TTL record can answer public for one lookup and private for the next).
# clickhouse-connect surfaces the refusal as a 407 naming the proxy's deny rule. Whichever rule
# fired, the configured host resolves somewhere PostHog won't connect to, and retrying re-resolves
# and gets denied again, so this is the customer's host/DNS to fix, not a transient failure.
_EGRESS_DENIED_PRIVATE_HOST = (
    "We can't connect to this ClickHouse host because it resolves to a private or internal address, which "
    "PostHog's egress proxy won't connect to. Use a host that's reachable from the public internet, or enable "
    "the SSH tunnel option if this database can't be exposed publicly."
)

# sshtunnel reports every failure to reach the gateway with this fixed wording, which names no fix.
_SSH_GATEWAY_SESSION_ERROR = "Could not establish session to SSH gateway"
_SSH_GATEWAY_UNREACHABLE_ERROR = (
    "Could not connect to your SSH tunnel. Check that the SSH host, port, and credentials are correct, the bastion "
    "host is running and reachable, and that PostHog's IP addresses are allowed through its firewall."
)
_SSH_TUNNEL_GENERIC_ERROR = (
    "Could not connect to ClickHouse through your SSH tunnel. Check the SSH tunnel settings for this source, then "
    "try again."
)

_HOST_NOT_RESOLVED = "Host could not be resolved. Check the host is spelled correctly and reachable from PostHog."

# Error message → user-friendly translation. Matched as a substring of the
# exception string. Patterns are lowercase-matched.
ClickHouseErrors: dict[str, str] = {
    "authentication failed": _INVALID_CREDENTIALS,
    "code: 516": _INVALID_CREDENTIALS,  # AUTHENTICATION_FAILED
    "code: 81": "Database does not exist. Check the database name is correct.",  # UNKNOWN_DATABASE
    "code: 60": "Table does not exist. Check the table still exists in your ClickHouse database.",  # UNKNOWN_TABLE
    "code: 192": _INVALID_CREDENTIALS,  # UNKNOWN_USER
    "code: 497": "Your ClickHouse user doesn't have permission to read this database. Grant the user SELECT on the database, then try again.",  # ACCESS_DENIED
    # Same wording as the MySQL source, so a wrong host or port reads the same across databases.
    "nodename nor servname provided": _HOST_NOT_RESOLVED,
    "name or service not known": _HOST_NOT_RESOLVED,
    "connection refused": "Could not connect to the host on the port given. Check the host and port are correct and the ClickHouse server is accepting connections.",
    "connection timed out": "Connection to ClickHouse timed out. Check that your database is reachable from the public internet and that PostHog's egress IP addresses are allowed through your firewall (see the docs). For a database that can't be exposed publicly, use the SSH tunnel option.",
    # Must stay above the generic "ssl" entry, which would otherwise match first and send the
    # user to the wrong toggle. Verification runs against the configured ClickHouse host even
    # over an SSH tunnel (server_hostname), so a mismatch is real: the certificate doesn't
    # cover the host the user configured. Deliberately does not suggest turning verification
    # off — that would train users into a MITM-able setup.
    "hostname mismatch": "The server's TLS certificate doesn't cover the ClickHouse host configured for this source. Use a host name the certificate covers.",
    "ssl": "TLS/SSL handshake failed. If your server does not use TLS, disable the HTTPS toggle.",
    # The host answered but isn't serving the ClickHouse HTTP interface on this
    # host/port (wrong port, a proxy, or a native-protocol port). Same wording
    # as the sync-time non-retryable handling.
    "received http status 404": "We reached your ClickHouse host but it returned a 404, so it isn't serving the ClickHouse HTTP interface on that host/port. Please check the host, port, and HTTPS setting (and any tunnel or proxy in front of it).",
    # clickhouse-connect's `_error_handler` only produces this wording ("received HTTP status
    # N" rather than "Received ClickHouse exception, code: N") when the response carries no
    # `X-ClickHouse-Exception-Code` header — a genuine ClickHouse query error always sets
    # that header, so a bare 400 means something in front of ClickHouse (a proxy, WAF, or
    # tunnel) rejected the request before it reached the server. Same cause as 404, different
    # status code some proxies use instead.
    "received http status 400": "We reached your ClickHouse host but it returned a 400, so it isn't serving the ClickHouse HTTP interface on that host/port. Please check the host, port, and HTTPS setting (and any tunnel or proxy in front of it).",
    # Matching "(for url" right after the code catches only the bare, body-less 407 — the
    # egress-proxy-deny 407 always has ", server response: Egress proxying is denied ..." between
    # the code and "(for url" instead, so it never matches this key. See `_PROXY_AUTH_REQUIRED`.
    "received http status 407 (for url": _PROXY_AUTH_REQUIRED,
    # `_get_client` raises this when the host answers 2xx with a body that isn't a
    # ClickHouse response (a proxy/LB page, or a different service on the host/port).
    "did not return a valid clickhouse response": NOT_A_CLICKHOUSE_HTTP_RESPONSE,
    "received http status 301": _REDIRECTED,
    "received http status 302": _REDIRECTED,
    "received http status 307": _REDIRECTED,
    "received http status 308": _REDIRECTED,
    "received http status 429": _TEMPORARILY_UNAVAILABLE,
    # A bare 500 (no X-ClickHouse-Exception-Code header, see get_retryable_errors) is a
    # proxy/load balancer in front of ClickHouse failing, not ClickHouse itself — same
    # transient shape as 502/503/504 below.
    "received http status 500": _TEMPORARILY_UNAVAILABLE,
    "received http status 502": _TEMPORARILY_UNAVAILABLE,
    "received http status 503": _TEMPORARILY_UNAVAILABLE,
    "received http status 504": _TEMPORARILY_UNAVAILABLE,
    # See _CLOUDFLARE_TUNNEL_DOWN above.
    "error code: 1033": _CLOUDFLARE_TUNNEL_DOWN,
    # PostHog's egress proxy denied the host as resolving to a private/internal address (see
    # `_EGRESS_DENIED_PRIVATE_HOST`'s definition for why this is deterministic).
    "egress proxying is denied": _EGRESS_DENIED_PRIVATE_HOST,
}


@SourceRegistry.register
class ClickHouseSource(SimpleSource[ClickHouseSourceConfig], SSHTunnelMixin, ValidateDatabaseHostMixin):
    codebase_detection = detect(
        env=("^CLICKHOUSE_", "^CHDB_ENABLED$", "^CHDB_DATA_PATH$"),
        npm=(
            "@clickhouse/client",
            "@clickhouse/client-web",
            "@clickhouse/client-common",
            "chdb",
            "clickhousectl",
            "clickhouse",
            "@apla/clickhouse",
        ),
        pypi=(
            "clickhouse-connect",
            "clickhouse-driver",
            "chdb",
            "chdb-core",
            "dbt-clickhouse",
            "mcp-clickhouse",
            "clickhousectl",
            "clickhouse-sqlalchemy",
            "asynch",
        ),
        cargo=("clickhouse", "clickhousectl", "chdb-rust", "adbc_clickhouse", "clickhouse-c-rs", "clickhouse-rs"),
        composer=("smi2/phpclickhouse", "glushkovds/phpclickhouse-laravel", "the-tinderbox/clickhouse-php-client"),
        go=(
            "github.com/ClickHouse/clickhouse-go",
            "github.com/ClickHouse/ch-go",
            "github.com/chdb-io/chdb-go",
            "github.com/kshvakov/clickhouse",
            "github.com/mailru/go-clickhouse",
        ),
        hex=("ch", "ecto_ch", "pillar"),
        maven=(
            "com.clickhouse:clickhouse-jdbc",
            "com.clickhouse:client-v2",
            "com.clickhouse:jdbc-v2",
            "com.clickhouse:clickhouse-jdbc-all",
            "com.clickhouse:clickhouse-http-client",
            "com.clickhouse:clickhouse-client",
            "com.clickhouse:clickhouse-data",
            "com.clickhouse:clickhouse-r2dbc",
            "com.clickhouse:clickhouse-r2dbc_0.9.1",
            "com.clickhouse:clickhouse-grpc-client",
            "com.clickhouse:clickhouse-tcp-client",
            "com.clickhouse:clickhouse-cli-client",
            "com.clickhouse.spark:clickhouse-spark-runtime-3.3_2.12",
            "com.clickhouse.spark:clickhouse-spark-runtime-3.3_2.13",
            "com.clickhouse.spark:clickhouse-spark-runtime-3.4_2.12",
            "com.clickhouse.spark:clickhouse-spark-runtime-3.4_2.13",
            "com.clickhouse.spark:clickhouse-spark-runtime-3.5_2.12",
            "com.clickhouse.spark:clickhouse-spark-runtime-3.5_2.13",
            "com.clickhouse.spark:clickhouse-spark-runtime-4.0_2.13",
            "com.clickhouse.flink:flink-connector-clickhouse",
            "com.clickhouse.flink:flink-connector-clickhouse-1.17",
            "com.clickhouse.flink:flink-connector-clickhouse-2.0.0",
            "ru.yandex.clickhouse:clickhouse-jdbc",
            "com.github.housepower:clickhouse-spark-runtime-3.2_2.12",
            "com.github.housepower:clickhouse-spark-runtime-3.2_2.13",
            "com.github.housepower:clickhouse-spark-runtime-3.3_2.12",
            "com.github.housepower:clickhouse-spark-runtime-3.3_2.13",
            "com.github.housepower:clickhouse-spark-runtime-3.4_2.12",
            "com.github.housepower:clickhouse-spark-runtime-3.4_2.13",
            "com.github.housepower:clickhouse-native-jdbc",
            "com.github.housepower:clickhouse-native-jdbc-shaded",
        ),
        rubygems=("click_house", "clickhouse-activerecord", "clickhouse"),
        swiftpm=("github.com/patrick-zippenfenig/clickhousenio",),
    )

    # Lets users pick which columns to sync (and, in the wizard, surfaces the
    # row-filter editor that shares the same column-selection modal).
    supports_column_selection: bool = True
    # Discovery reads the merge key off the table's sorting key, so a table without one has
    # nothing to merge on and is asked for a key like any SQL source.
    detects_primary_keys: bool = True
    supports_row_filters: bool = True

    api_docs_url = "https://clickhouse.com/docs"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.CLICKHOUSE

    @property
    def credential_kind(self) -> str | None:
        return "clickhouse"

    def _bypass_env_proxy(self, config: ClickHouseSourceConfig, team_id: int) -> BypassEnvProxy:
        """Why this connection may skip the egress proxy, or None to stay proxied.

        Two cases, both of which the proxy would refuse. Internal teams may point a source at a
        PostHog-internal host. And a tunneled connection is made to the tunnel's own loopback
        bind address, which the proxy blocks by design — clickhouse-connect honours HTTP_PROXY
        for every host including loopback, so the request would never reach the forwarded port
        and the tunnel would open no channel to the customer's ClickHouse. The tunnel claim is
        checked twice downstream: the tunnel helpers refuse to yield a non-loopback bind, and
        `_get_client` refuses a non-loopback host claiming "tunnel_loopback".

        ClickHouse is the only tunnel-capable source this bites: the other database drivers use
        raw TCP sockets and ignore the proxy env vars entirely.
        """
        if self.ssh_tunnel_enabled(config):
            return "tunnel_loopback"
        if is_team_allowlisted_for_internal_hosts(team_id):
            return "internal_team"
        return None

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.CLICKHOUSE,
            category=DataWarehouseSourceCategory.DATABASES,
            # "clickhouse cloud" also names the account-metadata source, and someone searching it
            # almost always wants to sync their service's tables, which is this source.
            keywords=["sql", "clickhouse cloud", "self-hosted"],
            releaseStatus=ReleaseStatus.GA,
            caption="Enter your ClickHouse connection details to pull data into the PostHog Data warehouse. Works with ClickHouse Cloud and with self-hosted ClickHouse. ClickHouse databases can be very large — we stream the data in Arrow batches to keep memory bounded.",
            iconPath="/static/services/clickhouse.png",
            docsUrl="https://posthog.com/docs/cdp/sources/clickhouse",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="connection_string",
                        label="Connection string (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="https://user:password@play.clickhouse.com:8443/default",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="host",
                        label="Host",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="play.clickhouse.com",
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
                        placeholder="8443",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="database",
                        label="Database",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="default",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="user",
                        label="User",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="default",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="password",
                        label="Password",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=False,
                        placeholder="",
                        secret=True,
                    ),
                    SourceFieldSelectConfig(
                        name="secure",
                        label="Use HTTPS?",
                        required=True,
                        defaultValue="true",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                    SourceFieldSelectConfig(
                        name="verify",
                        label="Verify SSL certificate?",
                        required=True,
                        defaultValue="true",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                    SourceFieldSSHTunnelConfig(name="ssh_tunnel", label="Use SSH tunnel?"),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "Code: 516": None,  # AUTHENTICATION_FAILED
            "Code: 81": None,  # UNKNOWN_DATABASE
            "Code: 60": None,  # UNKNOWN_TABLE
            "Code: 192": None,  # UNKNOWN_USER
            "Code: 497": None,  # ACCESS_DENIED
            "Authentication failed": None,
            # Raised by the `sshtunnel` library (via the shared `open_ssh_tunnel` helper) when the
            # SSH tunnel can't be brought up — the bastion host is unreachable, the host/port is
            # wrong, the SSH key/credentials are rejected, or a firewall blocks PostHog's IPs. It's
            # in `Any_Source_Errors`, but the import activity's `_handle_import_error` only consults
            # this per-source dict, so without the entry a down tunnel retries to the maximum and
            # reports the customer's gateway misconfig as error-tracking noise. Postgres, MySQL, and
            # MSSQL already treat this identical error as non-retryable.
            _SSH_GATEWAY_SESSION_ERROR: _SSH_GATEWAY_UNREACHABLE_ERROR,
            "Could not resolve the ClickHouse host": None,
            "nodename nor servname provided": None,
            "Name or service not known": None,
            "Connection refused": None,
            "No route to host": None,
            "certificate verify failed": None,
            "SSL: WRONG_VERSION_NUMBER": None,
            # clickhouse-connect's HTTP driver got a 404 back while opening the
            # connection ("HTTP driver received HTTP status 404 (for url <url>)").
            # The host responded but isn't serving the ClickHouse HTTP interface
            # on that path — typically a tunnel/proxy pointing at the wrong
            # service or an offline endpoint. A real ClickHouse server never
            # answers queries with 404, so retrying can't recover. We match only
            # 404, not transient gateway codes (502/503/504), which stay retryable.
            "received HTTP status 404": "We reached your ClickHouse host but it returned a 404, so it isn't serving the ClickHouse HTTP interface on that host/port. Please check the host, port, and HTTPS setting (and any tunnel or proxy in front of it).",
            # Same cause as the 404 above: clickhouse-connect only wraps a response as "received
            # HTTP status N" (rather than "Received ClickHouse exception, code: N") when it carries no
            # `X-ClickHouse-Exception-Code` header, which a genuine ClickHouse query error always
            # sets. A bare 400 means a proxy, WAF, or tunnel in front of ClickHouse rejected the
            # request before it reached the server, so retrying replays the identical failure.
            "received HTTP status 400": "We reached your ClickHouse host but it returned a 400, so it isn't serving the ClickHouse HTTP interface on that host/port. Please check the host, port, and HTTPS setting (and any tunnel or proxy in front of it).",
            # Bare, body-less 407 — matched the same way as validate_credentials's
            # ClickHouseErrors entry above (see _PROXY_AUTH_REQUIRED and the comment there for why
            # "(for url" right after the code keeps this distinct from the egress-proxy-deny 407
            # below, which always carries a "server response: Egress proxying is denied" body).
            "received HTTP status 407 (for url": _PROXY_AUTH_REQUIRED,
            # `_get_client` wraps the driver's construction-time probe failure ("too many
            # values to unpack") into this message when the host answers 2xx with a body that
            # isn't a ClickHouse response. The endpoint isn't serving the ClickHouse HTTP
            # interface, so retrying replays the identical failure. We match the stable phrase
            # from the wrapped message, not the volatile per-request URL or host.
            "did not return a valid ClickHouse response": NOT_A_CLICKHOUSE_HTTP_RESPONSE,
            "ArrowStream data that failed validation": INVALID_ARROW_STREAM_RESPONSE,
            # MEMORY_LIMIT_EXCEEDED — the source ClickHouse server (per-query
            # `max_memory_usage` budget or a server-wide OvercommitTracker kill)
            # ran out of memory running our extraction query. We already stream
            # in bounded Arrow blocks, so there's nothing to change our side:
            # the customer's database can't satisfy the query as configured.
            # Retrying just re-loads an already memory-pressured server, so stop
            # and tell them to act.
            "Code: 241": "Your ClickHouse server ran out of memory while we were reading a table. This usually means the database is too small for the table being synced. Try scaling up your ClickHouse service (or raising its memory limit), or sync a smaller table or use an incremental sync, then resume.",
            # NOT_ENOUGH_SPACE — the source ClickHouse server couldn't reserve
            # disk space for a temporary file while running our extraction query
            # (spilling a sort or buffering query output to disk). Its local disk
            # / filesystem cache is full and can't evict enough to continue. Like
            # Code: 241 this is a capacity problem on the customer's database, not
            # something we can change our side, so retrying just re-loads an
            # already disk-pressured server.
            "Code: 243": "Your ClickHouse server ran out of disk space while we were reading a table (it couldn't reserve space for a temporary file). Try scaling up your ClickHouse service or freeing disk space, or sync a smaller table or use an incremental sync, then resume.",
            # CANNOT_WRITE_TO_FILE_DESCRIPTOR (code 75) raised as an ErrnoException: the source
            # server's write() to a temporary file (spilling a sort or buffering query output)
            # failed with ENOSPC. Same capacity problem as Code: 243 above, just caught at the OS
            # write syscall instead of ClickHouse's own space-reservation check. We match the
            # stable errno/strerror text rather than "Code: 75" alone, since
            # CANNOT_WRITE_TO_FILE_DESCRIPTOR also covers unrelated write failures that should stay
            # retryable.
            "No space left on device": "Your ClickHouse server ran out of disk space while we were reading a table (it couldn't write a temporary file). Try scaling up your ClickHouse service or freeing disk space, or sync a smaller table or use an incremental sync, then resume.",
            # TOO_MANY_ROWS_OR_BYTES (code 396) — the source server's own `max_result_bytes`/
            # `max_result_rows` limit rejected our extraction query because the table
            # (or incremental window) is larger than that limit allows. Like Code: 241
            # and Code: 243 this is a capacity/config limit on the customer's database,
            # not something we can change our side, so retrying just replays the same
            # oversized query against the same limit. We match the ClickHouse error-code
            # name rather than "Code: 396" because some ClickHouse-compatible endpoints
            # (e.g. Tinybird) wrap this error without the usual "Code: NNN. DB::Exception:"
            # native wording.
            "TOO_MANY_ROWS_OR_BYTES": "Your ClickHouse server's result size limit was exceeded while reading this table. Raise the max_result_bytes/max_result_rows limit for the user PostHog connects with, sync fewer columns, or switch this table to an incremental sync so each run reads a smaller window, then resume.",
            # Raised from the shared `evolve_pyarrow_schema` in `pipelines/core/arrow_utils.py`
            # when an integer column's source type was widened (e.g. `Int32` → `Int64`) after
            # the destination table was created with the narrower type. Delta Lake can't widen
            # an existing column in place, so retrying won't help — the table must be reset and
            # fully re-synced to adopt the new type.
            "Source column type changed": "A column's type changed in your source database (for example an integer column was widened to bigint) and no longer fits the type we stored. We can't widen an existing column in place — please reset and fully re-sync this table to adopt the new type.",
            # Raised from `_get_table` when `system.columns` returns no columns for the
            # configured table — the table no longer exists in the source database at sync
            # time. It was dropped or renamed, or (commonly) the schema points at a
            # materialized view's auto-generated `.inner_id.<uuid>` inner table whose UUID
            # changed when the view was recreated. Either way the table is gone and retrying
            # replays the identical failure, so stop and tell the customer to fix the schema.
            # We match the stable suffix, not the volatile `<database>.<table>` prefix.
            "not found or has no columns": "We couldn't find this table in your ClickHouse database — it may have been dropped or renamed. If you were syncing a materialized view, sync it by its own name rather than its internal `.inner_id.<uuid>` table (those names change whenever the view is recreated). Remove or re-point this table in your source, then resync.",
            # UNKNOWN_IDENTIFIER (code 47): a column our extraction query references no longer
            # resolves against the table at query time, even though `system.columns` listed it at
            # discovery time — typically a View whose underlying table had a column renamed or
            # dropped after the View was created (ClickHouse doesn't keep a View's column list in
            # sync with the tables it selects from). The query reissues the same column list on
            # every attempt, so it fails identically forever. We match the numeric code, like the
            # other `Code: NNN` entries above, rather than the `(UNKNOWN_IDENTIFIER)` name suffix —
            # that suffix comes from the server's own exception text, but the code itself is the
            # more fundamental, guaranteed-present signal.
            "Code: 47": "A column referenced during sync no longer exists in your ClickHouse table (UNKNOWN_IDENTIFIER). This usually means a column was renamed or dropped in the underlying table or view — refresh this table's schema, deselect the missing column, or update the incremental field or row filter that references it, then resync.",
            # UNKNOWN_TYPE (code 50) raised while ClickHouse streams our extraction
            # query as Arrow: a selected column has a type ClickHouse can't serialize
            # to Arrow (e.g. an `AggregateFunction(...)` state column on an aggregating
            # materialized view). The column type is fixed, so retrying replays the
            # identical failure. We match the stable Arrow-conversion phrase, not the
            # volatile column name or type in the message.
            "is not supported for conversion into Arrow data format": "One of the columns in this table has a type ClickHouse can't export (for example an `AggregateFunction` state column on an aggregating materialized view). Deselect that column in this schema's column settings, or sync a view that finalizes it, then resync.",
            # clickhouse-connect surfaces our own egress proxy's SSRF refusal as "HTTP driver
            # received HTTP status 407, server response: Egress proxying is denied to host
            # '<ip>:<port>': ... denied by rule '<rule>'." The proxy re-resolves the configured
            # host on every connection independently of this source's own setup-time DNS check, so
            # a host that resolves to a private/internal address is denied every time, whichever
            # deny rule names it. Matched on the rule-agnostic, host-agnostic prefix rather than a
            # specific rule name or the volatile host/IP.
            "Egress proxying is denied": _EGRESS_DENIED_PRIVATE_HOST,
        }

    def get_retryable_errors(self) -> set[str]:
        # `_get_client` already retries dropped connections and rate limits in-process
        # (see clickhouse.py's `_is_retryable_connect_error`) before re-raising as
        # `ClickHouseConnectionError`. Bare HTTP 500/502/503/504 responses skip that
        # in-process retry by design (there's no proxy CONNECT to re-dial) and go
        # straight to Temporal's activity retry instead. Either way, once Temporal
        # retries the activity the failure is transient and self-recovering, so
        # don't surface it as tracked exception noise.
        return {
            "UNEXPECTED_EOF_WHILE_READING",
            "EOF occurred in violation of protocol",
            "Connection reset by peer",
            "Connection aborted",
            "received HTTP status 429",
            # No X-ClickHouse-Exception-Code header means ClickHouse itself never raised
            # this — a proxy/load balancer in front of it failed instead (see
            # clickhouse.py's NOT_A_CLICKHOUSE_HTTP_RESPONSE and the 400/404 entries
            # above for the same reasoning applied to deterministic bare statuses).
            "received HTTP status 500",
            "received HTTP status 502",
            "received HTTP status 503",
            "received HTTP status 504",
            # Cloudflare's bare HTTP 530 "Argo Tunnel error" (see _CLOUDFLARE_TUNNEL_DOWN) — the
            # Cloudflare Tunnel in front of the host dropped its connection to the origin.
            # cloudflared reconnects on its own, often within seconds, so this gets the same
            # treatment as the bare 5xx gateway responses above rather than disabling the sync.
            "error code: 1033",
            # urllib3 raises this when the source drops the connection mid-transfer while
            # `get_rows` is iterating `query_arrow_stream` — the byte count varies, but the
            # "Connection broken: IncompleteRead" wording is stable. Unlike the connect-time
            # drops above, this happens after the client is already constructed, so
            # `_get_client`'s in-process retry never sees it; Temporal's activity retry
            # reopens a fresh tunnel + client and resumes from the last committed cursor.
            "Connection broken: IncompleteRead",
            # The same drop landing between chunks of the chunked response.
            "Response ended prematurely",
            # pyarrow raises this `OSError` from its own IPC framing (not urllib3) when the
            # connection carrying `query_arrow_stream` closes mid-message: the Arrow message
            # header already promised a body length, and the stream delivered fewer bytes
            # than that before ending. Same mid-transfer connection drop as
            # "Connection broken: IncompleteRead" above, just detected one layer up, in
            # pyarrow's message reader instead of urllib3. The byte counts vary; the
            # "bytes for message body, got" wording is stable.
            "bytes for message body, got",
            # pyarrow raises this `OSError` from the same IPC framing layer when the connection
            # drops before it can even verify the first message's flatbuffer header — an earlier
            # point in the same read than the body-length mismatch above, but the same mid-transfer
            # connection drop. The wording is stable and carries no volatile details.
            "Invalid flatbuffers message.",
            # requests/urllib3 raises this when the server accepts the connection but never
            # answers within our timeout — typically ClickHouse Cloud still cold-resuming an
            # idle service past our `METADATA_QUERY_TIMEOUT_SECONDS` allowance. Not in
            # `_TRANSIENT_CONNECT_DROP_SUBSTRINGS`, so `_get_client` doesn't retry it in-process
            # (a slow-to-wake service needs real wall-clock time, not an immediate re-dial);
            # Temporal's activity retry provides that backoff and reopens a fresh connection.
            "Read timed out",
            # The source server rejected the client-construction probe because it was already
            # at its concurrent-query limit (Code: 202, TOO_MANY_SIMULTANEOUS_QUERIES).
            # `_get_client` already backs off and retries this in-process like a 429; this
            # entry covers the case where the server stays saturated past all in-process
            # attempts, so Temporal's own retry — with a fresh backoff budget — isn't noise.
            "TOO_MANY_SIMULTANEOUS_QUERIES",
            # QUOTA_EXCEEDED (code 201) — the connecting user has a server-side quota (e.g. a
            # rolling-hour execution_time budget) and this sync pushed it over. Unlike the
            # Code: 241/243/396 capacity limits above, a quota clears on its own once its interval
            # ends (the message names exactly when), so it must not disable the schema — that
            # would leave every table on this source off until a person notices and re-enables
            # each one, well after the cause already cleared. Temporal's own retry budget is far
            # shorter than a typical quota window, so the schema staying enabled for its next
            # scheduled run — after the window has had more time to close — is what actually
            # recovers this. We match the error-code name, which a quota-enforcing proxy in front
            # of ClickHouse (not just ClickHouse itself) could also raise, rather than "Code: 201".
            "QUOTA_EXCEEDED",
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        return {
            # Shown on `latest_error` once a run's retries run out while the quota is still active.
            # The schema itself stays enabled (see `get_retryable_errors`), so this only replaces
            # the raw driver text with something a customer can act on.
            "QUOTA_EXCEEDED": "Your ClickHouse user has exceeded a query quota configured on the server (for example an hourly execution-time limit). This will retry automatically once the quota's interval resets. If it keeps happening, ask your ClickHouse administrator to raise the quota for this user.",
        }

    @contextmanager
    def direct_query_client(
        self,
        config: ClickHouseSourceConfig,
        team_id: int,
        *,
        query_timeout: int,
        settings: dict[str, Any] | None = None,
    ) -> Iterator["ClickHouseClient"]:
        """Open a client against the source's ClickHouse for a single direct (HogQL) query.

        Opens the SSH tunnel (if any) for the life of the query and yields a clickhouse-connect
        client, closing both on exit. Client construction is an internal detail, so it stays in
        the product — the direct-SQL adapter drives the query through this method rather than
        importing the client factory.
        """
        with self.with_ssh_tunnel(config, team_id) as (host, port):
            client = _get_client(
                host=host,
                port=port,
                database=config.database,
                user=config.user,
                password=config.password,
                secure=config.secure,
                verify=config.verify,
                query_timeout=query_timeout,
                settings=settings,
                bypass_env_proxy=self._bypass_env_proxy(config, team_id),
                server_hostname=config.host,
            )
            try:
                yield client
            finally:
                client.close()

    def get_schemas(
        self,
        config: ClickHouseSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        schemas: list[SourceSchema] = []

        bypass_env_proxy = self._bypass_env_proxy(config, team_id)

        with self.with_ssh_tunnel(config, team_id) as (host, port):
            db_schemas = get_clickhouse_schemas(
                host=host,
                port=port,
                database=config.database,
                user=config.user,
                password=config.password,
                secure=config.secure,
                verify=config.verify,
                names=names,
                bypass_env_proxy=bypass_env_proxy,
                server_hostname=config.host,
            )

            row_counts: dict[str, int] = {}
            if with_counts:
                row_counts = get_clickhouse_row_count(
                    host=host,
                    port=port,
                    database=config.database,
                    user=config.user,
                    password=config.password,
                    secure=config.secure,
                    verify=config.verify,
                    names=names,
                    bypass_env_proxy=bypass_env_proxy,
                    server_hostname=config.host,
                )

            detected_pks = get_clickhouse_primary_keys_for_schemas(
                host=host,
                port=port,
                database=config.database,
                user=config.user,
                password=config.password,
                secure=config.secure,
                verify=config.verify,
                table_names=list(db_schemas.keys()),
                bypass_env_proxy=bypass_env_proxy,
                server_hostname=config.host,
            )

        for table_name, columns in db_schemas.items():
            incremental_field_tuples = filter_clickhouse_incremental_fields(columns)
            # In ClickHouse the table's ORDER BY (sorting key) is the only access
            # structure that accelerates `WHERE col >= …`; its leading column is
            # the first entry returned by the PK helper (which queries
            # is_in_sorting_key ORDER BY position).
            sort_key = detected_pks.get(table_name)
            leading_sort_key = sort_key[0] if sort_key else None
            incremental_fields: list[IncrementalField] = rank_incremental_fields(
                [
                    {
                        "label": field_name,
                        "type": field_type,
                        "field": field_name,
                        "field_type": field_type,
                        "nullable": nullable,
                        "is_indexed": field_name == leading_sort_key,
                    }
                    for field_name, field_type, nullable in incremental_field_tuples
                ]
            )

            schemas.append(
                SourceSchema(
                    name=table_name,
                    supports_incremental=len(incremental_fields) > 0,
                    supports_append=len(incremental_fields) > 0,
                    incremental_fields=incremental_fields,
                    row_count=row_counts.get(table_name),
                    columns=columns,
                    detected_primary_keys=detected_pks.get(table_name),
                )
            )

        return schemas

    def validate_credentials(
        self,
        config: ClickHouseSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        is_ssh_valid, ssh_valid_errors = self.ssh_tunnel_is_valid(config, team_id)
        if not is_ssh_valid:
            return is_ssh_valid, ssh_valid_errors

        if "://" in config.host:
            return False, _HOST_IS_URL_ERROR

        valid_host, host_errors = self.is_database_host_valid(
            config.host, team_id, using_ssh_tunnel=config.ssh_tunnel.enabled if config.ssh_tunnel else False
        )
        if not valid_host:
            return valid_host, host_errors

        try:
            self.get_schemas(config, team_id, names=[schema_name] if schema_name else None, api_version=api_version)
        except (HostNotAllowedError, TemporaryHostResolutionError) as e:
            # The host policy refused the host, or its lookup never answered. Both carry their own
            # user-facing wording and neither is a PostHog defect, so they are not captured.
            return False, str(e)
        except BaseSSHTunnelForwarderError as e:
            if isinstance(e, SSHGatewayClosedBeforeBannerError):
                return False, SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE
            if _SSH_GATEWAY_SESSION_ERROR in (e.value or ""):
                return False, _SSH_GATEWAY_UNREACHABLE_ERROR
            # Other sshtunnel messages are written for a traceback reader and can carry the host it dialed.
            capture_exception(e)
            return False, _SSH_TUNNEL_GENERIC_ERROR
        except ClickHouseConnectionError as e:
            message = self._translate_error(str(e))
            return False, message or GENERIC_CONNECTION_ERROR
        except (DatabaseError, OperationalError, ClickHouseError) as e:
            message = self._translate_error(str(e))
            if message is None:
                capture_exception(e)
                return False, GENERIC_CONNECTION_ERROR
            return False, message
        except Exception as e:
            capture_exception(e)
            return False, GENERIC_CONNECTION_ERROR

        return True, None

    @staticmethod
    def _translate_error(error_msg: str) -> str | None:
        lowered = error_msg.lower()
        for key, value in ClickHouseErrors.items():
            if key in lowered:
                return value
        return None

    def get_connection_metadata(
        self, config: ClickHouseSourceConfig, team_id: int, require_ssl: bool = False
    ) -> dict[str, object]:
        # `require_ssl` keeps signature parity with Postgres/MySQL; ClickHouse TLS is governed by
        # `config.secure`.
        with self.with_ssh_tunnel(config, team_id) as (host, port):
            return get_clickhouse_connection_metadata(
                host=host,
                port=port,
                database=config.database,
                user=config.user,
                password=config.password,
                secure=config.secure,
                verify=config.verify,
                bypass_env_proxy=self._bypass_env_proxy(config, team_id),
                server_hostname=config.host,
            )

    def source_for_pipeline(self, config: ClickHouseSourceConfig, inputs: SourceInputs) -> SourceResponse:
        from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema

        ssh_tunnel = self.make_ssh_tunnel_func(config, inputs.team_id)

        schema = ExternalDataSchema.objects.select_related("source").get(id=inputs.schema_id)

        return clickhouse_source(
            tunnel=ssh_tunnel,
            user=config.user,
            password=config.password,
            database=config.database,
            secure=config.secure,
            verify=config.verify,
            table_names=[inputs.schema_name],
            should_use_incremental_field=inputs.should_use_incremental_field,
            logger=inputs.logger,
            incremental_field=inputs.incremental_field,
            incremental_field_type=inputs.incremental_field_type,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
            chunk_size_override=schema.chunk_size_override,
            row_filters=inputs.row_filters,
            enabled_columns=inputs.enabled_columns,
            stored_primary_keys=inputs.primary_keys,
            bypass_env_proxy=self._bypass_env_proxy(config, inputs.team_id),
            server_hostname=config.host,
            sync_type=inputs.sync_type,
        )

    def reconcile_schema_metadata(
        self,
        source: "ExternalDataSource",
        source_schemas: list[SourceSchema],
        team_id: int,
    ) -> list[str]:
        """Persist per-schema column metadata so row filters validate and the
        column picker populates. ClickHouse isn't a `SQLSource`, but the
        reconcile step is driver-agnostic, so we reuse the shared helper."""
        return reconcile_source_schema_metadata(source, source_schemas, team_id)
