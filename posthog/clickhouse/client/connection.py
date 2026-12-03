import os
import json
import time
import base64
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import field
from datetime import date, timedelta
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

from django.conf import settings

from clickhouse_driver import Client as SyncClient
from clickhouse_driver.columns.datecolumn import DateColumn
from clickhouse_driver.columns.tuplecolumn import TupleColumn
from clickhouse_pool import ChPool
from prometheus_client import Counter, Gauge
from urllib3.util import Retry

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from clickhouse_connect.driver.external import ExternalData
    from clickhouse_connect.driver.httpclient import HttpClient

from posthog.clickhouse.client.deferred_setup import clickhouse_test_setup
from posthog.clickhouse.workload import Workload
from posthog.settings import data_stores
from posthog.utils import patchable

# max_query_size sizes the buffer that parses the query text, so it cannot be raised inside a query. Every property
# read on the native-JSON events table expands to a few hundred bytes of SQL, so a query that reads many properties
# (the bot-traffic classifier is ~2 MB) needs more room than the 1 MB default.
MAX_QUERY_SIZE_BYTES = 8 * 1024 * 1024


_EPOCH = date(1970, 1, 1)

OUT_OF_RANGE_DATES_DECODED_COUNTER = Counter(
    "posthog_clickhouse_out_of_range_dates_decoded",
    "Date and Date32 values decoded from a day outside the driver's 1900-2299 lookup table.",
)
OUT_OF_RANGE_DISTINCT_DAYS_GAUGE = Gauge(
    "posthog_clickhouse_out_of_range_distinct_days",
    "Distinct out-of-range days this process has decoded, up to the tracking cap.",
    multiprocess_mode="livemax",
)
# Bounds the tracking set. A gauge at the cap means a process saw at least this many distinct days.
_DISTINCT_DAYS_TRACKING_CAP = 10_000


class _DateLookup(dict[int, date]):
    # Computes days outside the prefilled range without storing them. The table is shared by every query in the
    # process, so a cache here would grow with whatever dates any team's data holds.
    def __init__(self, prefilled: dict[int, date]) -> None:
        super().__init__(prefilled)
        self._seen_days: set[int] = set()

    def __missing__(self, day: int) -> date:
        OUT_OF_RANGE_DATES_DECODED_COUNTER.inc()
        if day not in self._seen_days and len(self._seen_days) < _DISTINCT_DAYS_TRACKING_CAP:
            self._seen_days.add(day)
            OUT_OF_RANGE_DISTINCT_DAYS_GAUGE.set(len(self._seen_days))
        return _EPOCH + timedelta(days=day)


# clickhouse_driver decodes Date and Date32 through a lookup table that covers 1900-2299 and raises KeyError for any
# other day. ClickHouse 26.9 returns days outside that range from Parquet reads and casts.
DateColumn.date_lut = _DateLookup(DateColumn.date_lut)


_read_tuple_rows = TupleColumn.read_data


def _read_tuple_data_with_nulls_map(self: TupleColumn, n_items: int, buf: Any) -> Any:
    nulls_map = self._read_nulls_map(n_items, buf) if self.nullable else None
    return self._read_data(n_items, buf, nulls_map=nulls_map)


TupleColumn.read_items = _read_tuple_rows
TupleColumn.read_data = _read_tuple_data_with_nulls_map


class NodeRole(StrEnum):
    # Roles of nodes for a particular NodeType. These are meant to
    # match the CH macro hostClusterRole
    ALL = "all"
    DATA = "data"
    # The ingestion-events nodes. They consume clickhouse_events_json and write into the events
    # cluster, so Kafka tables and MVs for that topic target this role.
    INGESTION_EVENTS = "ingestion_events"
    # The events cluster's storage shards (sharded_events_json). This is a separate set of nodes
    # from INGESTION_EVENTS, so a migration for ingestion objects must not target EVENTS.
    EVENTS = "events"
    INGESTION_SMALL = "ingestion_small"
    INGESTION_MEDIUM = "ingestion_medium"
    ENDPOINTS = "endpoints"
    LOGS = "logs"

    # Below nodes are part of separate clusters.
    INGESTION_APM = "ingestion_apm"
    AI_EVENTS = "ai_events"
    AUX = "aux"
    BATCH_EXPORTS = "batch_exports"
    FLAGS = "flags"
    INGESTION_METRICS = "ingestion_metrics"
    METRICS = "metrics"
    OPS = "ops"
    SESSIONS = "sessions"


