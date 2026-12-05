import copy
import time
import threading
import dataclasses
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Optional

from django.conf import settings
from django.db import connections, transaction
from django.db.models import Field

import structlog
from cachetools import TTLCache
from prometheus_client import Counter

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from uuid import UUID

    from django.db.models import Model
    from django.db.models.options import Options

    from posthog.models.team.team import Team

    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
    from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin
    from products.warehouse_sources.backend.facade.contracts import RevenueSource
    from products.warehouse_sources.backend.facade.models import DataWarehouseTable

logger = structlog.get_logger(__name__)

# A fingerprint match proves freshness. The TTL bounds reuse, and expired rows can stay in memory until cache maintenance.
WAREHOUSE_ROWS_CACHE_TTL_SECONDS = 300
WAREHOUSE_ROWS_CACHE_WAIT_SECONDS = 1.0

# Bounded by row count, like the editor-assist sources cache, because one team's catalog can be
# orders of magnitude larger than another's. A team over the per-entry limit is never stored.
WAREHOUSE_ROWS_CACHE_WEIGHT_BUDGET = 16_384
WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT = 4_096

WAREHOUSE_ROWS_CACHE_EVENTS = Counter(
    "hogql_database_warehouse_rows_cache_total",
    "Lookups in the fingerprint-validated cache of a team's warehouse rows, by cache mode and outcome.",
    labelnames=["mode", "result"],
)


class WarehouseRowsCacheMode(StrEnum):
    OFF = "off"
    # Builds from a fresh fetch as with OFF, and compares the cache with that fetch.
    SHADOW = "shadow"
    ON = "on"


def warehouse_rows_cache_mode() -> WarehouseRowsCacheMode:
    try:
        return WarehouseRowsCacheMode(settings.HOGQL_WAREHOUSE_ROWS_CACHE_MODE)
    except ValueError:
        return WarehouseRowsCacheMode.OFF


@frozen
class WarehouseRows:
    """A team's warehouse catalog rows, as Database._fetch_warehouse_rows loads them.

    The rows come with every relation the build reads already attached, so a build from them runs no
    query. Rows from the cache are shared by concurrent requests: nothing may write to them.
    """

    # Every live saved query. Each request applies the managed-viewsets flag itself.
    saved_queries: tuple["DataWarehouseSavedQuery", ...]
    endpoint_saved_queries: tuple["DataWarehouseSavedQuery", ...]
    joins: tuple["DataWarehouseJoin", ...]
    expressions: tuple["DataWarehouseExpression", ...]
    tables: tuple["DataWarehouseTable", ...]
    backing_table_ids: frozenset["UUID"]
    # Every live source of a type revenue analytics supports, with its revenue settings. None when the fetch
    # skipped them or failed to read them: the build then reads them itself.
    revenue_sources: tuple["RevenueSource", ...] | None = None

    @property
    def weight(self) -> int:
        """Conservatively count shared related rows at each reference to avoid tracking object identity."""
        return (
            1
            + len(self.joins)
            + len(self.expressions)
            + sum(1 + len(source.schemas) for source in self.revenue_sources or ())
            + sum(_table_weight(table) for table in self.tables)
            + sum(
                1 + int(_attached(query, "managed_viewset") is not None) + _table_weight(_attached(query, "table"))
                for query in self.saved_queries
            )
        )


@frozen
class WarehouseRowsCacheKey:
    team_id: int
    # Expressions are fetched under this id, so an entry for one parent never answers for another.
    canonical_team_id: int


@frozen
class _Entry:
    fingerprint: "Fingerprint"
    rows: WarehouseRows
    weight: int


# One (input, row count, sum of row-version hashes) triple per input, sorted by input name.
type Fingerprint = tuple[tuple[str, int, Decimal], ...]

# Indirection so tests can advance the cache clock without waiting out the TTL.
_time_source: Callable[[], float] = time.monotonic


def _cache_timer() -> float:
    return _time_source()


_cache: TTLCache[WarehouseRowsCacheKey, _Entry] = TTLCache(
    maxsize=WAREHOUSE_ROWS_CACHE_WEIGHT_BUDGET,
    ttl=WAREHOUSE_ROWS_CACHE_TTL_SECONDS,
    timer=_cache_timer,
    getsizeof=lambda entry: entry.weight,
)
# cachetools caches are not thread-safe; the lock guards threaded WSGI/Celery workers.
_cache_lock = threading.Lock()


