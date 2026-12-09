"""The `dashboard-v2` query batch: many panels' queries in one request, each result streamed back as an NDJSON line.

A panel holds its query inline, as a Dash target does, instead of pointing at an insight, so no Insight or
DashboardTile row is read. Every query is planned for the requesting user, so its cache key carries their access
restrictions, and every planned entry is read in one round trip. Hits are written first. Misses then run as `/query`
runs them, a few at a time, and each line is written the moment its query finishes.
"""

import re
import json
import math
import asyncio
import weakref
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from queue import Empty, Queue
from threading import BoundedSemaphore, Condition, Event, Lock, Semaphore, Thread, Timer
from time import monotonic
from typing import Any, Optional
from uuid import UUID, uuid4

from django.db import connections
from django.db.models import Max
from django.utils.timezone import now

import structlog
from pydantic import BaseModel

from posthog.schema import CacheMissResponse, DateRange, HogQLFilters, IntervalType

from posthog.hogql.constants import LimitContext, get_default_limit_for_context, get_max_limit_for_context
from posthog.hogql.database.request_scope import SharedDatabases, sharing_databases
from posthog.hogql.errors import ExposedHogQLError, ResolutionError
from posthog.hogql.filters import resolve_date_range

from posthog.api.services.query import (
    ExecutionMode,
    PlannedQuery,
    plan_query_dict,
    process_query_dict,
    run_planned_query,
)
from posthog.api.utils import is_async_query, is_insight_actors_options_query, is_insight_actors_query
from posthog.api_queries_budget import BudgetSpec
from posthog.clickhouse.cancel import cancel_query_on_cluster
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.dataclasses import frozen
from posthog.errors import ExposedCHQueryError
from posthog.event_usage import report_user_or_team_action
from posthog.exceptions import ClickHouseEstimatedQueryExecutionTimeTooLong, ClickHouseQueryTimeOut
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.dashboard_v2_batch_scope import DASHBOARD_V2_BATCH_ONLY_KINDS, dashboard_v2_batch_scope
from posthog.hogql_queries.hogql_query_runner import HogQLQueryRunner, range_based_freshness
from posthog.models.async_deletion import AsyncDeletion
from posthog.models.instance_setting import get_instance_setting
from posthog.models.team import Team
from posthog.models.team.event_retention import events_retention_months_for_team
from posthog.models.user import User
from posthog.query_cache.results import decoded_size, prefetched_size
from posthog.renderers import SafeJSONRenderer

from products.access_control.backend.facade.user_access_control import UserAccessControl, UserAccessControlError
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.dashboards.backend.facade.contracts import QueryBatchBusy, QueryBatchInput
from products.dashboards.backend.facade.enums import (
    QueryBatchEngine,
    QueryBatchLanguage,
    QueryBatchTargetFormat,
    ResultFormat,
)
from products.dashboards.backend.v2 import observability
from products.dashboards.backend.v2.buckets import (
    BUCKETED_RUNS,
    MAX_STORE_AGE,
    UNBOUNDED_RANGE_END,
    BucketContractError,
    BucketedQuery,
    BucketStore,
    NotBucketable,
    SpanRows,
    assemble,
    check_bucketed,
    maybe_shadow_check,
    provenance,
    raw_provenance,
    store_key,
)
from products.dashboards.backend.v2.cached_tiles import planned_cache_reads
from products.dashboards.backend.v2.frames import frames_for, shape_kind
from products.dashboards.backend.v2.panel_access import resource_for_query_kind
from products.dashboards.backend.v2.telemetry import (
    TelemetryTargetError,
    assert_can_read_logs,
    logql_budget,
    promql_interval,
    run_logql,
)

logger = structlog.get_logger(__name__)

MAX_QUERIES_PER_BATCH = 500
HOGQL_TARGET_ROW_LIMIT = 10_000
WORKERS_PER_BATCH = 4
_NO_SCHEMA_LANGUAGES = frozenset({QueryBatchLanguage.PROMQL, QueryBatchLanguage.LOGQL})
MAX_CONCURRENT_BATCHES = 8
HEARTBEAT_SECONDS = 10.0
MAX_READY_BYTES = 128 * 1024 * 1024
# Every cache hit rendered, kept or not, so oversized entries cannot be read and dropped without end.
MAX_READ_BYTES = 4 * MAX_READY_BYTES
CACHE_READ_CHUNK = 5
MAX_UNREAD_LINES = WORKERS_PER_BATCH
MAX_UNREAD_BYTES = 64 * 1024 * 1024
CANCEL_RETRY_SECONDS = 2.0
CANCEL_WINDOW_SECONDS = 120.0
_batch_slots = BoundedSemaphore(MAX_CONCURRENT_BATCHES)
MAX_BATCHES_PER_ORG = 4
# Below the organization's share, so one member cannot take every running slot their organization has. A board sends
# up to `MAX_STREAMS` batches at once (`queryBatchRunner.ts`), and the queries they run together are still held to
# `MAX_RUN_QUERIES_PER_USER`.
MAX_BATCHES_PER_USER = 3
MAX_OPEN_BATCHES = 16
MAX_OPEN_BATCHES_PER_ORG = 6
# One more than a board's streams, so a second tab is not refused while the first board loads.
MAX_OPEN_BATCHES_PER_USER = 4
OPEN_WAIT_SECONDS = 10.0
MAX_STREAM_SECONDS = 600.0
# A stream that is still reading notices the deadline within a heartbeat and ends with timed-out lines, so only a
# response still open after this long is cut.
STALLED_RESPONSE_GRACE_SECONDS = 2 * HEARTBEAT_SECONDS
# A reader pulls at least a keep-alive line every heartbeat, so a response that has pulled nothing for several
# heartbeats has a client that stopped reading. It ends then rather than at the stream deadline.
MAX_IDLE_SECONDS = 6 * HEARTBEAT_SECONDS
# A result line can be tens of MiB, and a slow client can take longer than the idle deadline to receive one. Lines
# are handed to the server in slices, so a client that is still reading marks progress on each slice.
PULL_SLICE_BYTES = 64 * 1024
_open_slots = BoundedSemaphore(MAX_OPEN_BATCHES)
_org_open: dict[Any, int] = {}
_org_batches: dict[Any, int] = {}
_org_lock = Lock()
# Finalizers only queue a release: one can run during garbage collection while this thread holds `_org_lock`.
_deferred_releases: deque["_OpenSlot"] = deque()


def _shares_full(counts: dict[Any, int], keys: tuple[Any, ...], org_cap: int, user_cap: int) -> bool:
    return any(counts.get(key, 0) >= (user_cap if key[0] == "user" else org_cap) for key in keys)


def _add_shares(counts: dict[Any, int], keys: tuple[Any, ...], delta: int) -> None:
    for key in keys:
        count = counts.get(key, 0) + delta
        if count > 0:
            counts[key] = count
        else:
            counts.pop(key, None)


def _share_keys(org_id: UUID, user_id: int) -> tuple[Any, ...]:
    # Per user as well as per organization: one account can own several organizations.
    return (("org", org_id), ("user", user_id))


def _admit_batch(keys: tuple[Any, ...]) -> bool:
    # A share below the process cap, so one organization's or user's slow readers cannot hold every slot.
    with _org_lock:
        if _shares_full(_org_batches, keys, MAX_BATCHES_PER_ORG, MAX_BATCHES_PER_USER):
            return False
        if not _batch_slots.acquire(blocking=False):
            return False
        _add_shares(_org_batches, keys, 1)
        return True


class _OpenSlot:
    """A batch's place among the open batches, from its cache read until its stream closes, because it holds its
    cached results all that time. Released once, by the stream or, if the stream never runs, when the batch is
    collected."""

    def __init__(self, keys: tuple[Any, ...]) -> None:
        self._keys = keys
        self._held = False

    def acquire(self) -> bool:
        _drain_deferred_releases()
        deadline = monotonic() + OPEN_WAIT_SECONDS
        with _org_lock:
            if _shares_full(_org_open, self._keys, MAX_OPEN_BATCHES_PER_ORG, MAX_OPEN_BATCHES_PER_USER):
                return False
            _add_shares(_org_open, self._keys, 1)
        if not _open_slots.acquire(timeout=max(0.0, deadline - monotonic())):
            self._release_org()
            return False
        self._held = True
        return True

    def release(self) -> None:
        with _org_lock:
            if not self._held:
                return
            self._held = False
        _open_slots.release()
        self._release_org()

    def _release_org(self) -> None:
        with _org_lock:
            _add_shares(_org_open, self._keys, -1)


def _drain_deferred_releases() -> None:
    while True:
        try:
            slot = _deferred_releases.popleft()
        except IndexError:
            return
        slot.release()


def _release_batch(keys: tuple[Any, ...]) -> None:
    with _org_lock:
        _add_shares(_org_batches, keys, -1)
        _batch_slots.release()


# Counted per query a batch will run, not per batch, so a batch of hundreds of misses takes its weight in the
# budget. Queries past a share's room are answered busy rather than queued behind the rest.
MAX_RUN_QUERIES = 400
MAX_RUN_QUERIES_PER_ORG = 150
MAX_RUN_QUERIES_PER_USER = 100
# A bucketed panel's first span run takes its query's share; each further one, a split or a fill, takes one of these.
# Past them a bucketed panel runs whole, so one batch does at most this many runs more than it has queries.
MAX_BATCH_EXTRA_SPAN_RUNS = 64
_PROCESS_QUERIES = ("process",)
_org_queries: dict[Any, int] = {}