# Roles that host replicated MergeTree data; valid ALTER TABLE targets.
# LOGS hosts replicated tables too (metric_series1/metric_samples1 via migration
# 0283); non-sharded ALTERs on it run via any_host_by_roles like the satellites.
DATA_NODE_ROLES: frozenset[NodeRole] = frozenset(
    {
        NodeRole.DATA,
        NodeRole.AI_EVENTS,
        NodeRole.AUX,
        NodeRole.BATCH_EXPORTS,
        NodeRole.FLAGS,
        NodeRole.LOGS,
        NodeRole.METRICS,
        NodeRole.OPS,
        NodeRole.SESSIONS,
    }
)
# Single-shard data clusters: ALTER runs on one host, replication propagates.
SINGLE_SHARD_DATA_NODE_ROLES: frozenset[NodeRole] = frozenset(
    {
        NodeRole.AI_EVENTS,
        NodeRole.AUX,
        NodeRole.BATCH_EXPORTS,
        NodeRole.FLAGS,
        NodeRole.METRICS,
        NodeRole.OPS,
        NodeRole.SESSIONS,
    }
)


def default_workload_from_settings() -> Workload:
    workload = Workload(settings.CLICKHOUSE_DEFAULT_WORKLOAD)
    if workload not in (Workload.ONLINE, Workload.OFFLINE):
        raise ValueError(f"CLICKHOUSE_DEFAULT_WORKLOAD must be ONLINE or OFFLINE, got {workload}")
    return workload


_default_workload = default_workload_from_settings()


class ClickHouseUser(StrEnum):
    # Default, not annotated queries goes here.
    # Avoid using for new queries. We are progressively constraining the resources for this user.
    # Only resort to using during experimentation and development.
    # Once you're past that, create a dedicated user for your product/use-case and use that instead.
    DEFAULT = "default"
    # All /api/ requests called programmatically
    API = "api"
    # All /api/ requests coming from our app
    APP = "app"
    BATCH_EXPORT = "batch_export"
    COHORTS = "cohorts"
    CACHE_WARMUP = "cache_warmup"
    # Whenever the HogQL needs to query CH to get some metadata
    HOGQL = "hogql"  # deprecated, use META
    META = "meta"
    MESSAGING = "messaging"  # a.k.a. behavioral cohorts
    MAX_AI = "max_ai"  # llm/a
    LLM_ANALYTICS = "llm_analytics"  # background AI observability workflows; interactive requests use APP
    # Notebook frame materializations (Temporal worker streaming to the object store)
    NOTEBOOKS = "notebooks"
    ERROR_TRACKING = "error_tracking"
    EXPERIMENTS = "experiments"  # experiment metric recalculation workers; API reads use APP
    SIGNALS = "signals"
    ENDPOINTS = "endpoints"
    BILLING = "billing"
    BUSINESS_KNOWLEDGE = "business_knowledge"
    REPLAY_VISION = "replay_vision"
    WEB_ANALYTICS = "web_analytics"
    DELETION_EXECUTOR = "deletion_executor"
    # The alerts platform's parallel evaluation has one user per source. A source's checks then
    # never take from the concurrency budget of the user that its production alerting queries as.
    ALERTS_PLATFORM_INSIGHT = "alerts_platform_insight"
    # Exists on the logs cluster only. Pass it with Workload.LOGS, never as a query tag.
    ALERTS_PLATFORM_LOGS = "alerts_platform_logs"
    # Exists on the logs cluster only. Pass it with Workload.LOGS, never as a query tag.
    ALERTS_PLATFORM_TRACES = "alerts_platform_traces"
    # Exists on the logs cluster only. Snuffle connects as it for the platform's PromQL queries.
    ALERTS_PLATFORM_METRICS = "alerts_platform_metrics"
    # Exists on the logs and metrics clusters only. PostHog's Snuffle proxy sends PromQL and LogQL
    # requests as this user when the caller names none, so they keep their own concurrency budget.
    SNUFFLE = "snuffle"
    # The platform's own bookkeeping, shared by every source: its check history and the default
    # user of its evaluation worker. A source's checks keep their own user, so a new source never
    # takes from another source's budget.
    ALERTS_PLATFORM = "alerts_platform"

    # Part breaker - used by Dagster part breaking jobs
    PART_BREAKER = "part_breaker"
    # Dev Operations - do not normally use
    OPS = "ops"
    # Only for migrations - do not normally use
    MIGRATIONS = "migrations"
    # Low-privilege reader baked into dictionary SOURCE blocks, decoupling
    # dictionary credentials from the default user.
    DICT_READER = "dict_reader"
    # Static reader that Dagster embeds in dictionary SOURCE blocks. ClickHouse stores the
    # SOURCE password, so this user cannot use the rotating token.
    DAGSTER_DICT_READER = "dagster_dict_reader"


EXPIRED_TOKEN_PASSWORD_FALLBACK_COUNTER = Counter(
    "posthog_clickhouse_expired_token_password_fallback",
    "Times a ClickHouse user with a static password used it because its token file had expired.",
    labelnames=["user"],
)