class _InflightFetch:
    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: WarehouseRows | None = None


# Keyed on the fingerprint as well as the team: a request that has just committed a write computes
# a new fingerprint, so it never waits for, and never consumes, a fetch that started before the write.
_inflight_fetches: dict[tuple[WarehouseRowsCacheKey, "Fingerprint"], _InflightFetch] = {}


def clear_warehouse_rows_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _inflight_fetches.clear()


@cache
def fingerprint_sql() -> str:
    """One statement that changes whenever a row the warehouse fetch reads is inserted, updated or deleted.

    Each UPDATE writes a new row version with a new (xmin, ctid) pair, and a DELETE or INSERT changes
    the count. Every write path changes these: ORM saves, queryset updates, bulk writes, raw SQL and
    migrations. Soft-deleted rows stay in, so an undelete also changes the fingerprint.
    """
    # Function-local: keeps the Django models off this module's import path, as in database.py.
    from products.data_modeling.backend.facade.models import (  # noqa: PLC0415
        DataWarehouseManagedViewSet,
        DataWarehouseSavedQuery,
    )
    from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin  # noqa: PLC0415
    from products.warehouse_sources.backend.facade.models import (  # noqa: PLC0415
        DataWarehouseCredential,
        DataWarehouseTable,
        ExternalDataSchema,
        ExternalDataSource,
    )

    def column(meta: "Options", field: str) -> str:
        model_field = meta.get_field(field)
        assert isinstance(model_field, Field) and model_field.column is not None
        return model_field.column

    # Table names are trusted: they come from Django model metadata.
    table = DataWarehouseTable._meta
    schema = ExternalDataSchema._meta
    source = ExternalDataSource._meta
    # ExternalDataSource's default manager joins this one-to-one row into every source it loads.
    revenue_config_model = ExternalDataSource._meta.get_field("revenue_analytics_config").related_model
    assert isinstance(revenue_config_model, type)
    revenue_config = revenue_config_model._meta
    credential = DataWarehouseCredential._meta
    saved_query = DataWarehouseSavedQuery._meta
    managed_viewset = DataWarehouseManagedViewSet._meta
    join = DataWarehouseJoin._meta
    expression = DataWarehouseExpression._meta

    row_hash = "coalesce(sum(hashtextextended(row_xmin::text || row_ctid::text, 0)::numeric), 0)"
    team_id = column(table, "team")

    def team_ids(meta: "Options") -> str:
        return f"(SELECT id FROM {meta.db_table} WHERE {column(meta, 'team')} = %(team_id)s LIMIT %(row_limit)s)"

    # A row can match both the team and a foreign-key path. Deduplicate IDs before hashing so
    # each row counts once and PostgreSQL can use the indexes for each path.
    def rows_for_ids(meta: "Options", candidates: str) -> str:
        return f"{meta.db_table} AS r JOIN ({candidates}) AS matching ON r.id = matching.id"

    source_ids = f"{team_ids(source)} UNION SELECT external_data_source_id FROM team_tables"
    inputs = {
        "warehouse_table": f"{table.db_table} AS r WHERE r.{team_id} = %(team_id)s",
        # A view's backing table can belong to another team.
        "saved_query_table": f"{table.db_table} AS r WHERE r.id IN (SELECT table_id FROM team_saved_queries)",
        # The fetch loads schemas by table id alone, so a schema row of another team counts too.
        "external_data_schema": rows_for_ids(
            schema,
            f"{team_ids(schema)} UNION (SELECT s.id FROM team_tables AS tt"
            f" JOIN {schema.db_table} AS s ON s.{column(schema, 'table')} = tt.id LIMIT %(row_limit)s)",
        ),
        "external_data_source": rows_for_ids(source, source_ids),
        "revenue_analytics_config": (
            f"{revenue_config.db_table} AS r WHERE r.{column(revenue_config, 'external_data_source')} IN ({source_ids})"
        ),
        "credential": rows_for_ids(
            credential,
            f"{team_ids(credential)} UNION SELECT credential_id FROM team_tables"
            f" UNION SELECT t.{column(table, 'credential')} FROM team_saved_queries AS sq"
            f" JOIN {table.db_table} AS t ON t.id = sq.table_id",
        ),
        "saved_query": f"{saved_query.db_table} AS r WHERE r.{column(saved_query, 'team')} = %(team_id)s",
        "managed_viewset": rows_for_ids(
            managed_viewset,
            f"{team_ids(managed_viewset)} UNION SELECT managed_viewset_id FROM team_saved_queries",
        ),
        "join": f"{join.db_table} AS r WHERE r.{column(join, 'team')} = %(team_id)s",
        "expression": f"{expression.db_table} AS r WHERE r.{column(expression, 'team')} = %(canonical_team_id)s",
    }
    ctes = (
        "WITH team_tables AS MATERIALIZED ("
        f"SELECT id, {column(table, 'credential')} AS credential_id,"
        f" {column(table, 'external_data_source')} AS external_data_source_id"
        f" FROM {table.db_table} WHERE {team_id} = %(team_id)s LIMIT %(row_limit)s"
        "), team_saved_queries AS MATERIALIZED ("
        f"SELECT {column(saved_query, 'table')} AS table_id,"
        f" {column(saved_query, 'managed_viewset')} AS managed_viewset_id"
        f" FROM {saved_query.db_table} WHERE {column(saved_query, 'team')} = %(team_id)s LIMIT %(row_limit)s"
        ")"
    )
    # A truncated root is also counted as its own input, so its dependent paths cannot yield
    # a cacheable fingerprint. Each branch includes one extra row to distinguish the boundary.
    selects = " UNION ALL ".join(
        f"SELECT '{name}' AS input, count(*) AS row_count, {row_hash} AS row_hash FROM"
        f" (SELECT r.xmin AS row_xmin, r.ctid AS row_ctid FROM {source_sql} LIMIT %(row_limit)s) AS versions"
        for name, source_sql in inputs.items()
    )
    return f"{ctes} {selects}"