def _reserve_queries(keys: tuple[Any, ...], wanted: int) -> int:
    with _org_lock:
        room = MAX_RUN_QUERIES - _org_queries.get(_PROCESS_QUERIES, 0)
        for key in keys:
            cap = MAX_RUN_QUERIES_PER_USER if key[0] == "user" else MAX_RUN_QUERIES_PER_ORG
            room = min(room, cap - _org_queries.get(key, 0))
        granted = max(0, min(wanted, room))
        _add_shares(_org_queries, (*keys, _PROCESS_QUERIES), granted)
        return granted


def _release_queries(keys: tuple[Any, ...], count: int) -> None:
    with _org_lock:
        _add_shares(_org_queries, (*keys, _PROCESS_QUERIES), -count)


def _query_ended(keys: tuple[Any, ...], _future: Future[None]) -> None:
    _release_queries(keys, 1)


REFRESH_WORKERS = 2
MAX_QUEUED_REFRESHES = 64
MAX_REFRESHES_PER_BATCH = 20
MAX_REFRESHES_PER_SHARE = 16
MAX_QUEUED_SPAN_REFRESHES = 4
_org_refreshes: dict[Any, int] = {}
_refresh_pool = ThreadPoolExecutor(max_workers=REFRESH_WORKERS, thread_name_prefix="dashboard-query-batch-refresh")
# Batch-only kinds calculate in the refresh thread itself, so they get their own worker, their own few slots and one
# refresh in flight per organization and user, and can't hold the shared pool or slots that only enqueue.
_span_refresh_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dashboard-query-batch-span-refresh")
_span_refresh_shares: set[Any] = set()
_refresh_slots = BoundedSemaphore(MAX_QUEUED_REFRESHES)
_span_refresh_slots = BoundedSemaphore(MAX_QUEUED_SPAN_REFRESHES)

_FAILED = "The query failed."
_THROTTLED = "Too many queries are running for this organization. Try again shortly."
_BUSY = "Too many dashboards are loading at once. Try again shortly."
_NO_FRAMES = "This {kind} result can't be drawn as a chart."
_TIMED_OUT = "The dashboard took too long to load. Try again."
# Marks an entry already read and found stale, so its repeats run without being fetched again.
_RUN_FRESH = b""
_TIMED_OUT_BODY = json.dumps({"error": _TIMED_OUT}).encode()
_TOO_LARGE = "The cached results in this request are too large to send together. Request fewer panels at once."
_INTERVAL_KINDS = frozenset({"TrendsQuery", "StickinessQuery", "LifecycleQuery", "FunnelsQuery"})
# Rate-limited per team on `/query` for its CPU cost, which a batch's per-request admission cannot account for.
_RATE_LIMITED_KINDS = frozenset({"ErrorTrackingFingerprintProjectionQuery"})
# An experiment can read its metric or exposure from a warehouse connection, named in the query or stored on the
# experiment, and a batch can cancel only ClickHouse work on disconnect.
_EXPERIMENT_KINDS = frozenset(
    {
        "ExperimentQuery",
        "ExperimentExposureQuery",
        "ExperimentTrendsQuery",
        "ExperimentFunnelsQuery",
        "ExperimentActorsQuery",
    }
)
_UNBATCHABLE_KINDS = _RATE_LIMITED_KINDS | _EXPERIMENT_KINDS
_WRAPPER_KINDS = frozenset({"InsightVizNode", "DataVisualizationNode", "DataTableNode", "BIVisualizationNode"})
_NEW_ENGINE_MODIFIERS = {"useNewEventsSchema": True, "useMaterializedViews": True}
_QUERY_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_]")
_EXPOSED_ERRORS = (
    ExposedHogQLError,
    ExposedCHQueryError,
    # A timeout reads as /query's 504, not as a failure the panel cannot explain.
    ClickHouseQueryTimeOut,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ResolutionError,
    UserAccessControlError,
    TelemetryTargetError,
)


class InvalidTarget(ValueError):
    pass


@frozen
class ResolvedQuery:
    """A batch input as the arguments `/query` takes."""

    query: dict[str, Any]
    filters: Optional[dict[str, Any]]
    variables: Optional[dict[str, Any]]


def to_posthog_date(expression: str) -> Optional[str]:
    """A time expression as a PostHog date, kept relative so the cache key stays the same across reloads:
    `now-14d` is `-14d`, `now-30m` is `-30M` and `now-3M` is `-3m` (PostHog's `m` is months), `now` is None."""
    if expression == "now":
        return None
    if expression.startswith("now-") and len(expression) > 5 and expression[4:-1].isdigit():
        amount, unit = int(expression[4:-1]), expression[-1]
        if unit == "s":
            return f"-{max(1, math.ceil(amount / 60))}M"
        if unit in "mMhdwy":
            posthog_unit = {"m": "M", "M": "m"}.get(unit, unit)
            return f"-{amount}{posthog_unit}"
    try:
        datetime.fromisoformat(expression)
    except ValueError:
        raise InvalidTarget(f"Unsupported time expression: {expression!r}. Use now, now-<n><s|m|h|d|w|M|y>, or ISO.")
    return expression


# A range query needs a range, so a telemetry target the batch gives none covers the last hour, as Grafana does.
@frozen
class TelemetryRange:
    date_from: str
    date_to: str


TELEMETRY_DEFAULT_RANGE = TelemetryRange(date_from="now-1h", date_to="now")


def telemetry_range(item: QueryBatchInput) -> TelemetryRange:
    if not item.date_from:
        return TELEMETRY_DEFAULT_RANGE
    return TelemetryRange(date_from=item.date_from, date_to=item.date_to or "now")


def resolve_query(item: QueryBatchInput, *, tz: tzinfo = UTC) -> ResolvedQuery:
    has_time = item.date_from is not None
    date_from = to_posthog_date(item.date_from) if item.date_from else None
    date_to = to_posthog_date(item.date_to) if item.date_to else None
    target = item.target
    if target.bucketed and target.language != QueryBatchLanguage.HOGQL:
        raise InvalidTarget("Only HogQL targets can be bucketed.")
    named = named_variables(item.variables)
    if target.language == QueryBatchLanguage.PROMQL:
        telemetry = telemetry_range(item)
        telemetry_from, telemetry_to = telemetry.date_from, telemetry.date_to
        if not has_time:
            date_from, date_to = to_posthog_date(telemetry_from), to_posthog_date(telemetry_to)
        try:
            interval = promql_interval(
                telemetry_from,
                telemetry_to,
                max_data_points=item.max_data_points,
                min_interval=item.interval,
                tz=tz,
            )
        except TelemetryTargetError as e:
            raise InvalidTarget(str(e))
        # The range stays relative and the step depends only on its span, so a refresh reuses the cache entry.
        return ResolvedQuery(
            query={
                "kind": "MetricsQuery",
                "language": "promql",
                "promql": target.query,
                "clauses": [],
                "dateRange": {"date_from": date_from, "date_to": date_to},
                "interval": interval,
                **({"variables": _metrics_variables(named)} if named else {}),
            },
            filters=None,
            variables=None,
        )
    if target.language == QueryBatchLanguage.HOGQL:
        sql, values = fill_named_variables(target.query, named)
        return ResolvedQuery(
            query=_with_engine(
                {
                    "kind": "HogQLQuery",
                    "query": sql,
                    **({"values": values} if values else {}),
                    "filters": {
                        **({"dateRange": {"date_from": date_from, "date_to": date_to}} if has_time else {}),
                        **({"properties": item.properties} if item.properties else {}),
                    },
                    # The rows a chart can draw. `hasMore` still marks the line truncated past it.
                    "limit": HOGQL_TARGET_ROW_LIMIT,
                },
                target.engine,
            ),
            filters=None,
            variables={key: value for key, value in (item.variables or {}).items() if key not in named} or None,
        )
    try:
        parsed = json.loads(target.query)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("kind"), str):
        parsed = {"query": parsed}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("query"), dict) or "kind" not in parsed["query"]:
        raise InvalidTarget(
            'A query target is a query node, or JSON {"query": {"kind": ...}, "filters"?, "variables"?}.'
        )
    query: dict[str, Any] = _with_engine(parsed["query"], target.engine)
    source = query.get("source")
    kinds = {query["kind"], source.get("kind") if isinstance(source, dict) else None}
    if blocked := kinds & _UNBATCHABLE_KINDS:
        raise InvalidTarget(f"{blocked.pop()} can't be batched. Use /query.")
    # A batch cancels work on disconnect through ClickHouse only, so queries sent to another engine stay out.
    nodes = [query, source] if isinstance(source, dict) else [query]
    if any(node.get("connectionId") or node.get("executionTarget") not in (None, "default") for node in nodes):
        raise InvalidTarget("Queries on a direct warehouse connection can't be batched. Use /query.")
    raw_filters = parsed.get("filters")
    filters: dict[str, Any] = raw_filters if isinstance(raw_filters, dict) else {}
    # A target that sets its own date_from pins its range, as a tile's date override does.
    if has_time and "date_from" not in filters:
        filters = {**filters, "date_from": date_from, "date_to": date_to}
    if item.properties:
        own = filters.get("properties")
        filters = {**filters, "properties": [*(own if isinstance(own, list) else []), *item.properties]}
    if item.interval:
        query = _with_interval(query, item.interval)
    variables = item.variables if item.variables is not None else parsed.get("variables")
    if not isinstance(variables, dict):
        variables = None
    return ResolvedQuery(query=query, filters=filters, variables=sql_variable_overrides(query, variables))