_TOKEN_EXPIRY_LEEWAY_SECONDS = 10


def _token_expiry(token: str) -> float | None:
    """Return the exp claim of a JWT, or None when it cannot be read.

    The token is a projected ServiceAccount JWT. Decode the exp without verifying the signature. The
    ch-podauth bridge still validates the token, so this only decides whether the token is worth sending.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        padding = "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + padding))
        if not isinstance(claims, dict):
            return None
        exp = claims.get("exp")
        return float(exp) if isinstance(exp, int | float) and not isinstance(exp, bool) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _token_is_expired(token: str) -> bool:
    exp = _token_expiry(token)
    return exp is not None and time.time() >= exp - _TOKEN_EXPIRY_LEEWAY_SECONDS


@frozen
class ClickHouseCredentials:
    user: str
    password: str = field(repr=False)
    # Path to a file holding the live password. When set, read_password re-reads it on each call,
    # so a rotated short-lived token reaches ClickHouse without rebuilding the pool.
    password_file: str | None = None
    require_password: bool = False

    def read_password(self) -> str:
        path = self.password_file
        if path:
            try:
                token = Path(path).read_text().strip()
            except OSError:
                logging.warning("clickhouse: %s is not readable, using the static fallback", path)
                return self._validated_password(self.password)
            if token:
                # The kubelet stops refreshing a terminating pod's token, so a long drain can present
                # an expired token the bridge rejects. The static password recovers it when the user keeps one.
                if self.password and _token_is_expired(token):
                    logging.warning("clickhouse: %s has expired, using the static fallback", path)
                    EXPIRED_TOKEN_PASSWORD_FALLBACK_COUNTER.labels(user=self.user).inc()
                    return self._validated_password(self.password)
                return token
            logging.warning("clickhouse: %s is empty, using the static fallback", path)
        return self._validated_password(self.password)

    def _validated_password(self, password: str) -> str:
        if self.require_password and not password:
            raise RuntimeError(f"ClickHouse credentials for {self.user} have no usable password.")
        return password


__user_dict: Mapping[ClickHouseUser, ClickHouseCredentials] | None = None


def init_clickhouse_users() -> Mapping[ClickHouseUser, ClickHouseCredentials]:
    user_dict = {
        ClickHouseUser.DEFAULT: ClickHouseCredentials(
            user=data_stores.CLICKHOUSE_USER,
            password=data_stores.CLICKHOUSE_PASSWORD,
            password_file=data_stores.CLICKHOUSE_PASSWORD_FILE,
        ),
    }
    for u in ClickHouseUser:
        user = os.getenv(f"CLICKHOUSE_{u.name.upper()}_USER")
        password = os.getenv(f"CLICKHOUSE_{u.name.upper()}_PASSWORD")
        password_file = os.getenv(f"CLICKHOUSE_{u.name.upper()}_PASSWORD_FILE")
        if (
            u == ClickHouseUser.SIGNALS
            and (data_stores.DEBUG or data_stores.TEST)
            and not any((user, password, password_file))
        ):
            user, password = "signals", "signalspass"
        secret = password or password_file
        if user and secret:
            user_dict[u] = ClickHouseCredentials(
                user=user,
                password=password or "",
                password_file=password_file,
                require_password=u in (ClickHouseUser.DELETION_EXECUTOR, ClickHouseUser.SIGNALS),
            )
        elif bool(user) != bool(secret):
            logging.warning(f"only one of clickhouse user/password provided, check your config")
    user_names = ",".join([x.name for x in user_dict.keys()])
    logging.warning(f"initialized clickhouse users: {user_names}")
    return user_dict


def _registered_users() -> Mapping[ClickHouseUser, ClickHouseCredentials]:
    global __user_dict
    if not __user_dict:
        __user_dict = init_clickhouse_users()
    return __user_dict


def get_clickhouse_creds(user: ClickHouseUser) -> ClickHouseCredentials:
    """
    Retrieve ClickHouse credentials for the specified user.

    This function retrieves the credentials associated with a given ClickHouse
    user. Most missing dedicated users fall back to the ClickHouseUser.DEFAULT
    credentials, which belong to the pod's CLICKHOUSE_USER.
    Business Knowledge and Signals fail closed so a deployment cannot silently
    bypass their isolated query limits.

    The user and a password or token file must be properly passed as ENVs:
        CLICKHOUSE_<USER_NAME>_USER
        CLICKHOUSE_<USER_NAME>_PASSWORD or CLICKHOUSE_<USER_NAME>_PASSWORD_FILE

    Args:
        user (ClickHouseUser): The user whose ClickHouse credentials need
                               to be retrieved.
    """
    users = _registered_users()
    if creds := users.get(user):
        return creds
    if user == ClickHouseUser.BUSINESS_KNOWLEDGE:
        raise RuntimeError(
            "Business Knowledge ClickHouse credentials are missing; set "
            "CLICKHOUSE_BUSINESS_KNOWLEDGE_USER and CLICKHOUSE_BUSINESS_KNOWLEDGE_PASSWORD"
        )
    if user == ClickHouseUser.SIGNALS:
        raise RuntimeError(
            "Signals ClickHouse credentials are missing; set CLICKHOUSE_SIGNALS_USER and "
            "CLICKHOUSE_SIGNALS_PASSWORD or CLICKHOUSE_SIGNALS_PASSWORD_FILE"
        )
    if user == ClickHouseUser.DELETION_EXECUTOR:
        raise RuntimeError(
            "Data deletion request executor ClickHouse credentials are missing; set "
            "CLICKHOUSE_DELETION_EXECUTOR_USER and "
            "CLICKHOUSE_DELETION_EXECUTOR_PASSWORD or "
            "CLICKHOUSE_DELETION_EXECUTOR_PASSWORD_FILE"
        )
    return users[ClickHouseUser.DEFAULT]


@frozen
class QuerySummary:
    """What one ClickHouse query read."""

    rows: int = 0
    elapsed_ns: int = 0


class ClickHouseClient(SyncClient):
    """Keeps the progress of a query the server stopped.

    The driver forgets its last query when it reconnects after an error, but a stopped query has
    already read rows, and the query scan reports them. The record is kept here until read once.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Set before the base constructor, which calls reset_last_query.
        self.last_query_before_reset: Any = None
        super().__init__(*args, **kwargs)

    def reset_last_query(self) -> None:
        last_query = getattr(self, "last_query", None)
        # A second disconnect must not drop what the first one stashed.
        if last_query is not None:
            self.last_query_before_reset = last_query
        super().reset_last_query()

    def take_last_query_before_reset(self) -> Any:
        """Return the stashed query info and forget it, so one execution is never counted twice."""
        stashed = self.last_query_before_reset
        self.last_query_before_reset = None
        return stashed