def database_alias() -> str | None:
    """The one database every fingerprinted model reads from, or None when they read from several.

    The fingerprint and the fetch must run in one transaction, so every model they read has to route
    to one database.
    """
    # Function-local, like the models: the facades pull in their products' models.
    from products.data_modeling.backend.facade.api import saved_query_read_db_alias  # noqa: PLC0415
    from products.data_tools.backend.facade.api import warehouse_joins_and_expressions_read_db_alias  # noqa: PLC0415
    from products.warehouse_sources.backend.facade.api import warehouse_catalog_read_db_alias  # noqa: PLC0415

    aliases = {
        warehouse_catalog_read_db_alias(),
        saved_query_read_db_alias(),
        warehouse_joins_and_expressions_read_db_alias(),
    }
    if len(aliases) != 1 or None in aliases:
        return None
    return aliases.pop()


class _OversizedFingerprint(Exception):
    """The fingerprint hit a row limit, so the catalog has to be fetched without caching."""


class _CacheSetupError(RuntimeError):
    """A cache-only failure that requires leaving the snapshot before fetching fresh rows."""


@contextmanager
def _one_snapshot(alias: str) -> Iterator[None]:
    """Run the block in one REPEATABLE READ transaction, so the fingerprint and the fetch read one snapshot.

    A transaction also keeps every statement on one server connection under pgbouncer transaction pooling.
    """
    with ExitStack() as stack:
        try:
            stack.enter_context(transaction.atomic(using=alias))
            with connections[alias].cursor() as cursor:
                # Postgres accepts this only as the transaction's first statement.
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # The fetch reads through default managers, which route by model rather than by this block.
            if database_alias() != alias:
                raise RuntimeError(f"warehouse models no longer route to {alias}")
        except Exception as error:
            raise _CacheSetupError from error
        yield


def fingerprint(team: "Team", *, alias: str) -> Fingerprint | None:
    with connections[alias].cursor() as cursor:
        cursor.execute(
            fingerprint_sql(),
            {
                "team_id": team.pk,
                "canonical_team_id": team.parent_team_id or team.pk,
                "row_limit": WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT + 1,
            },
        )
        rows = cursor.fetchall()
    if any(count > WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT for _, count, _ in rows):
        return None
    return tuple(sorted((str(name), int(count), Decimal(row_hash)) for name, count, row_hash in rows))


def _cache_fingerprint(team: "Team", *, alias: str) -> Fingerprint:
    try:
        current = fingerprint(team, alias=alias)
    except Exception as error:
        raise _CacheSetupError from error
    if current is None:
        raise _OversizedFingerprint
    return current


