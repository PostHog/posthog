import copy
import time
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Any, Optional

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
    from products.warehouse_sources.backend.facade.models import DataWarehouseTable

logger = structlog.get_logger(__name__)

# A fingerprint match is what proves an entry current. The TTL only bounds how long a process holds
# rows that no request reads, and limits the damage of a write the fingerprint cannot see.
WAREHOUSE_ROWS_CACHE_TTL_SECONDS = 300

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

    @property
    def weight(self) -> int:
        return 1 + len(self.saved_queries) + len(self.joins) + len(self.expressions) + len(self.tables)


@frozen
class WarehouseRowsResult:
    rows: WarehouseRows
    # True when other requests can hold the same row objects, so the caller must not write to them.
    shared: bool


@frozen
class WarehouseRowsCacheKey:
    team_id: int
    # Expressions are fetched under this id, so an entry for one parent never answers for another.
    canonical_team_id: int


@frozen
class _Entry:
    fingerprint: "Fingerprint"
    rows: WarehouseRows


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
    getsizeof=lambda entry: entry.rows.weight,
)
# cachetools caches are not thread-safe; the lock guards threaded WSGI/Celery workers.
_cache_lock = threading.Lock()


class _InflightFetch:
    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        # Stays None when the owner's fetch raised, so waiters fetch for themselves.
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

    row_hash = "coalesce(sum(hashtextextended(r.xmin::text || r.ctid::text, 0)::numeric), 0)"
    team_id = column(table, "team")
    inputs = {
        "warehouse_table": f"{table.db_table} AS r WHERE r.{team_id} = %(team_id)s",
        # A view's backing table can belong to another team.
        "saved_query_table": f"{table.db_table} AS r WHERE r.id IN (SELECT table_id FROM team_saved_queries)",
        # The fetch loads schemas by table id alone, so a schema row of another team counts too.
        "external_data_schema": (
            f"{schema.db_table} AS r WHERE r.{column(schema, 'team')} = %(team_id)s"
            f" OR r.{column(schema, 'table')} IN (SELECT id FROM team_tables)"
        ),
        "external_data_source": (
            f"{source.db_table} AS r WHERE r.{column(source, 'team')} = %(team_id)s"
            " OR r.id IN (SELECT external_data_source_id FROM team_tables)"
        ),
        "revenue_analytics_config": (
            f"{revenue_config.db_table} AS r WHERE r.{column(revenue_config, 'external_data_source')} IN"
            f" (SELECT id FROM {source.db_table} WHERE {column(source, 'team')} = %(team_id)s"
            " UNION SELECT external_data_source_id FROM team_tables)"
        ),
        "credential": (
            f"{credential.db_table} AS r WHERE r.{column(credential, 'team')} = %(team_id)s"
            " OR r.id IN (SELECT credential_id FROM team_tables)"
            f" OR r.id IN (SELECT {column(table, 'credential')} FROM {table.db_table}"
            " WHERE id IN (SELECT table_id FROM team_saved_queries))"
        ),
        "saved_query": f"{saved_query.db_table} AS r WHERE r.{column(saved_query, 'team')} = %(team_id)s",
        "managed_viewset": (
            f"{managed_viewset.db_table} AS r WHERE r.{column(managed_viewset, 'team')} = %(team_id)s"
            " OR r.id IN (SELECT managed_viewset_id FROM team_saved_queries)"
        ),
        "join": f"{join.db_table} AS r WHERE r.{column(join, 'team')} = %(team_id)s",
        "expression": f"{expression.db_table} AS r WHERE r.{column(expression, 'team')} = %(canonical_team_id)s",
    }
    ctes = (
        "WITH team_tables AS ("
        f"SELECT id, {column(table, 'credential')} AS credential_id,"
        f" {column(table, 'external_data_source')} AS external_data_source_id"
        f" FROM {table.db_table} WHERE {team_id} = %(team_id)s"
        "), team_saved_queries AS ("
        f"SELECT {column(saved_query, 'table')} AS table_id,"
        f" {column(saved_query, 'managed_viewset')} AS managed_viewset_id"
        f" FROM {saved_query.db_table} WHERE {column(saved_query, 'team')} = %(team_id)s"
        ")"
    )
    selects = " UNION ALL ".join(
        f"SELECT '{name}' AS input, count(*) AS row_count, {row_hash} AS row_hash FROM {source_sql}"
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


@contextmanager
def _one_snapshot(alias: str) -> Iterator[None]:
    """Run the block in one REPEATABLE READ transaction, so the fingerprint and the fetch read one snapshot.

    A transaction also keeps every statement on one server connection under pgbouncer transaction pooling.
    """
    with transaction.atomic(using=alias):
        with connections[alias].cursor() as cursor:
            # Postgres accepts this only as the transaction's first statement.
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        # The fetch reads through default managers, which route by model rather than by this block.
        if database_alias() != alias:
            raise RuntimeError(f"warehouse models no longer route to {alias}")
        yield


def fingerprint(team: "Team", *, alias: str) -> Fingerprint:
    with connections[alias].cursor() as cursor:
        cursor.execute(
            fingerprint_sql(),
            {"team_id": team.pk, "canonical_team_id": team.parent_team_id or team.pk},
        )
        rows = cursor.fetchall()
    return tuple(sorted((str(name), int(count), Decimal(row_hash)) for name, count, row_hash in rows))


def _record(mode: WarehouseRowsCacheMode, result: str) -> None:
    WAREHOUSE_ROWS_CACHE_EVENTS.labels(mode=mode.value, result=result).inc()


def record_bypass(mode: WarehouseRowsCacheMode) -> None:
    if mode != WarehouseRowsCacheMode.OFF:
        _record(mode, "bypass")


def get_warehouse_rows(
    team: "Team",
    fetch: Callable[[], WarehouseRows],
    *,
    mode: WarehouseRowsCacheMode,
) -> WarehouseRowsResult:
    """The team's warehouse rows, from the cache when its fingerprint still matches the database."""
    if mode == WarehouseRowsCacheMode.OFF:
        return WarehouseRowsResult(rows=fetch(), shared=False)
    alias = database_alias()
    if alias is None:
        record_bypass(mode)
        return WarehouseRowsResult(rows=fetch(), shared=False)
    if connections[alias].in_atomic_block:
        # An enclosing transaction has already run its first statement, so its isolation level is fixed.
        record_bypass(mode)
        return WarehouseRowsResult(rows=fetch(), shared=False)
    key = WarehouseRowsCacheKey(team_id=team.pk, canonical_team_id=team.parent_team_id or team.pk)
    if mode == WarehouseRowsCacheMode.SHADOW:
        return WarehouseRowsResult(rows=_shadow(team, key, fetch, alias=alias), shared=False)
    return _serve(team, key, fetch, alias=alias)


def _serve(
    team: "Team", key: WarehouseRowsCacheKey, fetch: Callable[[], WarehouseRows], *, alias: str
) -> WarehouseRowsResult:
    mode = WarehouseRowsCacheMode.ON
    with _one_snapshot(alias):
        current = fingerprint(team, alias=alias)
        flight_key = (key, current)
        while True:
            with _cache_lock:
                entry = _cache.get(key)
                if entry is not None and entry.fingerprint == current:
                    _record(mode, "hit")
                    return WarehouseRowsResult(rows=entry.rows, shared=True)
                flight = _inflight_fetches.get(flight_key)
                is_owner = flight is None
                if is_owner:
                    flight = _InflightFetch()
                    _inflight_fetches[flight_key] = flight
            assert flight is not None

            if not is_owner:
                flight.done.wait()
                if flight.result is not None:
                    _record(mode, "hit")
                    return WarehouseRowsResult(rows=flight.result, shared=True)
                # The owner's fetch raised; loop so this request fetches for itself.
                continue

            try:
                rows = fetch()
                flight.result = rows
                if rows.weight <= WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT:
                    with _cache_lock:
                        _cache[key] = _Entry(fingerprint=current, rows=rows)
            finally:
                # Waiters must always wake and the flight must always leave the registry, whatever raised.
                with _cache_lock:
                    _inflight_fetches.pop(flight_key, None)
                flight.done.set()
            _record(mode, "miss")
            return WarehouseRowsResult(rows=rows, shared=True)


def _shadow(
    team: "Team", key: WarehouseRowsCacheKey, fetch: Callable[[], WarehouseRows], *, alias: str
) -> WarehouseRows:
    mode = WarehouseRowsCacheMode.SHADOW
    with _one_snapshot(alias):
        current = fingerprint(team, alias=alias)
        with _cache_lock:
            entry = _cache.get(key)
        rows = fetch()
    if entry is not None and entry.fingerprint == current:
        differing = first_difference(entry.rows, rows)
        if differing is None:
            _record(mode, "hit_match")
        else:
            _record(mode, "hit_mismatch")
            logger.warning("hogql_warehouse_rows_cache_mismatch", team_id=team.pk, model=differing)
        return rows
    if rows.weight <= WAREHOUSE_ROWS_CACHE_MAX_ENTRY_WEIGHT:
        # The request builds from `rows`, and a schema serialization can then write prefetched
        # relations onto them. The cache keeps its own copy so that later comparisons read clean rows.
        stored = copy.deepcopy(rows)
        with _cache_lock:
            _cache[key] = _Entry(fingerprint=current, rows=stored)
    _record(mode, "miss")
    return rows


def _field_values(row: Optional["Model"]) -> tuple[tuple[str, Any], ...] | None:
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


def _snapshot_tables(tables: Iterable["DataWarehouseTable"]) -> list[Any]:
    return [
        (
            _field_values(table),
            _field_values(_attached(table, "external_data_source")),
            _field_values(_attached(table, "credential")),
            [_field_values(schema) for schema in table.__dict__.get("_active_external_data_schemas") or []],
        )
        for table in tables
    ]


def _snapshot_saved_queries(saved_queries: Sequence["DataWarehouseSavedQuery"]) -> list[Any]:
    snapshot = []
    for saved_query in saved_queries:
        table = _attached(saved_query, "table")
        snapshot.append(
            (
                _field_values(saved_query),
                _snapshot_tables([table]) if table is not None else None,  # type: ignore[list-item]
                _field_values(_attached(saved_query, "managed_viewset")),
            )
        )
    return snapshot


def first_difference(cached: WarehouseRows, fresh: WarehouseRows) -> str | None:
    """The name of the first model whose rows differ between two fetches, or None when they agree.

    Compares every loaded field of every row and of each relation the fetch attaches, which covers
    each value the build reads.
    """
    comparisons: list[tuple[str, Callable[[WarehouseRows], Any]]] = [
        ("DataWarehouseSavedQuery", lambda rows: _snapshot_saved_queries(rows.saved_queries)),
        ("DataWarehouseSavedQuery.endpoint", lambda rows: [sq.pk for sq in rows.endpoint_saved_queries]),
        ("DataWarehouseJoin", lambda rows: [_field_values(join) for join in rows.joins]),
        ("DataWarehouseExpression", lambda rows: [_field_values(expression) for expression in rows.expressions]),
        ("DataWarehouseTable", lambda rows: _snapshot_tables(rows.tables)),
        ("DataWarehouseTable.backing", lambda rows: sorted(str(table_id) for table_id in rows.backing_table_ids)),
    ]
    for model_name, snapshot in comparisons:
        if snapshot(cached) != snapshot(fresh):
            return model_name
    return None