def _to_http_external_data(external_tables: list[Mapping[str, Any]] | None) -> "ExternalData | None":
    """Convert clickhouse_driver `external_tables` (name, structure, row dicts) to clickhouse_connect's
    `ExternalData`, so a query that reads an external table works on the HTTP client too."""
    if not external_tables:
        return None

    from clickhouse_connect.driver.external import ExternalData  # noqa: PLC0415

    external_data = ExternalData()
    for table in external_tables:
        rows = "".join(json.dumps(row, default=str) + "\n" for row in table["data"])
        external_data.add_file(
            file_name=table["name"],
            data=rows.encode(),
            fmt="JSONEachRow",
            structure=[f"{column} {column_type}" for column, column_type in table["structure"]],
        )
    return external_data


class ClickHouseInsertReceiptError(ConnectionError):
    pass


class _NoInsertReplay(Retry):
    def increment(self, *args: object, error: BaseException | None = None, **kwargs: object) -> NoReturn:
        # A lost response can follow a committed write, even on a connection reset.
        raise ClickHouseInsertReceiptError("ClickHouse insert did not return a response") from error


class ProxyClient:
    def __init__(self, client: "HttpClient"):
        self._client = client
        # The HTTP client has no last_query, so it reports what it read here instead.
        self.last_query_summary: QuerySummary | None = None

    def execute(
        self,
        query,
        params=None,
        with_column_types=False,
        external_tables=None,
        query_id=None,
        settings=None,
        types_check=False,
        columnar=False,
        return_insert_count: bool = False,
    ):
        self.last_query_summary = None
        if query_id:
            if settings is None:
                settings = {}
            settings["query_id"] = query_id
        if return_insert_count:
            return self._execute_counted_insert(query, params, settings, external_tables)
        result = self._client.query(
            query=query,
            parameters=params,
            settings=settings,
            column_oriented=columnar,
            external_data=_to_http_external_data(external_tables),
        )
        self.last_query_summary = QuerySummary(
            rows=int(result.summary.get("read_rows", 0)),
            elapsed_ns=int(result.summary.get("elapsed_ns", 0)),
        )

        # we must play with result summary here
        written_rows = int(result.summary.get("written_rows", 0))
        if written_rows > 0:
            return written_rows
        if with_column_types:
            column_types_driver_format = [(a, b.name) for (a, b) in zip(result.column_names, result.column_types)]
            return result.result_set, column_types_driver_format
        return result.result_set

    def _execute_counted_insert(
        self,
        query: str,
        params: dict[str, object] | Sequence[object] | None,
        settings: Mapping[str, object] | None,
        external_tables: list[Mapping[str, Any]] | None,
    ) -> int:
        from clickhouse_connect.driver.exceptions import OperationalError as HttpOperationalError  # noqa: PLC0415
        from clickhouse_connect.driver.summary import QuerySummary as HttpQuerySummary  # noqa: PLC0415

        from posthog.errors import wrap_clickhouse_query_error  # noqa: PLC0415

        retries = self._client.http_retries
        # The HTTP client passes this to urllib3, which accepts either an integer or a Retry policy.
        self._client.http_retries = cast(int, _NoInsertReplay(total=0))
        try:
            result = self._client.command(
                query,
                parameters=params,
                settings={**(settings or {}), "wait_end_of_query": 1},
                external_data=_to_http_external_data(external_tables),
            )
        except HttpOperationalError as error:
            server_error = wrap_clickhouse_query_error(error)
            if server_error is not error:
                raise
            raise ClickHouseInsertReceiptError("ClickHouse insert did not return a response") from error
        finally:
            self._client.http_retries = retries
        if not isinstance(result, HttpQuerySummary) or "written_rows" not in result.summary:
            raise ClickHouseInsertReceiptError("ClickHouse did not report the number of rows written")
        self.last_query_summary = QuerySummary(
            rows=int(result.summary.get("read_rows", 0)),
            elapsed_ns=int(result.summary.get("elapsed_ns", 0)),
        )
        return result.written_rows

    # Implement methods for session managment: https://peps.python.org/pep-0343/ so ProxyClient can be used in all places a clickhouse_driver.Client is.
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@cache
def _clickhouse_http_pool_mgr():
    # clickhouse_connect probes pandas/numpy availability when imported, dragging pandas and
    # pyarrow (~400ms) onto the path of whoever imports it — and this module loads at
    # django.setup(). Only the HTTP client paths need it, so build the pool manager on demand.
    from clickhouse_connect.driver import httputil  # noqa: PLC0415

    return httputil.get_pool_manager(
        maxsize=settings.CLICKHOUSE_CONN_POOL_MAX,  # max number of open connection per pool
        block=True,  # makes the maxsize limit per pool, keeps connections
        num_pools=12,  # number of pools
        ca_cert=settings.CLICKHOUSE_CA,
        verify=settings.QUERYSERVICE_VERIFY,
    )