def _record(mode: WarehouseRowsCacheMode, result: str) -> None:
    WAREHOUSE_ROWS_CACHE_EVENTS.labels(mode=mode.value, result=result).inc()


def record_bypass(mode: WarehouseRowsCacheMode) -> None:
    if mode != WarehouseRowsCacheMode.OFF:
        _record(mode, "bypass")


def _record_error(mode: WarehouseRowsCacheMode, error: BaseException) -> None:
    _record(mode, "error")
    logger.warning("hogql_warehouse_rows_cache_error", mode=mode.value, error_type=type(error).__name__)


def get_warehouse_rows(
    team: "Team",
    fetch: Callable[[], WarehouseRows],
    *,
    mode: WarehouseRowsCacheMode,
) -> WarehouseRows:
    """The team's warehouse rows, from the cache when its fingerprint still matches the database."""
    if mode == WarehouseRowsCacheMode.OFF:
        return fetch()
    try:
        alias = database_alias()
        can_cache = alias is not None and not connections[alias].in_atomic_block
    except Exception as error:
        _record_error(mode, error)
        return fetch()
    if alias is None or not can_cache:
        record_bypass(mode)
        return fetch()

    key = WarehouseRowsCacheKey(team_id=team.pk, canonical_team_id=team.parent_team_id or team.pk)
    try:
        if mode == WarehouseRowsCacheMode.SHADOW:
            return _shadow(team, key, fetch, alias=alias)
        return _serve(team, key, fetch, alias=alias)
    except _OversizedFingerprint:
        _record(mode, "bypass_oversized")
    except _CacheSetupError as error:
        _record_error(mode, error.__cause__ or error)
    return fetch()


def _serve(
    team: "Team", key: WarehouseRowsCacheKey, fetch: Callable[[], WarehouseRows], *, alias: str
) -> WarehouseRows:
    mode = WarehouseRowsCacheMode.ON
    deadline = time.monotonic() + WAREHOUSE_ROWS_CACHE_WAIT_SECONDS
    while True:
        result = _serve_snapshot(team, key, fetch, alias=alias)
        if isinstance(result, WarehouseRows):
            return result
        if result.done.wait(timeout=max(0.0, deadline - time.monotonic())):
            if result.result is not None:
                _record(mode, "hit")
                return result.result
            if time.monotonic() < deadline:
                continue
        _record(mode, "wait_timeout")
        return fetch()


def _serve_snapshot(
    team: "Team", key: WarehouseRowsCacheKey, fetch: Callable[[], WarehouseRows], *, alias: str
) -> WarehouseRows | _InflightFetch:
    mode = WarehouseRowsCacheMode.ON
    owned_key: tuple[WarehouseRowsCacheKey, Fingerprint] | None = None
    flight: _InflightFetch | None = None
    try:
        with _one_snapshot(alias):
            current = _cache_fingerprint(team, alias=alias)
            flight_key = (key, current)
            try:
                with _cache_lock:
                    entry = _cache.get(key)
                    if entry is not None and entry.fingerprint == current:
                        _record(mode, "hit")
                        return entry.rows
                    flight = _inflight_fetches.get(flight_key)
                    if flight is not None:
                        return flight
                    flight = _InflightFetch()
                    owned_key = flight_key
                    _inflight_fetches[flight_key] = flight
            except Exception as error:
                raise _CacheSetupError from error
            rows = fetch()

        try:
            weight = rows.weight
            if weight <= WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT:
                with _cache_lock:
                    _cache[key] = _Entry(fingerprint=current, rows=rows, weight=weight)
            _record(mode, "miss")
        except Exception as error:
            _record_error(mode, error)
        flight.result = rows
        return rows
    finally:
        if owned_key is not None and flight is not None:
            with _cache_lock:
                if _inflight_fetches.get(owned_key) is flight:
                    del _inflight_fetches[owned_key]
            flight.done.set()


def _shadow(
    team: "Team", key: WarehouseRowsCacheKey, fetch: Callable[[], WarehouseRows], *, alias: str
) -> WarehouseRows:
    mode = WarehouseRowsCacheMode.SHADOW
    with _one_snapshot(alias):
        current = _cache_fingerprint(team, alias=alias)
        try:
            with _cache_lock:
                entry = _cache.get(key)
        except Exception as error:
            raise _CacheSetupError from error
        rows = fetch()
    try:
        if entry is not None and entry.fingerprint == current:
            differing = first_difference(entry.rows, rows)
            if differing is None:
                _record(mode, "hit_match")
            else:
                _record(mode, "hit_mismatch")
                logger.warning("hogql_warehouse_rows_cache_mismatch", team_id=team.pk, model=differing)
        else:
            weight = rows.weight
            if weight <= WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT:
                stored = copy.deepcopy(rows)
                with _cache_lock:
                    _cache[key] = _Entry(fingerprint=current, rows=stored, weight=weight)
            _record(mode, "miss")
    except Exception as error:
        _record_error(mode, error)
    return rows