_VARIABLE_PLACEHOLDER = re.compile(r"\{\s*variables\.([A-Za-z_][A-Za-z0-9_]*)\s*\}")


def fill_named_variables(sql: str, named: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Points each `{variables.name}` a dashboard variable has values for at a HogQL constant placeholder, so a value
    never becomes SQL text. One value is a string and several are a list, so write `x = {variables.name}` or
    `x IN {variables.name}`. A name with no values stays as it is, and HogQL reports it as an unknown variable."""
    values: dict[str, Any] = {}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        key = f"dashboard_variable_{name}"
        if key in values:
            return f"{{{key}}}"
        value = _picked_value(name, named.get(name))
        if value is None:
            return match.group(0)
        values[key] = value
        return f"{{{key}}}"

    return _VARIABLE_PLACEHOLDER.sub(replace, sql), values


MAX_VARIABLE_VALUES = 20


# A decimal, with the exponent JavaScript prints for a very small or large number. `int` and `float` also parse `007`,
# `1_000`, ` 10`, `nan` and digits from other scripts. The digit caps keep a whole number inside Int64.
_PLAIN_NUMBER = re.compile(r"-?(0|[1-9][0-9]{0,17})(\.[0-9]{1,18})?(e[+-]?[0-9]{1,2})?", re.ASCII)


Scalar = str | int | float | bool


def _typed_value(name: str, text: str, value_type: Optional[str]) -> Scalar:
    """A filter sends text, so a variable whose `valueType` says number or boolean is bound as that, not as a string."""
    if value_type in ("number", "boolean"):
        if len(text) > 64:
            raise InvalidTarget(f"The SQL variable {name} is too long.")
        text = text.strip()
    if value_type == "number":
        if not _PLAIN_NUMBER.fullmatch(text):
            raise InvalidTarget(f"The SQL variable {name} needs a number, such as 10 or 2.5.")
        return float(text) if "." in text or "e" in text else int(text)
    if value_type == "boolean":
        if text.lower() not in ("true", "false"):
            raise InvalidTarget(f"The SQL variable {name} needs true or false.")
        return text.lower() == "true"
    return text


def _picked_value(name: str, picked: Optional[dict[str, Any]]) -> Scalar | list[Scalar] | None:
    """One value is a scalar and several, All over a fixed list, or any pick of a multiselect variable, are a list. All
    with no options can't be sent, because the options come from a query the backend doesn't run."""
    if not picked:
        return None
    if len(picked["values"]) > MAX_VARIABLE_VALUES:
        raise InvalidTarget(f"The SQL variable {name} has more than {MAX_VARIABLE_VALUES} values. Pick fewer.")
    options = [_typed_value(name, str(value), picked.get("valueType")) for value in picked["values"]]
    if picked.get("all") and not options:
        raise InvalidTarget(
            f"All isn't supported for the SQL variable {name}, because its options come from a query. Pick values instead."
        )
    if not options:
        return None
    return options[0] if len(options) == 1 and not picked.get("all") and not picked.get("multi") else options


def _metrics_variables(named: dict[str, Any]) -> dict[str, Any]:
    # `multi` and `valueType` only tell SQL how to bind a pick; a metrics query rejects keys it doesn't know.
    return {
        name: {key: value for key, value in picked.items() if key not in ("multi", "valueType")}
        for name, picked in named.items()
    }


def named_variables(variables: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The dashboard's own variables, `{name: {"values": [...], "all"?: bool}}`, the shape a metrics query takes."""
    return {
        name: value
        for name, value in (variables or {}).items()
        if isinstance(value, dict) and isinstance(value.get("values"), list)
    }


def sql_variable_overrides(query: dict[str, Any], variables: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """`/query`'s `variables_override` for a query node. Overrides keyed by SQL variable ID pass through, and a named
    dashboard variable sets each SQL variable the query declares under the same `code_name`."""
    if not variables:
        return None
    named = named_variables(variables)
    overrides = {key: value for key, value in variables.items() if key not in named}
    source = query.get("source")
    node = source if isinstance(source, dict) else query
    declared = node.get("variables")
    if named and isinstance(declared, dict):
        for variable_id, declared_variable in declared.items():
            code_name = declared_variable.get("code_name") if isinstance(declared_variable, dict) else None
            if not isinstance(code_name, str):
                continue
            value = _picked_value(code_name, named.get(code_name))
            if value is None:
                continue
            overrides[variable_id] = {"variableId": variable_id, "code_name": code_name, "value": value}
    return overrides or None


def _with_interval(query: dict[str, Any], interval: str) -> dict[str, Any]:
    if interval not in {member.value for member in IntervalType}:
        raise InvalidTarget(f"Unsupported interval: {interval!r}.")
    if query.get("kind") in _WRAPPER_KINDS and isinstance(query.get("source"), dict):
        return {**query, "source": _with_interval(query["source"], interval)}
    return {**query, "interval": interval} if query.get("kind") in _INTERVAL_KINDS else query


def _with_engine(query: dict[str, Any], engine: Optional[QueryBatchEngine]) -> dict[str, Any]:
    if engine != QueryBatchEngine.NEW:
        return query
    if query.get("kind") in _WRAPPER_KINDS and isinstance(query.get("source"), dict):
        return {**query, "source": _with_engine(query["source"], engine)}
    modifiers = query.get("modifiers")
    return {**query, "modifiers": {**(modifiers if isinstance(modifiers, dict) else {}), **_NEW_ENGINE_MODIFIERS}}


def _query_id_part(value: Optional[str]) -> str:
    # The id is read back from query_log and split on `-`, so each part keeps to one safe token.
    return _QUERY_ID_UNSAFE.sub("_", value)[:64] if value else "none"


def query_id_for(prefix: str, item: QueryBatchInput) -> str:
    """`<prefix>-<tile>-<refId>-<short uuid>`, unique per query, so query_log joins a run to its tile and target."""
    return f"{prefix}-{_query_id_part(item.tile)}-{_query_id_part(item.target.ref_id)}-{uuid4().hex[:8]}"


def _line_head(item: QueryBatchInput) -> bytes:
    """The fields every line of `item` starts with after `i`, as JSON members without braces."""
    head: dict[str, Any] = {"refId": item.target.ref_id}
    if item.target.legend is not None:
        head["legend"] = item.target.legend
    if item.target.format is not None:
        head["format"] = item.target.format.value
    return SafeJSONRenderer().render(head)[1:-1]


@frozen
class _LineShape:
    """How one input's result is written: as the runner returned it, or as frames, with the query text that ran."""

    language: QueryBatchLanguage
    query: dict[str, Any]
    canonical: str
    legend: Optional[str]
    target_format: Optional[QueryBatchTargetFormat]
    frames: bool
    timezone: Optional[str] = None


def canonical_query(item: QueryBatchInput, resolved: Optional[ResolvedQuery]) -> str:
    """The query text the runner ran: the HogQL, PromQL or LogQL, or a query target as sorted JSON, with the filters
    and variables it ran with, so sending it back as a target runs the same query. Relative dates stay relative, so
    the text is the same on every reload."""
    language = item.target.language
    if language in (QueryBatchLanguage.PROMQL, QueryBatchLanguage.LOGQL) or resolved is None:
        return item.target.query
    if language == QueryBatchLanguage.HOGQL:
        return str(resolved.query.get("query", item.target.query))
    target: dict[str, Any] = {"query": resolved.query, "filters": resolved.filters}
    if resolved.variables:
        target["variables"] = resolved.variables
    return json.dumps(target, sort_keys=True, separators=(",", ":"), default=str)


def _line_shape(
    item: QueryBatchInput,
    resolved: Optional[ResolvedQuery],
    result_format: ResultFormat,
    timezone: Optional[str] = None,
) -> _LineShape:
    return _LineShape(
        language=item.target.language,
        query=resolved.query if resolved is not None else {},
        canonical=canonical_query(item, resolved),
        legend=item.target.legend,
        target_format=item.target.format,
        frames=result_format == ResultFormat.FRAMES,
        timezone=timezone,
    )


def _provenance(result: dict[str, Any], *, source: str, ms: float) -> dict[str, Any]:
    """`mode` is `raw` unless the metrics runner read every bucket from precomputed metrics. The runner's own mode is
    kept as `precompute`."""
    provenance: dict[str, Any] = {"mode": "raw", "timeline": [{"source": source, "ms": round(ms, 1)}]}
    runner = result.get("provenance")
    if isinstance(runner, dict):
        provenance.update({key: value for key, value in runner.items() if key != "mode" and value is not None})
        if runner.get("mode") is not None:
            provenance["precompute"] = runner["mode"]
            if runner["mode"] == "precomputed":
                provenance["mode"] = "derived"
    return provenance


def _limit_context(query: dict[str, Any]) -> Optional[LimitContext]:
    # The limit `/query` gives the same query, so a computed miss gets the same timeout there and here.
    if is_async_query(query) or is_insight_actors_query(query) or is_insight_actors_options_query(query):
        return LimitContext.QUERY_ASYNC
    return None


def _is_stale(response: object, planned: PlannedQuery) -> bool:
    # The rule the dashboard client applies to decide which tiles to refresh.
    target_age = getattr(response, "cache_target_age", None)
    runner = planned.query_runner
    last_refresh = getattr(response, "last_refresh", None)
    if (
        isinstance(runner, HogQLQueryRunner)
        and runner.range_freshness_interval is not None
        and isinstance(last_refresh, datetime)
    ):
        target_age = runner.range_target_age(last_refresh)
    return not isinstance(target_age, datetime) or target_age <= now()


def _result_line(
    index: int, response: Any, *, hit: bool, stale: bool, shape: _LineShape, ms: float = 0.0
) -> dict[str, Any]:
    result = response.model_dump(by_alias=True) if isinstance(response, BaseModel) else response
    if result.get("error"):
        return {"i": index, "error": str(result["error"])}
    body: dict[str, Any] = {}
    frames = None
    if shape.frames:
        try:
            with observability.phase("frames"):
                frames = frames_for(
                    shape.language,
                    shape.query,
                    result,
                    legend=shape.legend,
                    target_format=shape.target_format,
                    timezone=shape.timezone,
                )
        except Exception as e:
            logger.warning("dashboard_v2_query_batch_frames_failed", exc_info=True)
            capture_exception(e)
        if frames is None:
            # A frames request gets frames or an error, so a chart never has to read a runner's own result shape.
            kind = shape_kind(shape.language, shape.query)
            return {"i": index, "error": _NO_FRAMES.format(kind=kind), "unsupported_shape": kind}
        body["format"] = ResultFormat.FRAMES.value
    if frames is not None:
        body["frames"] = frames
        # Freshness and access-control warnings qualify the frames as they do the runner's result.
        if result.get("warnings"):
            body["warnings"] = result["warnings"]
    else:
        body["result"] = result
    from_cache = hit or result.get("is_cached") is True
    line: dict[str, Any] = {
        "i": index,
        "result": {
            **body,
            "canonical": shape.canonical,
            "cache": {
                "key": result.get("cache_key"),
                "fetchedAt": result.get("last_refresh"),
                "stale": stale,
                "hit": hit,
            },
            "provenance": _provenance(result, source="cache" if from_cache else "engine", ms=ms),
        },
    }
    if result.get("hasMore") is True:
        line["truncated"] = True
    return line


def _miss_line(index: int, cache_key: Optional[str], shape: Optional[_LineShape] = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "result": None,
        "cache": {"key": cache_key, "fetchedAt": None, "stale": False, "hit": False},
    }
    if shape is not None:
        result["canonical"] = shape.canonical
    return {"i": index, "result": result}


@frozen
class _ServedKey:
    """Panels with equal keys can share one rendered hit. The cache key leaves out series names, which a hit patches
    per query, so the query is part of the key."""

    cache_key: str
    swr: bool
    cache_only: bool
    # A bucketed panel reruns a stale entry that a non-bucketed one serves, so the two never share a hit.
    bucketed: bool
    query: str
    # The body carries the query text the panel sent, which differs between a PromQL target and its resolved node.
    canonical: str
    # Frames are named by the legend and pivoted by the format, so panels that differ in either render apart. A raw
    # result ignores both, so those panels still share it.
    legend: Optional[str]
    target_format: Optional[QueryBatchTargetFormat]


def _served_key(planned: PlannedQuery, item: QueryBatchInput, shape: _LineShape) -> _ServedKey:
    return _ServedKey(
        cache_key=planned.cache_key,
        swr=item.swr,
        cache_only=item.cache_only,
        bucketed=item.target.bucketed,
        query=json.dumps(planned.upgraded_query, sort_keys=True, default=str),
        canonical=shape.canonical,
        legend=shape.legend if shape.frames else None,
        target_format=shape.target_format if shape.frames else None,
    )


def _entry_key(key: _ServedKey) -> _ServedKey:
    """The key without presentation. Whether a stale entry runs fresh depends on the entry, not on how it is drawn."""
    return replace(key, legend=None, target_format=None)


def _shared_body(served: dict[_ServedKey, bytes], key: _ServedKey) -> Optional[bytes]:
    body = served.get(key)
    if body is None and served.get(_entry_key(key)) == _RUN_FRESH:
        return _RUN_FRESH
    return body


def _fetch_span(
    team: Team,
    user: User,
    user_access_control: Optional[UserAccessControl],
    dashboard_id: Optional[int],
    query: ResolvedQuery,
    query_id: Optional[str],
    start: datetime,
    end: datetime,
) -> SpanRows:
    span = {
        **query.query,
        "filters": {
            **query.query.get("filters", {}),
            "dateRange": {"date_from": start.isoformat(), "date_to": end.isoformat(), "explicitDate": True},
        },
    }
    response = process_query_dict(
        team,
        span,
        variables_override_json=query.variables,
        limit_context=_limit_context(query.query),
        execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
        user=user,
        # The snapshot the store key was planned under, so a span never runs with broader access than its key says.
        user_access_control=user_access_control,
        query_id=query_id,
        dashboard_id=dashboard_id,
    )
    data = response.model_dump(by_alias=True) if isinstance(response, BaseModel) else response
    if data.get("error"):
        raise BucketContractError(str(data["error"]))
    return SpanRows(
        columns=list(data.get("columns") or []),
        types=list(data.get("types") or []),
        rows=list(data.get("results") or []),
        has_more=bool(data.get("hasMore")),
    )


def _error_line(index: int, error: Exception, *, team: Team) -> dict[str, Any]:
    observability.note_error(error)
    if isinstance(error, (*_EXPOSED_ERRORS, InvalidTarget)):
        message = str(error)
    elif isinstance(error, ConcurrencyLimitExceeded):
        message = _THROTTLED
    else:
        logger.warning("dashboard_v2_query_batch_item_failed", team_id=team.pk, exc_info=True)
        capture_exception(error)
        message = _FAILED
    return {"i": index, "error": message}


def _refresh_all(
    *,
    team: Team,
    user: User,
    dashboard_id: Optional[int],
    queries: list[tuple[str, ResolvedQuery]],
    shares: tuple[Any, ...],
    traceparent: Optional[str],
    span_refresh: bool = False,
) -> None:
    # The stale results are already in the response. The async path recomputes them for the next read, except for the
    # batch-only kinds: a Celery worker is outside the batch scope and would refuse them, so this thread recomputes those.
    try:
        for query_id, query in queries:
            try:
                with (
                    tags_context(team_id=team.pk, client_query_id=query_id, traceparent=traceparent),
                    range_based_freshness(),
                ):
                    process_query_dict(
                        team,
                        query.query,
                        dashboard_filters_json=query.filters,
                        variables_override_json=query.variables,
                        limit_context=_limit_context(query.query),
                        execution_mode=(
                            ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
                            if query.query.get("kind") in DASHBOARD_V2_BATCH_ONLY_KINDS
                            else ExecutionMode.RECENT_CACHE_CALCULATE_ASYNC_IF_STALE
                        ),
                        user=user,
                        query_id=query_id,
                        dashboard_id=dashboard_id,
                    )
            except Exception:
                logger.warning("dashboard_v2_query_batch_refresh_failed", team_id=team.pk, exc_info=True)
    finally:
        connections.close_all()
        _release_refreshes(shares, len(queries), span_refresh=span_refresh)


def _release_refreshes(shares: tuple[Any, ...], count: int, *, span_refresh: bool = False) -> None:
    with _org_lock:
        _add_shares(_org_refreshes, shares, -count)
        if span_refresh:
            _span_refresh_shares.difference_update(shares)
    slots = _span_refresh_slots if span_refresh else _refresh_slots
    for _ in range(count):
        slots.release()


class _Watchdog:
    """Checks a batch's stream deadline and idle deadline, re-arming itself until one passes or it is cancelled.
    It holds the batch weakly, so a response dropped before it is iterated is still collected."""

    def __init__(self, batch: "QueryBatch") -> None:
        self._batch_ref = weakref.ref(batch)
        self._lock = Lock()
        self._stopped = False
        self._timer: Timer | None = None

    def arm(self, delay: float) -> None:
        with self._lock:
            if self._stopped:
                return
            self._timer = Timer(max(0.0, delay), self._fire)
            self._timer.daemon = True
            self._timer.start()

    def cancel(self) -> None:
        with self._lock:
            self._stopped = True
            timer = self._timer
        if timer is not None:
            timer.cancel()

    def join(self, timeout: float) -> None:
        timer = self._timer
        if timer is not None:
            timer.join(timeout)

    def is_alive(self) -> bool:
        timer = self._timer
        return timer is not None and timer.is_alive()

    def _fire(self) -> None:
        batch = self._batch_ref()
        if batch is None:
            return
        delay = batch._check_deadlines()
        del batch
        if delay is not None:
            self.arm(delay)


def _slices(chunk: bytes) -> Iterator[bytes]:
    if len(chunk) <= PULL_SLICE_BYTES:
        yield chunk
        return
    for start in range(0, len(chunk), PULL_SLICE_BYTES):
        yield chunk[start : start + PULL_SLICE_BYTES]


def _render_body(line: dict[str, Any]) -> bytes:
    return SafeJSONRenderer().render({key: value for key, value in line.items() if key != "i"})


class QueryBatch:
    """Plans and reads the cache for every input when built, in the request thread. `stream` and `astream` then write
    those lines, run the queries that still need it, and write each of their lines as it finishes."""

    def __init__(
        self,
        *,
        team: Team,
        user: User,
        inputs: Sequence[QueryBatchInput],
        dashboard_id: Optional[int],
        client_query_id: str,
        traceparent: Optional[str] = None,
        result_format: ResultFormat = ResultFormat.RESULT,
    ) -> None:
        self._team = team
        self._result_format = result_format
        self._shapes: dict[int, _LineShape] = {}
        self._user = user
        # Set by `_read_cache`, which runs before any job: a bucketed run plans with the same access as the read.
        self._access_control: Optional[UserAccessControl] = None
        self._bucket_lock = Lock()
        self._extra_span_runs = MAX_BATCH_EXTRA_SPAN_RUNS
        self._deleted_through: Optional[tuple[Optional[datetime]]] = None
        self._dashboard_id = dashboard_id
        self._client_query_id = client_query_id
        self._traceparent = traceparent
        self._heads = [_line_head(item) for item in inputs]
        self._languages = [observability.language_label(item.target.language) for item in inputs]
        # Each line's JSON without its `i`, so panels that share a cache entry share one copy of its result.
        self.ready: list[tuple[int, bytes]] = []
        self._ready_bytes = 0
        self._read_bytes = 0
        # Taken while the request is live: the middleware resets the query tags and team scope before streaming. Taken
        # inside the batch scope, so every pool thread that runs in a copy of it runs the batch-only kinds too.
        with dashboard_v2_batch_scope():
            self._context = copy_context()
        # Plain data, not bound methods, so a batch with misses is not in a reference cycle and is freed on release.
        self._jobs: list[tuple[int, str, ResolvedQuery | QueryBatchInput]] = []
        self._bucketed: set[int] = set()
        self._logql_budget: Optional[BudgetSpec] = None
        self._queue: Queue[tuple[int, bytes]] = Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._response: tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]] | None = None
        self._expired = False
        self._async_queue: asyncio.Queue[tuple[int, bytes]] | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._futures: list[Future[None]] = []
        self._active: set[str] = set()
        self._cancelled = False
        self._logql_cancelled = Event()
        self._admitted = False
        self._to_refresh: list[tuple[str, ResolvedQuery]] = []
        self._lock = Lock()
        self._idle = Event()
        self._unread = Semaphore(MAX_UNREAD_LINES)
        self._unread_bytes = 0
        self._unread_space = Condition()
        self._closed = False
        self._deadline = monotonic() + MAX_STREAM_SECONDS
        self._overflow: list[tuple[int, str, ResolvedQuery | QueryBatchInput]] = []
        self._shares = _share_keys(team.organization_id, user.pk)
        # The kill switch keeps query threads from sharing schema state. It is read at the first build, not here,
        # because the batch can be built on an event loop.
        self._databases = SharedDatabases(
            enabled=lambda: bool(get_instance_setting("HOGQL_SHARED_INSIGHT_DATABASE_ENABLED"))
        )
        self._open = _OpenSlot(self._shares)
        # The request's trace context, captured while it is current, so the stream span joins the request's trace.
        self._trace = observability.StreamTrace(team_id=team.pk, dashboard_id=dashboard_id)
        self._targets: dict[int, QueryBatchInput] = {}
        admission_started = monotonic()
        if not self._open.acquire():
            raise QueryBatchBusy()
        self._admission_wait_ms = (monotonic() - admission_started) * 1000
        weakref.finalize(self, _deferred_releases.append, self._open)
        try:
            with dashboard_v2_batch_scope(), sharing_databases(self._databases):
                self._read_cache(inputs)
        except BaseException:
            self._open.release()
            raise
        # A client that stops reading parks the stream inside a send, where no deadline check runs, so a timer
        # enforces both deadlines: it drops the held results, frees the run slot, cancels running queries and, under
        # ASGI, ends the response.
        self._last_pull = monotonic()
        self._watchdog = _Watchdog(self)
        weakref.finalize(self, self._watchdog.cancel)
        self._watchdog.arm(self._next_check() - monotonic())

    def _read_cache(self, inputs: Sequence[QueryBatchInput]) -> None:
        resolved: dict[int, ResolvedQuery] = {}
        logql = self._logql_to_run(inputs)
        for index, item in enumerate(inputs):
            if item.target.language == QueryBatchLanguage.LOGQL:
                continue
            try:
                resolved[index] = resolve_query(item, tz=self._team.timezone_info)
            except InvalidTarget as e:
                self._add_ready({"i": index, "error": str(e)})
                continue
            self._shapes[index] = _line_shape(item, resolved[index], self._result_format, self._team.timezone)
        user_access_control = UserAccessControl(user=self._user, team=self._team)
        self._access_control = user_access_control
        # TODO(2026-12-04): Gate each rule's product in HogQL through PRODUCT_RESOURCE_TABLES, as logs and tracing are,
        # and drop this check. It sees only the top-level query kind, so a HogQL target that selects a product's tables
        # directly still reads its data, and `/query` runs a gated kind such as RecordingsQuery with no product check.
        for index, query in list(resolved.items()):
            resource = resource_for_query_kind(query.query["kind"])
            if resource and not authorization.check(
                resource=Resource(type=ResourceType(resource), project_id=self._team.pk),
                action=Action.VIEW,
                subject=Subject(user_id=self._user.pk),
            ):
                self._add_ready(_error_line(index, UserAccessControlError(resource, "viewer"), team=self._team))
                del resolved[index]
        if logql:
            try:
                assert_can_read_logs(self._team, self._user, user_access_control)
            except Exception as e:
                for index in logql:
                    self._add_ready(_error_line(index, e, team=self._team))
                logql = []

        def plan(index: int) -> PlannedQuery | None:
            query = resolved[index]
            with (
                range_based_freshness(),
                observability.phase("plan", **{"dashboard_v2.ref_id": inputs[index].target.ref_id}),
            ):
                return plan_query_dict(
                    self._team,
                    query.query,
                    dashboard_filters_json=query.filters,
                    variables_override_json=query.variables,
                    limit_context=_limit_context(query.query),
                    user=self._user,
                    user_access_control=user_access_control,
                    allow_raw_results=False,
                )

        to_run: list[int] = []
        to_refresh: list[int] = []
        served: dict[_ServedKey, bytes] = {}
        indices = list(resolved)
        for chunk_start in range(0, len(indices), CACHE_READ_CHUNK):
            chunk = indices[chunk_start : chunk_start + CACHE_READ_CHUNK]
            if monotonic() >= self._deadline:
                for index in chunk:
                    self._add_ready({"i": index, "error": _TIMED_OUT})
                continue
            if self._ready_bytes >= MAX_READY_BYTES or self._read_bytes >= MAX_READ_BYTES:
                # Past the budget, later entries are never fetched, so their blobs are not downloaded either.
                for index in chunk:
                    self._add_ready({"i": index, "error": _TOO_LARGE})
                continue
            self._read_chunk(inputs, resolved, chunk, plan, to_run, to_refresh, served)

        # Panels that repeat a query with another legend or format refresh it once.
        refreshes: dict[str, tuple[str, ResolvedQuery]] = {}
        for index in to_refresh:
            query = resolved[index]
            identity = json.dumps([query.query, query.filters, query.variables], sort_keys=True, default=str)
            if identity not in refreshes:
                refreshes[identity] = (query_id_for(self._client_query_id, inputs[index]), query)
        self._to_refresh = list(refreshes.values())
        for index in to_run:
            query_id = query_id_for(self._client_query_id, inputs[index])
            if inputs[index].target.bucketed:
                self._bucketed.add(index)
            self._jobs.append((index, query_id, resolved[index]))
        self._logql_budget = logql_budget(self._team) if logql else None
        for index in logql:
            self._jobs.append((index, query_id_for(self._client_query_id, inputs[index]), inputs[index]))
        # PromQL and LogQL targets wait on another service and build no HogQL schema, so they go first and take a
        # worker each before the HogQL targets fill the pool. A HogQL build is CPU-bound and slows when more run at
        # once, so a second pool for these would not speed up HogQL and would add a set of limits to keep in step.
        # The sort is stable, so the other targets keep the board's order.
        self._jobs.sort(key=lambda job: inputs[job[0]].target.language not in _NO_SCHEMA_LANGUAGES)
        # A shape holds the panel's query and its text, so only the panels still to run keep one.
        running = {index for index, _query_id, _query in self._jobs}
        self._shapes = {index: shape for index, shape in self._shapes.items() if index in running}
        self._targets = {index: inputs[index] for index in running}

    def _logql_to_run(self, inputs: Sequence[QueryBatchInput]) -> list[int]:
        """LogQL has no query runner or cache entry, so a cache-only read is always a miss."""
        to_run: list[int] = []
        for index, item in enumerate(inputs):
            if item.target.language != QueryBatchLanguage.LOGQL:
                continue
            self._shapes[index] = _line_shape(item, None, self._result_format, self._team.timezone)
            if item.cache_only:
                self._add_ready(_miss_line(index, None, self._shapes[index]))
            else:
                to_run.append(index)
        return to_run

    def _read_chunk(
        self,
        inputs: Sequence[QueryBatchInput],
        resolved: dict[int, ResolvedQuery],
        chunk: list[int],
        plan: Callable[[int], PlannedQuery | None],
        to_run: list[int],
        to_refresh: list[int],
        served: dict[_ServedKey, bytes],
    ) -> None:
        duplicates: dict[int, bytes] = {}

        def plan_unserved(index: int) -> PlannedQuery | None:
            # A panel repeating an entry an earlier chunk served is left unplanned, so its blob is not fetched again.
            planned = plan(index)
            if planned is not None:
                if self._shapes[index].frames:
                    # The planned runner holds the query with the target's filters applied, an interval override
                    # among them, so frames read the query that ran without building a second runner. A duplicate
                    # that runs fresh skips the loop below, so the shape takes the query here.
                    self._shapes[index] = replace(self._shapes[index], query=planned.query_runner.query.model_dump())
                body = _shared_body(served, _served_key(planned, inputs[index], self._shapes[index]))
                if body is not None:
                    duplicates[index] = body
                    return None
            return planned

        with (
            observability.phase("cache_read", **{"dashboard_v2.targets": len(chunk)}),
            planned_cache_reads(team=self._team, user=self._user, keys=chunk, plan=plan_unserved) as planned_queries,
        ):
            for index in chunk:
                item = inputs[index]
                if index in duplicates:
                    if duplicates[index] == _RUN_FRESH:
                        to_run.append(index)
                    else:
                        self._add_shared(index, duplicates[index])
                    continue
                planned = planned_queries.get(index)
                if planned is None:
                    if item.cache_only:
                        self._add_ready(_miss_line(index, None, self._shapes[index]))
                    else:
                        # Unplannable queries run unplanned below, so `/query`'s own validation reports why.
                        to_run.append(index)
                    continue
                if planned.query_runner.requires_fresh_calculation():
                    # Never served from the cache, cache-only or not, as `/query` never serves it.
                    if item.cache_only:
                        self._add_ready(_miss_line(index, planned.cache_key, self._shapes[index]))
                    else:
                        to_run.append(index)
                    continue
                same_entry = _served_key(planned, item, self._shapes[index])
                shared = _shared_body(served, same_entry)
                if shared is not None:
                    if shared == _RUN_FRESH:
                        to_run.append(index)
                    else:
                        self._add_shared(index, shared)
                    continue
                started = monotonic()
                # Frames can be far smaller than the entry they came from, so the read budget counts the entry.
                stored_bytes = prefetched_size(planned.cache_key)
                try:
                    response = run_planned_query(
                        planned,
                        execution_mode=ExecutionMode.CACHE_ONLY_NEVER_CALCULATE,
                        user=self._user,
                        insight_id=None,
                        dashboard_id=self._dashboard_id,
                        cache_age_seconds=None,
                        analytics_props=None,
                    )
                except Exception as e:
                    self._add_ready(_error_line(index, e, team=self._team))
                    continue
                # Read on its own when the batched read failed, so only the lookup itself knows what it decoded.
                stored_bytes = max(stored_bytes, decoded_size(planned.cache_key))
                if isinstance(response, CacheMissResponse):
                    if item.cache_only:
                        self._add_ready(_miss_line(index, planned.cache_key, self._shapes[index]))
                    else:
                        to_run.append(index)
                    continue
                stale = _is_stale(response, planned)
                # A bucketed run reruns only the newest buckets, so it is cheaper to run than to serve stale.
                serve_stale = item.cache_only or (item.swr and not item.target.bucketed)
                if stale and not serve_stale:
                    # Read and parsed already, so it counts against the read budget. Repeats run without a refetch.
                    self._read_bytes += stored_bytes or len(
                        _render_body(_result_line(index, response, hit=True, stale=stale, shape=self._shapes[index]))
                    )
                    served[same_entry] = served[_entry_key(same_entry)] = _RUN_FRESH
                    del response
                    to_run.append(index)
                    continue
                line = _result_line(
                    index,
                    response,
                    hit=True,
                    stale=stale,
                    shape=self._shapes[index],
                    ms=(monotonic() - started) * 1000,
                )
                body = _render_body(line)
                del response
                self._read_bytes += max(len(body), stored_bytes)
                if self._ready_bytes + len(body) > MAX_READY_BYTES:
                    too_large = {"i": index, "error": _TOO_LARGE}
                    observability.record_cache_hit(item, resolved[index].query, too_large, started)
                    # Shared like a served body, so panels repeating this entry are not fetched and rendered again.
                    served[same_entry] = self._add_ready(too_large, metered=True)
                    continue
                observability.record_cache_hit(item, resolved[index].query, line, started)
                del line
                self.ready.append((index, body))
                self._ready_bytes += len(body)
                served[same_entry] = body
                if stale and item.swr and not item.cache_only:
                    to_refresh.append(index)

    def _add_ready(self, line: dict[str, Any], *, metered: bool = False) -> bytes:
        """`metered` when the caller has already recorded this answer."""
        if not metered:
            observability.count_answer(self._languages[line["i"]], error="error" in line)
        body = _render_body(line)
        self.ready.append((line["i"], body))
        self._ready_bytes += len(body)
        return body

    def _add_shared(self, index: int, body: bytes) -> None:
        # Shared in memory but written once per panel, so it counts against the budget each time.
        if self._ready_bytes + len(body) > MAX_READY_BYTES:
            self._add_ready({"i": index, "error": _TOO_LARGE})
            return
        observability.count_answer(self._languages[index], error=body.startswith(b'{"error":'))
        self.ready.append((index, body))
        self._ready_bytes += len(body)

    def _ready_lines(self) -> Iterator[bytes]:
        # By position, not a list iterator, so `_drop_ready` can swap the list and free the bodies not yet sent.
        position = 0
        while position < len(self.ready):
            if monotonic() >= self._deadline:
                self._drop_ready()
            index, body = self.ready[position]
            position += 1
            yield self._frame(index, body)

    def _drop_ready(self) -> None:
        self.ready = [(index, _TIMED_OUT_BODY) for index, _body in self.ready]

    def _next_check(self) -> float:
        return min(self._deadline, self._last_pull + MAX_IDLE_SECONDS)

    def _check_deadlines(self) -> Optional[float]:
        """Expires the batch once either deadline has passed, otherwise returns how long until the next check."""
        remaining = self._next_check() - monotonic()
        if remaining > 0:
            return remaining
        self._expire()
        return None

    def _pulled(self) -> None:
        self._last_pull = monotonic()

    def _expire(self) -> None:
        # Brought forward, so a reader that resumes after an idle expiry gets timed-out lines rather than heartbeats
        # until the stream deadline.
        self._deadline = min(self._deadline, monotonic())
        # The open slot stays held until the response closes, because the server can still hold the last line it
        # was given. Dropping every buffered result is what keeps a stalled stream cheap, so a fresh batch admitted
        # later is never added on top of results nobody will read.
        self._drop_ready()
        self._close(False)
        self._drain_queues()
        self._end_response()

    def _end_response(self) -> None:
        # Under ASGI the response is sent from the task that iterates `astream`. Cancelling that task ends a send
        # that a stalled client has parked, so the server closes the connection and the stream's `finally` gives the
        # open slot back. Under WSGI a parked write cannot be interrupted from another thread, so the slot stays
        # held until the server or proxy times the connection out.
        with self._lock:
            self._expired = True
            response = self._response
        if response is None:
            return
        loop, task = response
        try:
            loop.call_soon_threadsafe(loop.call_later, STALLED_RESPONSE_GRACE_SECONDS, self._cancel_if_open, task)
        except RuntimeError:
            pass

    def _cancel_if_open(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            still_open = self._response is not None
        if still_open:
            task.cancel()

    def _drain_queues(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except Empty:
                break
        if self._loop is not None and self._async_queue is not None:
            queue = self._async_queue

            def clear() -> None:
                while not queue.empty():
                    queue.get_nowait()

            try:
                self._loop.call_soon_threadsafe(clear)
            except RuntimeError:
                pass

    def _dispatch_refreshes(self) -> None:
        # After the cached lines are written, so a stale board is not held back by its own refreshes.
        if not self._to_refresh:
            return
        candidates, self._to_refresh = self._to_refresh[:MAX_REFRESHES_PER_BATCH], []
        # One slot per query, since each enqueues its own calculation. A refresh that finds the queue full is dropped:
        # the stale result is already served and the next read retries.
        # Shared per organization and user too, so one account cannot keep other organizations' panels from refreshing.
        with _org_lock:
            room = MAX_REFRESHES_PER_SHARE - max(_org_refreshes.get(key, 0) for key in self._shares)
            span_busy = any(key in _span_refresh_shares for key in self._shares)
            queries: list[tuple[str, ResolvedQuery]] = []
            span_queries: list[tuple[str, ResolvedQuery]] = []
            for query in candidates:
                if len(queries) + len(span_queries) >= room:
                    break
                is_span = query[1].query.get("kind") in DASHBOARD_V2_BATCH_ONLY_KINDS
                if is_span:
                    if span_busy or not _span_refresh_slots.acquire(blocking=False):
                        continue
                    # One span refresh per dispatch, so one board can't take every span slot.
                    span_busy = True
                if not is_span and not _refresh_slots.acquire(blocking=False):
                    break
                (span_queries if is_span else queries).append(query)
            if span_queries:
                _span_refresh_shares.update(self._shares)
            _add_shares(_org_refreshes, self._shares, len(queries) + len(span_queries))

        for pool, group, span_refresh in ((_refresh_pool, queries, False), (_span_refresh_pool, span_queries, True)):
            if not group:
                continue
            # Only what a refresh needs, so a queued refresh does not keep this batch's buffered results alive.
            refresh_all = partial(
                _refresh_all,
                team=self._team,
                user=self._user,
                dashboard_id=self._dashboard_id,
                queries=group,
                shares=self._shares,
                traceparent=self._traceparent,
                span_refresh=span_refresh,
            )
            try:
                pool.submit(self._context.copy().run, refresh_all)
            except RuntimeError:
                _release_refreshes(self._shares, len(group), span_refresh=span_refresh)

    def _run(self, index: int, query: ResolvedQuery, query_id: str) -> dict[str, Any]:
        shape = self._shapes.pop(index, None)
        if self._cancelled or shape is None:
            return {"i": index, "error": _FAILED}
        started = monotonic()
        try:
            with range_based_freshness(), sharing_databases(self._databases), observability.phase("execute"):
                response = process_query_dict(
                    self._team,
                    query.query,
                    dashboard_filters_json=query.filters,
                    variables_override_json=query.variables,
                    limit_context=_limit_context(query.query),
                    execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                    user=self._user,
                    query_id=query_id,
                    dashboard_id=self._dashboard_id,
                )
        except Exception as e:
            return _error_line(index, e, team=self._team)
        return _result_line(index, response, hit=False, stale=False, shape=shape, ms=(monotonic() - started) * 1000)

    def _run_bucketed(self, index: int, query: ResolvedQuery, query_id: str) -> dict[str, Any]:
        """A bucketed HogQL target: finished buckets from the store, the rest from ClickHouse. A query that breaks
        the contract runs whole, with the reason in its provenance."""
        if self._cancelled:
            self._shapes.pop(index, None)
            return {"i": index, "error": _FAILED}
        try:
            checked = check_bucketed(query.query["query"])
            return self._assemble_buckets(index, checked, query, query_id)
        except (NotBucketable, BucketContractError) as e:
            BUCKETED_RUNS.labels(outcome="not_bucketable" if isinstance(e, NotBucketable) else "fallback").inc()
            reason = str(e) if isinstance(e, NotBucketable) else f"bucketed HogQL: {e}"
            line = self._run(index, query, query_id)
        except Exception as e:
            return _error_line(index, e, team=self._team)
        if "result" in line:
            line["result"]["provenance"] = {**line["result"]["provenance"], **raw_provenance(reason)}
        return line

    def _assemble_buckets(
        self, index: int, checked: BucketedQuery, query: ResolvedQuery, query_id: str
    ) -> dict[str, Any]:
        # Read, not popped: a query that turns out not bucketable runs whole through `_run`, which pops it.
        shape = self._shapes.get(index)
        if shape is None:
            return {"i": index, "error": _FAILED}
        timer = monotonic()
        team = self._team
        if events_retention_months_for_team(team, team.pk) is not None:
            raise NotBucketable("the project's events retention moves which rows a stored bucket may hold")
        grid = checked.grid(team.timezone_info)
        started = now()
        date_range = query.query["filters"].get("dateRange")
        if date_range is None:
            raise NotBucketable("a bucketed range needs a start")
        resolved = resolve_date_range(HogQLFilters(dateRange=DateRange(**date_range)), team, now=started)
        if resolved.date_from is None:
            raise NotBucketable("a bucketed range needs a start")
        date_to = UNBOUNDED_RANGE_END if resolved.date_to is None else resolved.date_to
        if resolved.date_to_inclusive:
            date_to += timedelta(microseconds=1)
        # Planned without a range, so the key is the same whatever range a panel shows, and still carries the
        # property filters, timezone, modifiers, variables and this user's access restrictions.
        range_free = {key: value for key, value in query.query["filters"].items() if key != "dateRange"}
        planned = plan_query_dict(
            team,
            {**query.query, "filters": range_free},
            dashboard_filters_json=None,
            variables_override_json=query.variables,
            limit_context=_limit_context(query.query),
            user=self._user,
            user_access_control=self._access_control,
            allow_raw_results=False,
        )
        if planned is None:
            raise NotBucketable("the query does not plan")
        key = store_key(team.pk, planned.cache_key, grid)
        limit_context = planned.query_runner.limit_context or LimitContext.QUERY
        # As HogQL prints it: its own LIMIT, held to the context's maximum.
        row_cap = None if checked.limit is None else min(checked.limit, get_max_limit_for_context(limit_context))
        limit = get_default_limit_for_context(limit_context) if row_cap is None else row_cap
        fetch_span = partial(_fetch_span, team, self._user, self._access_control, self._dashboard_id, query, query_id)
        first_run = True

        def fetch(start: datetime, end: datetime) -> SpanRows:
            nonlocal first_run
            if first_run:
                first_run = False
                return fetch_span(start, end)
            if not self._take_extra_span_run():
                raise NotBucketable("the batch has used its budget of extra bucket runs")
            return self._charged(fetch_span, start, end)

        answer = assemble(
            query=checked,
            grid=grid,
            date_from=resolved.date_from,
            date_to=date_to,
            now=started,
            store=BucketStore(key, team_id=team.pk),
            fetch=fetch,
            limit=limit,
            row_cap=row_cap,
            deleted_through=self._latest_deletion(),
        )
        BUCKETED_RUNS.labels(outcome="far" if answer.far else "served").inc()
        maybe_shadow_check(
            answer=answer,
            grid=grid,
            query=checked,
            date_from=resolved.date_from,
            date_to=date_to,
            now=started,
            fetch=partial(
                self._charged,
                partial(_fetch_span, team, self._user, self._access_control, self._dashboard_id, query, None),
            ),
            store_key=key,
            on_done=connections.close_all,
        )
        result = {
            "results": answer.rows,
            "columns": answer.columns,
            "types": answer.types,
            "hasMore": answer.has_more,
            "limit": limit,
            "is_cached": False,
            "cache_key": key,
            "last_refresh": started,
        }
        self._shapes.pop(index, None)
        line = _result_line(index, result, hit=False, stale=False, shape=shape, ms=(monotonic() - timer) * 1000)
        if "result" in line:
            line["result"]["provenance"] = {**line["result"]["provenance"], **provenance(answer, grid)}
        return line

    def _charged(self, fetch: Callable[[datetime, datetime], SpanRows], start: datetime, end: datetime) -> SpanRows:
        """A run beyond the one each query was admitted with holds its own share of the user's and organization's
        query budget while it runs, and is refused when they have no room."""
        if not _reserve_queries(self._shares, 1):
            raise NotBucketable("the query budget has no room for another bucket run")
        try:
            return fetch(start, end)
        finally:
            _release_queries(self._shares, 1)

    def _take_extra_span_run(self) -> bool:
        with self._bucket_lock:
            if self._extra_span_runs <= 0:
                return False
            self._extra_span_runs -= 1
            return True

    def _latest_deletion(self) -> Optional[datetime]:
        """When the team's latest event deletion was verified, read once per batch. Only deletions newer than the
        oldest store that can still be read matter."""
        with self._bucket_lock:
            if self._deleted_through is not None:
                return self._deleted_through[0]
        latest = AsyncDeletion.objects.filter(
            team_id=self._team.pk, delete_verified_at__gt=now() - MAX_STORE_AGE
        ).aggregate(latest=Max("delete_verified_at"))["latest"]
        with self._bucket_lock:
            self._deleted_through = (latest,)
        return latest

    def _run_logql(
        self, index: int, item: QueryBatchInput, budget: Optional[BudgetSpec], query_id: str
    ) -> dict[str, Any]:
        shape = self._shapes.pop(index, None)
        if self._cancelled or shape is None:
            return {"i": index, "error": _FAILED}
        started = monotonic()
        try:
            with observability.phase("execute"):
                response = run_logql(
                    team=self._team,
                    logql=item.target.query,
                    date_from=telemetry_range(item).date_from,
                    date_to=telemetry_range(item).date_to,
                    min_interval=item.interval,
                    max_data_points=item.max_data_points,
                    budget=budget,
                    cancelled=self._logql_cancelled,
                )
        except Exception as e:
            self._report_logql_executed(query_id, started, has_error=True)
            return _error_line(index, e, team=self._team)
        self._report_logql_executed(query_id, started, has_error=False)
        return _result_line(index, response, hit=False, stale=False, shape=shape, ms=(monotonic() - started) * 1000)

    def _report_logql_executed(self, query_id: str, started: float, *, has_error: bool) -> None:
        # LogQL has no query runner to send `query executed`, so the batch sends it, with the runner's core fields.
        # A reporting failure must not escape: `_work` would never queue the item's line, and its panel would wait out
        # the batch deadline.
        try:
            report_user_or_team_action(
                "query executed",
                {
                    "query_type": "LogQLQuery",
                    "query_id": query_id,
                    "dashboard_id": self._dashboard_id,
                    "cache_hit": False,
                    "has_error": has_error,
                    "response_time_ms": round((monotonic() - started) * 1000),
                },
                user=self._user,
                team=self._team,
                organization=self._team.organization,
            )
        except Exception as e:
            capture_exception(e)

    def _emit(self, line: tuple[int, bytes]) -> None:
        if self._is_cancelled():
            return
        if self._loop is None or self._async_queue is None:
            self._queue.put(line)
            return
        try:
            self._loop.call_soon_threadsafe(self._async_queue.put_nowait, line)
        except RuntimeError:
            pass

    def _consumed(self, size: int) -> None:
        self._unread.release()
        with self._unread_space:
            self._unread_bytes -= size
            self._unread_space.notify_all()

    def _is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def _work(self, index: int, query: ResolvedQuery | QueryBatchInput, query_id: str) -> None:
        try:
            with self._lock:
                if self._cancelled:
                    return
                self._active.add(query_id)
            with (
                self._trace.target(
                    self._targets[index], query_id, None if isinstance(query, QueryBatchInput) else query.query
                ) as target,
                tags_context(team_id=self._team.pk, client_query_id=query_id, traceparent=self._traceparent),
            ):
                if isinstance(query, QueryBatchInput):
                    line = self._run_logql(index, query, self._logql_budget, query_id)
                elif index in self._bucketed:
                    line = self._run_bucketed(index, query, query_id)
                else:
                    line = self._run(index, query, query_id)
                index, data = line["i"], self._encode(line)
                if len(data) > MAX_UNREAD_BYTES:
                    line = {"i": index, "error": _TOO_LARGE}
                    data = self._encode(line)
                target.finish(line, cancelled=self._is_cancelled())
                del line
            # Waits while the client is behind, so a slow reader holds a few results and a bounded number of bytes,
            # not every finished one. One result is always let through, however large, so the batch cannot stall.
            while not self._unread.acquire(timeout=1.0):
                if self._is_cancelled():
                    return
            with self._unread_space:
                while self._unread_bytes > 0 and self._unread_bytes + len(data) > MAX_UNREAD_BYTES:
                    if self._is_cancelled():
                        return
                    self._unread_space.wait(timeout=1.0)
                self._unread_bytes += len(data)
            self._emit((index, data))
        finally:
            with self._lock:
                self._active.discard(query_id)
                if self._cancelled and not self._active:
                    self._idle.set()
            connections.close_all()

    def _start(self) -> bool:
        if not self._jobs:
            return True
        unsubmitted = 0
        try:
            # Under the lock, so the watchdog's `_close` sees either no admission or one with all of its futures.
            with self._lock:
                if self._closed:
                    return False
                granted = _reserve_queries(self._shares, len(self._jobs))
                if not granted:
                    return False
                self._admitted = _admit_batch(self._shares)
                if not self._admitted:
                    _release_queries(self._shares, granted)
                    return False
                self._jobs, self._overflow = self._jobs[:granted], self._jobs[granted:]
                unsubmitted = granted
                self._pool = ThreadPoolExecutor(
                    max_workers=WORKERS_PER_BATCH, thread_name_prefix="dashboard-query-batch"
                )
                for index, query_id, query in self._jobs:
                    future = self._pool.submit(self._context.copy().run, self._work, index, query, query_id)
                    self._futures.append(future)
                    unsubmitted -= 1
                    # Run or cancelled, each query gives its share back as it ends, not when the whole batch does.
                    future.add_done_callback(partial(_query_ended, self._shares))
        except BaseException:
            # A query that was never submitted gets no done callback, so its share goes back here. `_close` cancels
            # the submitted ones and frees the batch slot.
            _release_queries(self._shares, unsubmitted)
            self._close(False)
            raise
        return True

    def _close(self, complete: bool) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cancelled = True
            self._logql_cancelled.set()
            self._shapes.clear()
            self._databases.clear()
            active = tuple(self._active)
            admitted, self._admitted = self._admitted, False
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
        if admitted:
            for future in self._futures:
                future.cancel()
            # A running query keeps its thread after a disconnect, so the slot is freed when the last one ends.
            remaining = [future for future in self._futures if not future.done()]
            if not remaining:
                _release_batch(self._shares)
            else:
                pending = [len(remaining)]
                counter_lock = Lock()
                shares = self._shares

                def done(_future: Future[None]) -> None:
                    with counter_lock:
                        pending[0] -= 1
                        last = pending[0] == 0
                    if last:
                        _release_batch(shares)

                for future in remaining:
                    future.add_done_callback(done)
        # After the slot is arranged, so a thread that cannot start leaves the slot to be freed, not stranded.
        if not complete and active:
            # The client went away: stop what is still running in ClickHouse. A worker that was still planning
            # or waiting for a limiter slot sends its SQL after the first kill, so keep killing until it ends.
            Thread(
                target=self._context.copy().run,
                args=(self._cancel_until_idle, active),
                daemon=True,
                name="dashboard-query-batch-cancel",
            ).start()

    def _cancel_until_idle(self, active: tuple[str, ...]) -> None:
        deadline = monotonic() + CANCEL_WINDOW_SECONDS
        while active:
            for query_id in active:
                try:
                    with tags_context(product=Product.PRODUCT_ANALYTICS, feature=Feature.QUERY):
                        cancel_query_on_cluster(team_id=self._team.pk, client_query_id=query_id)
                except Exception:
                    logger.exception("dashboard_v2_query_batch_cancel_failed", team_id=self._team.pk)
            if monotonic() >= deadline or self._idle.wait(CANCEL_RETRY_SECONDS):
                return
            with self._lock:
                active = tuple(self._active)

    def _frame(self, index: int, body: bytes) -> bytes:
        # `body` is a line's JSON without `i`, which may be shared with other panels, so each panel's own fields are
        # spliced in front of it here.
        return b'{"i":%d,' % index + self._heads[index] + b"," + body[1:] + b"\n"

    def _encode(self, line: dict[str, Any]) -> bytes:
        return self._frame(line["i"], _render_body(line))

    def _timed_out_lines(self, pending: set[int]) -> Iterator[bytes]:
        for index in sorted(pending):
            yield self._encode({"i": index, "error": _TIMED_OUT})

    def _busy_lines(self, jobs: Sequence[tuple[int, str, ResolvedQuery | QueryBatchInput]]) -> Iterator[bytes]:
        message = _TIMED_OUT if self._closed else _BUSY
        for index, _query_id, _query in jobs:
            observability.count_answer(self._languages[index], error=True)
            yield self._encode({"i": index, "error": message})

    def _trace_start(self) -> None:
        self._trace.start(targets=len(self._heads), admission_wait_ms=self._admission_wait_ms)

    def stream(self) -> Iterator[bytes]:
        self._trace_start()
        complete = False
        try:
            for chunk in self._stream():
                self._trace.line(chunk, self._heads)
                for piece in _slices(chunk):
                    yield piece
                    self._pulled()
            complete = True
        finally:
            self._trace.end(complete=complete)
            self._watchdog.cancel()
            self.ready = []
            self._open.release()

    async def astream(self) -> AsyncIterator[bytes]:
        task = asyncio.current_task()
        if task is not None:
            with self._lock:
                self._response = (asyncio.get_running_loop(), task)
                expired = self._expired
            # The watchdog fired before the stream started, so it found no response to end.
            if expired:
                self._end_response()
        body = self._astream()
        self._trace_start()
        complete = False
        try:
            async for chunk in body:
                self._trace.line(chunk, self._heads)
                for piece in _slices(chunk):
                    yield piece
                    self._pulled()
            complete = True
        finally:
            self._trace.end(complete=complete)
            # Cleared first, so a cancel scheduled by the watchdog cannot reach the request task after the stream ends.
            with self._lock:
                self._response = None
            self._watchdog.cancel()
            await body.aclose()
            self.ready = []
            self._open.release()

    def _stream(self) -> Iterator[bytes]:
        yield from self._ready_lines()
        self._dispatch_refreshes()
        if not self._start():
            yield from self._busy_lines(self._jobs)
            return
        complete = False
        pending = {index for index, _query_id, _query in self._jobs}
        try:
            # Inside the `try`, so a client that leaves during these lines still frees the run slot.
            yield from self._busy_lines(self._overflow)
            while pending:
                if monotonic() >= self._deadline:
                    yield from self._timed_out_lines(pending)
                    return
                try:
                    line = self._queue.get(timeout=HEARTBEAT_SECONDS)
                except Empty:
                    # Proxies close a response that sends nothing for a while, which would end the batch early.
                    yield b"\n"
                    continue
                index, data = line
                pending.discard(index)
                yield data
                self._consumed(len(data))
            complete = True
        finally:
            self._close(complete)

    async def _astream(self) -> AsyncGenerator[bytes]:
        for chunk in self._ready_lines():
            yield chunk
        self._dispatch_refreshes()
        self._loop = asyncio.get_running_loop()
        self._async_queue = asyncio.Queue()
        if not self._start():
            for chunk in self._busy_lines(self._jobs):
                yield chunk
            return
        complete = False
        pending = {index for index, _query_id, _query in self._jobs}
        try:
            for chunk in self._busy_lines(self._overflow):
                yield chunk
            while pending:
                if monotonic() >= self._deadline:
                    for chunk in self._timed_out_lines(pending):
                        yield chunk
                    return
                try:
                    line = await asyncio.wait_for(self._async_queue.get(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield b"\n"
                    continue
                index, data = line
                pending.discard(index)
                yield data
                self._consumed(len(data))
            complete = True
        finally:
            # A thread of its own: cancelling on the cluster blocks, and slow queries can fill the loop's executor.
            Thread(target=self._close, args=(complete,), daemon=True, name="dashboard-query-batch-close").start()