@contextmanager
def get_http_client(**overrides):
    from clickhouse_connect import get_client  # noqa: PLC0415

    clickhouse_test_setup.run()
    kwargs = {
        "host": settings.CLICKHOUSE_HOST,
        "database": settings.CLICKHOUSE_DATABASE,
        "secure": settings.CLICKHOUSE_SECURE,
        "user": settings.CLICKHOUSE_USER,  # kwargs have user not username
        "password": settings.CLICKHOUSE_PASSWORD,
        "settings": {"mutations_sync": "1"} if settings.TEST else {},
        # Without this, OPTIMIZE table and other queries will regularly run into timeouts
        "send_receive_timeout": 30 if settings.TEST else 999_999_999,
        "autogenerate_session_id": True,
        # beware, this makes each query to run in a separate session - no temporary tables will work
        "pool_mgr": _clickhouse_http_pool_mgr(),
        **overrides,
    }
    yield ProxyClient(cast("HttpClient", get_client(**kwargs)))


# Named users that exist on the logs cluster. Every other named user exists on the main cluster
# only, and sync_execute assigns some of them (APP, API) from tags without checking the workload.
# ALERTS_PLATFORM_INSIGHT exists on both, because an insight can read logs, spans or metrics.
LOGS_CLUSTER_USERS: frozenset[ClickHouseUser] = frozenset(
    {
        ClickHouseUser.ALERTS_PLATFORM_INSIGHT,
        ClickHouseUser.ALERTS_PLATFORM_LOGS,
        ClickHouseUser.ALERTS_PLATFORM_METRICS,
        ClickHouseUser.ALERTS_PLATFORM_TRACES,
        ClickHouseUser.SNUFFLE,
    }
)
# Named users that exist on the metrics cluster. Keep this a subset of LOGS_CLUSTER_USERS: the metrics
# host falls back to the logs host, so a user listed here must also work there.
# ALERTS_PLATFORM_INSIGHT is here because an insight alert on metrics must keep its own concurrency budget.
METRICS_CLUSTER_USERS: frozenset[ClickHouseUser] = frozenset(
    {ClickHouseUser.ALERTS_PLATFORM_INSIGHT, ClickHouseUser.ALERTS_PLATFORM_METRICS, ClickHouseUser.SNUFFLE}
)