def _field_values(row: Optional["Model"]) -> tuple[tuple[str, object], ...] | None:
    if row is None:
        return None
    deferred = row.get_deferred_fields()
    return tuple(
        (field.attname, getattr(row, field.attname))
        for field in row._meta.concrete_fields
        if field.attname not in deferred
    )


def _attached(row: "Model", relation: str) -> Optional["Model"]:
    # Reads only what the fetch attached, so a comparison never runs a lazy query.
    related: Model | None = row._state.fields_cache.get(relation)
    return related


def _table_weight(table: Optional["Model"]) -> int:
    if table is None:
        return 0
    source = _attached(table, "external_data_source")
    return (
        1
        + len(table.__dict__.get("_active_external_data_schemas") or [])
        + int(_attached(table, "credential") is not None)
        + int(source is not None)
        + int(source is not None and _attached(source, "revenue_analytics_config") is not None)
    )


def _by_pk(rows: Iterable["Model"]) -> list["Model"]:
    # Joins, expressions and schemas are fetched unordered, and tables created in the same instant tie
    # on their created_at order, so two fetches of the same rows can differ only in order.
    return sorted(rows, key=lambda row: str(row.pk))


def _snapshot_table(table: Optional["Model"]) -> list[object] | None:
    if table is None:
        return None
    source = _attached(table, "external_data_source")
    revenue_config = _attached(source, "revenue_analytics_config") if source is not None else None
    return [
        _field_values(table),
        _field_values(source),
        _field_values(revenue_config),
        _field_values(_attached(table, "credential")),
        [_field_values(schema) for schema in _by_pk(table.__dict__.get("_active_external_data_schemas") or [])],
    ]


def _snapshot_saved_queries(saved_queries: Sequence["DataWarehouseSavedQuery"]) -> list[tuple[object, ...]]:
    return [
        (
            _field_values(saved_query),
            _snapshot_table(_attached(saved_query, "table")),
            _field_values(_attached(saved_query, "managed_viewset")),
        )
        for saved_query in saved_queries
    ]


def first_difference(cached: WarehouseRows, fresh: WarehouseRows) -> str | None:
    """The name of the first model whose rows differ between two fetches, or None when they agree.

    Compares every loaded field of every row and of each relation the fetch attaches, which covers
    each value the build reads.
    """
    comparisons: list[tuple[str, Callable[[WarehouseRows], object]]] = [
        ("DataWarehouseSavedQuery", lambda rows: _snapshot_saved_queries(rows.saved_queries)),
        ("DataWarehouseSavedQuery.endpoint", lambda rows: [sq.pk for sq in rows.endpoint_saved_queries]),
        ("DataWarehouseJoin", lambda rows: [_field_values(join) for join in _by_pk(rows.joins)]),
        (
            "DataWarehouseExpression",
            lambda rows: [_field_values(expression) for expression in _by_pk(rows.expressions)],
        ),
        ("DataWarehouseTable", lambda rows: [_snapshot_table(table) for table in _by_pk(rows.tables)]),
        ("DataWarehouseTable.backing", lambda rows: rows.backing_table_ids),
        ("RevenueSource", _snapshot_revenue_sources),
    ]
    for model_name, snapshot in comparisons:
        if snapshot(cached) != snapshot(fresh):
            if model_name == "RevenueSource" and None in (cached.revenue_sources, fresh.revenue_sources):
                # One side never read them: requests with managed viewsets on skip revenue sources.
                continue
            return model_name
    return None


def _snapshot_revenue_sources(rows: WarehouseRows) -> list["RevenueSource"] | None:
    if rows.revenue_sources is None:
        return None
    return sorted(
        (
            dataclasses.replace(source, schemas=tuple(sorted(source.schemas, key=repr)))
            for source in rows.revenue_sources
        ),
        key=lambda source: str(source.id),
    )