_PINNED_CLUSTER_USERS: Mapping[Workload, frozenset[ClickHouseUser]] = {
    Workload.LOGS: LOGS_CLUSTER_USERS,
    Workload.METRICS: METRICS_CLUSTER_USERS,
}


def connection_creds(workload: Workload, ch_user: ClickHouseUser) -> ClickHouseCredentials | None:
    """The credentials a connection authenticates with, or None when it uses the pinned cluster's own user.

    A logs or metrics connection uses a named user only when the user exists on that cluster and is
    registered. get_clickhouse_creds falls back to the default user, whose credentials belong to
    the main cluster.
    """
    cluster_users = _PINNED_CLUSTER_USERS.get(workload)
    if cluster_users is None:
        return get_clickhouse_creds(ch_user)
    if ch_user not in cluster_users:
        return None
    return _registered_users().get(ch_user)


def _pinned_cluster_kwargs(workload: Workload) -> dict[str, Any] | None:
    if workload == Workload.LOGS:
        return {
            "host": settings.CLICKHOUSE_LOGS_CLUSTER_HOST,
            "port": settings.CLICKHOUSE_LOGS_CLUSTER_PORT,
            "database": settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE,
            "secure": settings.CLICKHOUSE_LOGS_CLUSTER_SECURE,
            "user": settings.CLICKHOUSE_LOGS_CLUSTER_USER,
            "password": settings.CLICKHOUSE_LOGS_CLUSTER_PASSWORD,
        }
    if workload == Workload.METRICS:
        return {
            "host": settings.CLICKHOUSE_METRICS_CLUSTER_HOST,
            "port": settings.CLICKHOUSE_METRICS_CLUSTER_PORT,
            "database": settings.CLICKHOUSE_METRICS_CLUSTER_DATABASE,
            "secure": settings.CLICKHOUSE_METRICS_CLUSTER_SECURE,
            "user": settings.CLICKHOUSE_METRICS_CLUSTER_USER,
            "password": settings.CLICKHOUSE_METRICS_CLUSTER_PASSWORD,
        }
    return None


def _events_cluster_workload(workload: Workload, team_id: int | None) -> Workload | None:
    if team_id is None:
        return None
    if workload == Workload.DEFAULT:
        workload = _default_workload
    configured_hosts = {
        Workload.ONLINE: settings.CLICKHOUSE_EVENTS_ONLINE_HOST,
        Workload.OFFLINE: settings.CLICKHOUSE_EVENTS_OFFLINE_HOST,
    }
    # The schema switch can read Postgres, so a deployment without events hosts never resolves it.
    if not configured_hosts.get(workload):
        return None
    # Deferred: importing it loads the posthog.models package, which imports this module.
    from posthog.models.event.new_events_schema import use_new_events_schema  # noqa: PLC0415

    return workload if use_new_events_schema(team_id) else None


def events_cluster_host(workload: Workload, team_id: int | None) -> str | None:
    """The events cluster host for a project's query, or None to keep the workload's own host.

    The same switch picks the events table, so a project that reads events_json connects to the cluster that
    stores it. A query with no team_id keeps its own host.
    """
    match _events_cluster_workload(workload, team_id):
        case Workload.ONLINE:
            return settings.CLICKHOUSE_EVENTS_ONLINE_HOST
        case Workload.OFFLINE:
            return settings.CLICKHOUSE_EVENTS_OFFLINE_HOST
    return None


def events_cluster_http_url(workload: Workload, team_id: int | None) -> str | None:
    """The HTTP URL of events_cluster_host, for callers that build their own HTTP client."""
    match _events_cluster_workload(workload, team_id):
        case Workload.ONLINE:
            return settings.CLICKHOUSE_EVENTS_ONLINE_HTTP_URL
        case Workload.OFFLINE:
            return settings.CLICKHOUSE_EVENTS_OFFLINE_HTTP_URL
    return None


def query_cluster_name(workload: Workload, team_id: int | None) -> str:
    """The cluster a project's query runs on, for lookups across its nodes such as system.processes or KILL."""
    return settings.CLICKHOUSE_EVENTS_CLUSTER if events_cluster_host(workload, team_id) else settings.CLICKHOUSE_CLUSTER


def get_kwargs_for_client(
    workload: Workload = Workload.DEFAULT,
    team_id=None,
    readonly=False,
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
):
    if (pinned_kwargs := _pinned_cluster_kwargs(workload)) is not None:
        if named := connection_creds(workload, ch_user):
            return {**pinned_kwargs, "user": named.user, "password": named.password}
        return pinned_kwargs

    creds = get_clickhouse_creds(ch_user)
    base_kwargs = {"user": creds.user, "password": creds.password}

    if team_id is not None and str(team_id) in settings.CLICKHOUSE_PER_TEAM_SETTINGS:
        user_settings = settings.CLICKHOUSE_PER_TEAM_SETTINGS[str(team_id)]
        return {**base_kwargs, **user_settings}

    # Note that `readonly` does nothing if the relevant vars are not set!
    if (
        readonly
        and ch_user != ClickHouseUser.SIGNALS
        and settings.READONLY_CLICKHOUSE_USER is not None
        and settings.READONLY_CLICKHOUSE_PASSWORD
    ):
        return {
            "user": settings.READONLY_CLICKHOUSE_USER,
            "password": settings.READONLY_CLICKHOUSE_PASSWORD,
        }

    if events_host := events_cluster_host(workload, team_id):
        return {**base_kwargs, "host": events_host}

    if (
        workload == Workload.OFFLINE or workload == Workload.DEFAULT and _default_workload == Workload.OFFLINE
    ) and settings.CLICKHOUSE_OFFLINE_CLUSTER_HOST is not None:
        return {**base_kwargs, "host": settings.CLICKHOUSE_OFFLINE_CLUSTER_HOST, "verify": False}

    if workload == Workload.ENDPOINTS:
        return {**base_kwargs, "host": settings.CLICKHOUSE_ENDPOINTS_HOST}

    return base_kwargs


def is_file_backed_user(creds: ClickHouseCredentials, user: str | None) -> bool:
    # True when the resolved connection authenticates as a user whose credential comes from a
    # rotating token file. The readonly path resolves to its own static credentials, so it keeps
    # the static password. connection_creds returns None for the logs cluster's own user.
    return bool(creds.password_file) and user == creds.user


def get_http_kwargs(
    workload: Workload = Workload.DEFAULT,
    team_id: int | None = None,
    readonly: bool = False,
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
) -> dict[str, Any]:
    """Build kwargs for the short-lived HTTP client, reading a file-backed credential fresh.

    The HTTP client is rebuilt on every call, so one read here is enough to send a rotated token.
    The native pool path does not use this helper because RefreshingChPool already re-reads the file
    on every checkout, which means a read here would only duplicate it on the hot query path.
    """
    kwargs = get_kwargs_for_client(workload=workload, team_id=team_id, readonly=readonly, ch_user=ch_user)
    creds = connection_creds(workload, ch_user)
    if creds is not None and is_file_backed_user(creds, kwargs.get("user")):
        kwargs["password"] = creds.read_password()
    return kwargs


@patchable
def get_client_from_pool(
    workload: Workload = Workload.DEFAULT,
    team_id=None,
    readonly=False,
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
    send_receive_timeout: int | None = None,
):
    """
    Returns the client for a given workload.

    The connection pool for HTTP is managed by a library. send_receive_timeout bounds each socket read
    and write on either transport; None keeps each transport's default.
    """

    if settings.CLICKHOUSE_USE_HTTP or team_id in settings.CLICKHOUSE_USE_HTTP_PER_TEAM:
        kwargs = get_http_kwargs(workload=workload, team_id=team_id, readonly=readonly, ch_user=ch_user)
        if send_receive_timeout is not None:
            kwargs["send_receive_timeout"] = send_receive_timeout
        return get_http_client(**kwargs)

    return get_pool(
        workload=workload,
        team_id=team_id,
        readonly=readonly,
        ch_user=ch_user,
        send_receive_timeout=send_receive_timeout,
    ).get_client()


def get_pool(
    workload: Workload = Workload.DEFAULT,
    team_id=None,
    readonly=False,
    ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
    send_receive_timeout: int | None = None,
):
    """
    Returns the right connection pool given a workload.

    Note that the same pool should be returned every call.

    send_receive_timeout bounds each socket read and write, which the default pool leaves effectively
    unbounded, so a stalled connection fails instead of holding its thread. It keys a pool of its own.
    """
    kwargs = get_kwargs_for_client(workload=workload, team_id=team_id, readonly=readonly, ch_user=ch_user)
    if send_receive_timeout is not None:
        kwargs["send_receive_timeout"] = send_receive_timeout
    creds = connection_creds(workload, ch_user)
    # A file-backed user reads its credential fresh on every checkout, so the pool is keyed on
    # identity rather than the rotating credential and stamps the credential in RefreshingChPool.pull.
    if creds is not None and is_file_backed_user(creds, kwargs.get("user")):
        kwargs.pop("password", None)
        return make_ch_pool(credential_provider=creds.read_password, **kwargs)
    return make_ch_pool(**kwargs)


def default_client(
    host=settings.CLICKHOUSE_HOST,
    password=None,
    *,
    user: str | None = None,
    database: str = "system",
    send_receive_timeout: int | None = None,
):
    """
    Return a bare bones client for use in places where we are only interested in general ClickHouse state
    DO NOT USE THIS FOR QUERYING DATA

    When the caller passes neither user nor password, the client authenticates as CLICKHOUSE_USER with the
    token from CLICKHOUSE_PASSWORD_FILE, and falls back to the static CLICKHOUSE_PASSWORD the way the pool does.
    The token is read once, so close the client after one short task: a retained client that reconnects
    after the token expires is rejected.
    user and password override these, for example with a dedicated user's resolved file-backed token.
    send_receive_timeout bounds each socket read and write; None keeps the driver default.
    """
    clickhouse_test_setup.run()
    if user is None and password is None:
        user = settings.CLICKHOUSE_USER
        password = ClickHouseCredentials(
            user=user, password=settings.CLICKHOUSE_PASSWORD, password_file=settings.CLICKHOUSE_PASSWORD_FILE
        ).read_password()
    return ClickHouseClient(
        host=host,
        **({"send_receive_timeout": send_receive_timeout} if send_receive_timeout is not None else {}),
        # We set "system" here as we don't necessarily have a "default" database,
        # which is what the clickhouse_driver would use by default. We are
        # assuming that this exists and we have permissions to access it. This
        # feels like a reasonably safe assumption as e.g. we already reference
        # `system.numbers` in multiple places within queries. We also assume
        # access to various other tables e.g. to handle async migrations.
        database=database,
        secure=settings.CLICKHOUSE_SECURE,
        user=settings.CLICKHOUSE_USER if user is None else user,
        password=settings.CLICKHOUSE_PASSWORD if password is None else password,
        ca_certs=settings.CLICKHOUSE_CA,
        verify=settings.CLICKHOUSE_VERIFY,
    )


class ClickHouseChPool(ChPool):
    """A pool of ClickHouseClient. ``ChPool._connect`` hardcodes the driver's client class, so it is
    repeated here with ours."""

    def _connect(self, key: str | None = None) -> ClickHouseClient:
        client = ClickHouseClient(**self.connection_args)
        if key is not None:
            self._used[key] = client
            self._rused[id(client)] = key
        else:
            self._pool.append(client)
        return client

    def pull(self, key: str | None = None) -> SyncClient:
        clickhouse_test_setup.run()
        return super().pull(key)


class RefreshingChPool(ClickHouseChPool):
    """ChPool that stamps the current credential onto every pulled client.

    The pool is keyed on identity rather than the credential, so one pool survives credential
    rotation instead of leaking a new pool per rotation. The stamp lands on the client's next
    (re)connect, since ClickHouse authenticates at connection time, not per query: a warm pooled
    connection keeps its session until it is reopened, and the overlapping token TTL covers that gap.
    """

    def __init__(self, *, credential_provider: Callable[[], str], **kwargs) -> None:
        self._credential_provider = credential_provider
        super().__init__(**kwargs)

    def pull(self, key: str | None = None) -> SyncClient:
        password = self._credential_provider()
        client = super().pull(key)
        client.connection.password = password
        return client


def _make_ch_pool(
    *,
    client_settings: Mapping[str, str] | None = None,
    credential_provider: Callable[[], str] | None = None,
    **overrides,
) -> ChPool:
    kwargs = {
        "host": settings.CLICKHOUSE_HOST,
        "database": settings.CLICKHOUSE_DATABASE,
        "secure": settings.CLICKHOUSE_SECURE,
        "user": settings.CLICKHOUSE_USER,
        "password": settings.CLICKHOUSE_PASSWORD,
        "ca_certs": settings.CLICKHOUSE_CA,
        "verify": settings.CLICKHOUSE_VERIFY,
        "connections_min": settings.CLICKHOUSE_CONN_POOL_MIN,
        "connections_max": settings.CLICKHOUSE_CONN_POOL_MAX,
        "settings": {
            **({"mutations_sync": "1"} if settings.TEST else {}),
            **(client_settings or {}),
        },
        # Without this, OPTIMIZE table and other queries will regularly run into timeouts
        "send_receive_timeout": 30 if settings.TEST else 999_999_999,
        **overrides,
    }

    if credential_provider is not None:
        # kwargs["password"] is only the lazy seed here; RefreshingChPool re-stamps every pulled client.
        return RefreshingChPool(credential_provider=credential_provider, **kwargs)

    return ClickHouseChPool(**kwargs)


make_ch_pool = cache(_make_ch_pool)


def get_default_clickhouse_workload_type():
    global _default_workload
    return _default_workload


@contextmanager
def set_default_clickhouse_workload_type(workload: Workload):
    global _default_workload

    _default_workload = workload


ch_pool = get_pool(workload=Workload.ONLINE)
