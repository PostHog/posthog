"""Compute per-column data statistics for a synced warehouse table.

Runs as a fire-and-forget child workflow after a sync completes. It gives the AI agent a quantitative
profile of each column — how null-heavy it is, its value range, and the table's size — so it writes
better queries (handles/avoids null-heavy columns, bounds filters and time windows correctly).

Stats come from the Delta transaction log's per-file statistics (`num_records`, `null_count`, `min`,
`max`), aggregated across the snapshot's live files. This reads the *log*, never the data, so it is
exact, whole-table, correct for full-refresh/append/incremental-upsert (live add-actions reflect the
current files), and scales to any table size. Results land in `WarehouseColumnStatistics`, fully
system-owned and overwritten on each run. To avoid re-profiling an hourly-syncing table every hour,
a row computed within `MIN_RECOMPUTE_INTERVAL` is left alone, and a table whose Delta version has not
moved since the last computation is left alone until `MAX_RECOMPUTE_INTERVAL` has passed. A table that
only gained files since then folds the new files' stats into the stored rows instead of rescanning
every live file; any other change falls back to the full scan.
"""

import os
import json
import uuid
import dataclasses
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any

from django.conf import settings
from django.db import InterfaceError, OperationalError, close_old_connections
from django.utils import timezone

import structlog
import posthoganalytics
from temporalio import activity, workflow
from temporalio.common import RetryPolicy

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.sync import database_sync_to_async
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.db_errors import is_transient_db_error
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.heartbeat import LivenessHeartbeater as Heartbeater

from products.warehouse_sources.backend.models.column_statistics import (
    WarehouseColumnStatistics,
    clear_masked_column_bounds,
    delete_stale_column_statistics,
    stat_column_storage_key,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.models.util import clean_type
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry import (
    retry_on_operational_error,
)

logger = structlog.get_logger(__name__)

# Cap profiling to once a day per table — an hourly-syncing table doesn't need re-profiling every hour,
# and Delta-log stats only move materially over longer windows. Env-overridable for ops.
MIN_RECOMPUTE_INTERVAL = timedelta(hours=int(os.getenv("WAREHOUSE_STATS_MIN_RECOMPUTE_INTERVAL_HOURS", "24")))
# Stats derive from the Delta log at one version, so an unchanged version means unchanged stats and the
# Add-action scan (the expensive step) can be skipped. The cap still forces a recompute so a change in
# the table's registered columns, or in how stats are derived, reaches every table eventually.
MAX_RECOMPUTE_INTERVAL = timedelta(days=int(os.getenv("WAREHOUSE_STATS_MAX_RECOMPUTE_INTERVAL_DAYS", "7")))
# Each commit since the last computation is one small object-store read; past this many the full
# Add-action scan is the cheaper path again.
MAX_INCREMENTAL_COMMITS = int(os.getenv("WAREHOUSE_STATS_MAX_INCREMENTAL_COMMITS", "200"))
# Files x columns cap for the Add-action scan: Arrow holds about 12 bytes per cell, so the default is ~300 MB.
MAX_ADD_ACTION_CELLS = int(os.getenv("WAREHOUSE_STATS_MAX_ADD_ACTION_CELLS", "25000000"))

# Matches WarehouseColumnStatistics.column_name's max_length. Source column names aren't bounded this way
# (a deeply nested JSON schema can produce one far longer), so a name over the limit is trimmed with a
# content hash rather than failing the whole table's stats write.
COLUMN_NAME_DB_MAX_LENGTH = 400

# Product-analytics events — query these to track statistics volume, columns profiled, skips, and errors.
EVENT_STARTED = "data warehouse table statistics started"
EVENT_COMPLETED = "data warehouse table statistics completed"
EVENT_ERROR = "data warehouse table statistics error"


@dataclasses.dataclass(frozen=True)
class ComputeTableStatisticsInputs:
    team_id: int
    schema_id: uuid.UUID

    @property
    def properties_to_log(self) -> dict[str, Any]:
        return {"team_id": self.team_id, "schema_id": str(self.schema_id)}


def capture_statistics_event(team: Team, event: str, properties: dict[str, Any]) -> None:
    """Best-effort product-analytics capture, attributed to the team's org/project groups.

    Telemetry must never break the activity, so all failures are swallowed (and reported to Sentry).
    """
    try:
        posthoganalytics.capture(
            distinct_id=str(team.uuid),
            event=event,
            properties={**properties, "team_id": team.id},
            groups={"organization": str(team.organization_id), "project": str(team.id)},
        )
    except Exception as e:
        capture_exception(e)


def _column_type(definition: Any) -> str:
    """Source-agnostic ClickHouse type string from a `DataWarehouseTable.columns` entry.

    Handles both the dict shape (`{"clickhouse": ...}`) and the legacy plain-string shape.
    """
    if isinstance(definition, dict):
        return definition.get("clickhouse") or definition.get("hogql") or ""
    return definition or ""


@dataclasses.dataclass
class _ColumnStat:
    column_type: str
    null_count: int | None
    min_value: str | None
    max_value: str | None
    has_min_max: bool


def _arrow_extreme(values: Any, which: str) -> Any:
    """The smallest or largest non-null value of one Arrow column as a Python value, or None."""
    import pyarrow as pa  # noqa: PLC0415 — heavy dep kept off this module's flag-check import path
    import pyarrow.compute as pc  # noqa: PLC0415

    try:
        return pc.min_max(values)[which].as_py()
    except pa.ArrowNotImplementedError:
        # Arrow has no ordering for some types (list, struct), but Python can still compare their values.
        non_null = [v for v in values.to_pylist() if v is not None]
        if not non_null:
            return None
        return min(non_null) if which == "min" else max(non_null)


def _aggregate_add_action_stats(add_actions: Any, columns: dict[str, Any]) -> tuple[int, dict[str, _ColumnStat]]:
    """Aggregate the Delta log's per-file stats into per-column whole-table stats.

    `add_actions` is `DeltaTable.get_add_actions(flatten=True)` — one row per live file, with
    `num_records` and (where the log carries stats) `null_count.<col>`, `min.<col>`, `max.<col>`.
    Returns `(row_count, {column_name: _ColumnStat})`. Columns with no log stats get `has_min_max=False`.
    """
    import pyarrow as pa  # noqa: PLC0415 — heavy dep kept off this module's flag-check import path
    import pyarrow.compute as pc  # noqa: PLC0415

    # deltalake>=1.x hands back an arro3 RecordBatch; the Arrow aggregates below avoid one Python object per file x column.
    data = add_actions if isinstance(add_actions, pa.Table | pa.RecordBatch) else pa.table(add_actions)
    present = set(data.schema.names)
    row_count = (pc.sum(data.column("num_records")).as_py() or 0) if "num_records" in present else 0

    result: dict[str, _ColumnStat] = {}
    for name, definition in (columns or {}).items():
        null_key, min_key, max_key = f"null_count.{name}", f"min.{name}", f"max.{name}"

        # `null_count = None` (unknown) when the log carried no per-file null counts — either the key is
        # absent or every file's value is None. `pc.sum` skips nulls and returns null when none remain;
        # a real zero stays 0.
        null_count = pc.sum(data.column(null_key)).as_py() if null_key in present else None

        min_raw = _arrow_extreme(data.column(min_key), "min") if min_key in present else None
        max_raw = _arrow_extreme(data.column(max_key), "max") if max_key in present else None
        # A source string column can carry a NUL (0x00) byte; min_value/max_value land in a Postgres
        # text column, which rejects it outright. Stripping it is consistent with treating these
        # bounds as approximate (delta-rs already truncates long strings here).
        min_value = str(min_raw).replace("\x00", "") if min_raw is not None else None
        max_value = str(max_raw).replace("\x00", "") if max_raw is not None else None
        has_min_max = min_raw is not None or max_raw is not None

        result[name] = _ColumnStat(
            column_type=clean_type(_column_type(definition)) or "unknown",
            null_count=null_count,
            min_value=min_value,
            max_value=max_value,
            has_min_max=has_min_max,
        )
    return row_count, result


def _most_recent_computed_at(
    existing: dict[str, WarehouseColumnStatistics], current_columns: Iterable[str]
) -> Any | None:
    """Oldest `computed_at` among currently-registered columns, not the newest.

    `_upsert_statistics` writes one column at a time and only retries the whole batch on a transient
    DB error (`OperationalError`/`InterfaceError`); any other failure partway through a run leaves some
    columns stamped with a fresh `computed_at` while others still carry an earlier one. Taking the max
    would read that mixed, partially-written state as "computed recently" and skip the columns that are
    actually still stale; the min only reports fresh once every currently-registered column agrees.
    Scoped to `current_columns` so a column dropped from the table doesn't hold a stale row open
    forever and block this gate on a time that can never be reached again.
    """
    times = [s.computed_at for name, s in existing.items() if name in current_columns and s.computed_at is not None]
    return min(times) if times else None


def _most_recent_computed_version(
    existing: dict[str, WarehouseColumnStatistics], current_columns: Iterable[str]
) -> int | None:
    """Oldest `computed_for_delta_version` among currently-registered columns, not the newest.

    Same partial-write hazard as `_most_recent_computed_at`, and the same fix: a recompute that aborts
    after updating only some columns must not read as "version unchanged" just because the columns it
    did reach now carry the current version. Scoped to `current_columns` for the same reason — a column
    dropped from the table keeps its old row, which the maximum used to rely on to avoid it; the
    minimum has to exclude it explicitly instead, or a dropped column's stale version would hold this
    gate open indefinitely.
    """
    versions = [
        s.computed_for_delta_version
        for name, s in existing.items()
        if name in current_columns and s.computed_for_delta_version is not None
    ]
    return min(versions) if versions else None


def _most_recent_full_scan_at(
    existing: dict[str, WarehouseColumnStatistics], current_columns: Iterable[str]
) -> datetime | None:
    """Oldest full-scan time among currently-registered columns, not the newest.

    `computed_at` is bumped on every write, fold included, so it cannot answer "how long has it been
    since a full scan last corrected drift" — `full_scan_at` is left untouched by a fold (see
    `_upsert_statistics`) so it still can. A row written before that field existed has it as None, and
    every such row predates incremental folding, so its `computed_at` was necessarily a full scan's.
    Oldest-of and scoped to `current_columns` for the same partial-write and dropped-column hazards as
    `_most_recent_computed_at`.
    """
    times: list[datetime] = []
    for name, stored in existing.items():
        full_scan_at = stored.full_scan_at or stored.computed_at
        if name in current_columns and full_scan_at is not None:
            times.append(full_scan_at)
    return min(times) if times else None


ReadCommitActions = Callable[[int], list[dict[str, Any]]]


def _read_commit_actions(table_uri: str, storage_options: dict[str, str], version: int) -> list[dict[str, Any]]:
    """The actions of one Delta commit, read from its `_delta_log` JSON through delta-rs's own store
    handler, so credentials and endpoints resolve exactly as they did for the table open."""
    import pyarrow.fs as pafs  # noqa: PLC0415 — heavy dep kept off this module's flag-check import path
    from deltalake.fs import DeltaStorageHandler  # noqa: PLC0415

    filesystem = pafs.PyFileSystem(DeltaStorageHandler(table_uri, storage_options))
    with filesystem.open_input_stream(f"_delta_log/{version:020d}.json") as stream:
        raw = stream.read()
    return _parse_commit_actions(raw)


def _parse_commit_actions(raw: bytes) -> list[dict[str, Any]]:
    """The actions of one `_delta_log` commit file, which holds one JSON action per line feed.

    Split on the line feed alone, because `str.splitlines()` also breaks on U+0085, U+2028 and
    U+2029. JSON allows those characters raw inside a string, and an action's `stats` embed the
    table's own min and max strings, so one of them cuts an action in half and leaves the fragment
    unparseable.
    """
    # Floats as Decimal: a decimal column's stats arrive as JSON numbers, and a float would lose
    # the digits the stored representation keeps.
    return [json.loads(line, parse_float=Decimal) for line in raw.decode().split("\n") if line.strip()]


# Actions a commit may carry without touching the live file set or the schema. Anything else
# (`remove`, `metaData`, `cdc`, or an action this list does not know) sends the recompute down the
# full path.
_NEUTRAL_ACTIONS = frozenset({"commitInfo", "txn", "protocol", "domainMetadata"})

# Bases a fold may chain onto: a full scan ("delta_log") or a previous fold ("incremental"). Both are
# rows this pipeline derived from the Delta log, so both carry numbers exact enough to fold further.
_FOLDABLE_BASES = frozenset({"delta_log", "incremental"})


class _UnparseableValue(Exception):
    """A stored or logged min/max could not be parsed as the column's current Delta type.

    Raised instead of the underlying `ValueError`/`ArithmeticError`, whose message embeds the raw
    text a builtin conversion (`int()`, `Decimal()`, `date.fromisoformat()`...) rejected — which can
    be a real customer value. This message never does, so the fold's `except Exception` handler can
    report it to logs and Sentry safely.
    """


def _normalize_timestamp(delta_type: str, value: datetime) -> datetime:
    """Give a Delta timestamp one offset shape per type, whatever shape its spelling carried.

    A `timestamp` is a UTC instant and a `timestamp_ntz` is a wall clock, but writers disagree on
    whether to spell the offset out: a commit log can carry a `timestamp` bound with no offset while
    the stored bound came from the Add-action scan's UTC-aware value, or the reverse. The fold
    compares the two, and comparing a naive datetime with an aware one raises TypeError.
    """
    if delta_type == "timestamp_ntz":
        return value.replace(tzinfo=None)
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_stored_value(delta_type: Any, text: str) -> Any:
    """Parse a stored min/max back into the Python value `str()` produced from the Add-action scan.

    Wraps a builtin conversion failure (`int()`, `Decimal()`, `date.fromisoformat()`...) in
    `_UnparseableValue` instead of letting it propagate: those exceptions embed the raw text in their
    message, which can be a real customer value, and the caller reports this exception's `str()` to
    logs and Sentry. `from None` drops the original as this exception's cause, so neither the
    chained message nor its traceback locals reach that report.
    """
    if not isinstance(delta_type, str):
        raise TypeError("nested types carry no min/max")
    try:
        if delta_type in ("byte", "short", "integer", "long"):
            return int(text)
        if delta_type in ("float", "double"):
            return float(text)
        if delta_type == "string":
            return text
        if delta_type == "boolean":
            return text == "True"
        if delta_type == "date":
            return date.fromisoformat(text)
        if delta_type in ("timestamp", "timestamp_ntz"):
            return _normalize_timestamp(delta_type, datetime.fromisoformat(text))
        if delta_type.startswith("decimal("):
            return Decimal(text)
    except (ValueError, ArithmeticError):
        raise _UnparseableValue(f"cannot parse stored value as {delta_type}") from None
    raise TypeError(f"no stored representation for {delta_type}")


def _parse_log_value(delta_type: Any, value: Any) -> Any:
    """Coerce a commit-log stats value to the Python type the Add-action scan yields for the column,
    so a folded min/max stores the same text the full path would.

    See `_parse_stored_value` for why a conversion failure is wrapped rather than left to propagate.
    """
    if not isinstance(delta_type, str) or isinstance(value, dict | list):
        raise TypeError("nested types carry no min/max")
    try:
        if delta_type in ("byte", "short", "integer", "long"):
            return int(value)
        if delta_type in ("float", "double"):
            return float(value)
        if delta_type == "string":
            if not isinstance(value, str):
                raise TypeError("string stats must be strings")
            return value
        if delta_type == "boolean":
            if not isinstance(value, bool):
                raise TypeError("boolean stats must be booleans")
            return value
        if delta_type == "date":
            return date.fromisoformat(value)
        if delta_type in ("timestamp", "timestamp_ntz"):
            return _normalize_timestamp(delta_type, datetime.fromisoformat(value))
        if delta_type.startswith("decimal("):
            precision, scale = (int(p) for p in delta_type[len("decimal(") : -1].split(","))
            # The default context (28 significant digits) is narrower than Delta allows (up to 38),
            # so a value using the column's full precision would otherwise blow the context and
            # raise a spurious InvalidOperation on quantize even though it fits the column's type.
            with localcontext(prec=precision):
                return Decimal(value).quantize(Decimal(1).scaleb(-scale))
    except (ValueError, ArithmeticError):
        raise _UnparseableValue(f"cannot parse log value as {delta_type}") from None
    raise TypeError(f"no log representation for {delta_type}")


@dataclasses.dataclass(frozen=False)
class _FoldState:
    """One column's running aggregate while new commits fold into the stored statistics."""

    delta_type: Any
    null_count: int | None
    min_value: Any
    max_value: Any

    def fold(self, stats: dict[str, Any], name: str) -> None:
        # The flattened Add-action scan keys a nested column's stats by leaf (`min.payload.x`), so
        # the full path records nothing for the column itself; a partition column has no stats at
        # all. Both stay as they are.
        if not isinstance(self.delta_type, str):
            return
        null_count = stats.get("nullCount", {}).get(name)
        if isinstance(null_count, int) and not isinstance(null_count, bool):
            self.null_count = (self.null_count or 0) + null_count
        min_value = stats.get("minValues", {}).get(name)
        max_value = stats.get("maxValues", {}).get(name)
        self.include(
            _parse_log_value(self.delta_type, min_value) if min_value is not None else None,
            _parse_log_value(self.delta_type, max_value) if max_value is not None else None,
        )

    def include(self, min_value: Any, max_value: Any) -> None:
        if min_value is not None:
            self.min_value = min_value if self.min_value is None else min(self.min_value, min_value)
        if max_value is not None:
            self.max_value = max_value if self.max_value is None else max(self.max_value, max_value)


def _fold_commit_stats(
    *,
    existing: dict[str, WarehouseColumnStatistics],
    columns: dict[str, Any],
    delta_schema_fields: dict[str, Any],
    base_version: int,
    delta_version: int,
    read_commit_actions: ReadCommitActions,
) -> tuple[int, dict[str, _ColumnStat]] | None:
    """Fold the files added since `base_version` into the stored statistics.

    Row counts, null counts and min/max all combine file by file, so when every commit since the
    stored version only added files the stored numbers plus the new files' stats equal what the
    full scan would compute. Returns None whenever that does not hold — a removed file, a schema
    change, a file without stats, a column the stored rows do not cover — and the caller runs the
    full scan instead.
    """
    if delta_version <= base_version or delta_version - base_version > MAX_INCREMENTAL_COMMITS:
        return None

    row_counts: set[int] = set()
    states: dict[str, _FoldState] = {}
    for name in columns:
        stored = existing.get(name)
        if (
            stored is None
            or stored.computed_for_delta_version != base_version
            or stored.stats_basis not in _FOLDABLE_BASES
            or stored.row_count is None
        ):
            return None
        row_counts.add(stored.row_count)
        delta_type = delta_schema_fields.get(name)
        # Bounds stored under a type the fold can no longer maintain: schema evolution turned the
        # column nested, or took it out of the Delta schema altogether. `_FoldState.fold` skips such
        # a column, so carrying its bounds forward would freeze them while new files land — the full
        # scan re-derives them instead.
        if not isinstance(delta_type, str) and (stored.min_value is not None or stored.max_value is not None):
            return None
        states[name] = _FoldState(delta_type=delta_type, null_count=stored.null_count, min_value=None, max_value=None)
    if len(row_counts) != 1:
        return None
    row_count = row_counts.pop()

    # Stats and stored bounds parse under the current schema, but an older file or the stored row
    # carries its bounds in the type of its own time. Newest first, a commit that changed the schema
    # stops the fold before anything older is parsed; every aggregate here ignores order.
    for version in range(delta_version, base_version, -1):
        added_stats: list[str] = []
        for action in read_commit_actions(version):
            kinds = set(action) - _NEUTRAL_ACTIONS
            if not kinds:
                continue
            if kinds != {"add"}:
                return None
            add = action["add"]
            if not add.get("dataChange", True) or not add.get("stats"):
                return None
            added_stats.append(add["stats"])
        for raw_stats in added_stats:
            stats = json.loads(raw_stats, parse_float=Decimal)
            num_records = stats.get("numRecords")
            if not isinstance(num_records, int) or isinstance(num_records, bool):
                return None
            row_count += num_records
            for name, state in states.items():
                state.fold(stats, name)

    for name, state in states.items():
        stored = existing[name]
        state.include(
            _parse_stored_value(state.delta_type, stored.min_value) if stored.min_value is not None else None,
            _parse_stored_value(state.delta_type, stored.max_value) if stored.max_value is not None else None,
        )

    return row_count, {
        name: _ColumnStat(
            column_type=clean_type(_column_type(columns[name])) or "unknown",
            null_count=state.null_count,
            min_value=str(state.min_value) if state.min_value is not None else None,
            max_value=str(state.max_value) if state.max_value is not None else None,
            has_min_max=state.min_value is not None or state.max_value is not None,
        )
        for name, state in states.items()
    }


def _delta_schema_fields(schema_json: str) -> dict[str, Any]:
    """Column name to Delta type: a string for a primitive, a dict for a nested type."""
    schema = json.loads(schema_json)
    return {field["name"]: field["type"] for field in schema.get("fields", [])}


def _all_columns_have_stats(existing: dict[str, WarehouseColumnStatistics], current_columns: Iterable[str]) -> bool:
    """Whether every currently-registered column has a statistics row at all.

    The min-based staleness checks above only compare columns that already have a row; a column
    whose very first computation never landed (its upsert failed before any row was written, not
    just before its version caught up) is invisible to them entirely, so a table with such a gap
    would read as fully fresh off the other columns' timestamps and versions alone. Both skip gates
    require this to be true first, so a never-computed column always forces a recompute rather than
    waiting out the interval.
    """
    return set(current_columns) <= existing.keys()


@retry_on_operational_error
def _get_team(team_id: int) -> Team:
    return Team.objects.select_related("organization").only("id", "uuid", "organization_id").get(id=team_id)


def compute_table_statistics_sync(team_id: int, schema_id: uuid.UUID) -> dict[str, Any]:
    """Compute and persist per-column statistics for one warehouse table. Safe to re-run."""
    # Lazy: DeltaTableRef drags deltalake/pyarrow/dlt — keep them off the import path of modules that
    # only need this module's workflow and input types.
    from asgiref.sync import async_to_sync  # noqa: PLC0415

    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import (  # noqa: PLC0415
        DeltaTableRef,
    )

    log = logger.bind(team_id=team_id, schema_id=str(schema_id))

    # A plain read, so it's safe to retry outright on the Team/Organization join losing a
    # Postgres deadlock race against an unrelated writer of either table. The team can also be
    # legitimately gone by the time this fire-and-forget child workflow runs (deleted between the
    # post-import gate check and now) — that's not a bug, so skip like the other not-found cases
    # below rather than let DoesNotExist reach the activity's except block and error tracking.
    try:
        team = _get_team(team_id)
    except Team.DoesNotExist:
        log.info("warehouse_statistics.skipped", reason="team_deleted")
        return {"status": "skipped", "reason": "team_deleted"}
    event_props: dict[str, Any] = {"schema_id": str(schema_id)}

    def emit_completed(status: str, **props: Any) -> None:
        capture_statistics_event(team, EVENT_COMPLETED, {"status": status, **event_props, **props})

    schema = (
        ExternalDataSchema.objects.select_related("source", "table")
        .filter(team_id=team_id, deleted=False)
        .get(id=schema_id)
    )
    table = schema.table
    event_props["source_type"] = schema.source.source_type
    event_props["schema_name"] = schema.name
    if table is None:
        emit_completed("skipped", reason="no_table")
        return {"status": "skipped", "reason": "no_table"}
    event_props["table_id"] = str(table.id)
    columns = table.columns or {}
    scanned_queryable_folder = table.queryable_folder
    scanned_column_mapping = _snapshot_column_mapping(schema.sync_type_config, table.id, scanned_queryable_folder)

    existing = {
        stat.column_name: stat for stat in WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table.id)
    }
    latest = _most_recent_computed_at(existing, columns)
    # Gates every skip below: a column missing a row entirely (see _all_columns_have_stats) is
    # invisible to the min-based checks, so it must not let a table with such a gap read as fresh.
    all_columns_have_stats = _all_columns_have_stats(existing, columns)
    if latest is not None and all_columns_have_stats and timezone.now() - latest < MIN_RECOMPUTE_INTERVAL:
        emit_completed("skipped", reason="computed_recently")
        return {"status": "skipped", "reason": "computed_recently"}

    capture_statistics_event(team, EVENT_STARTED, event_props)

    # Locate the committed Delta table. folder_path is schema-derived, so any job for this schema works;
    # resource_name must resolve the folder leaf the same way the loader wrote it (see
    # resolve_table_and_folder_names in pipelines/helpers.py), otherwise this reads a path that
    # does not exist and reports no statistics.
    job = ExternalDataJob.objects.filter(team_id=team_id, schema_id=schema_id).order_by("-created_at").first()
    if job is None:
        emit_completed("skipped", reason="no_job")
        return {"status": "skipped", "reason": "no_job"}
    # Reuse the already-loaded, select_related schema instead of letting job.folder_path() lazily
    # fetch job.schema on a pooled connection a transaction pooler may have dropped in the meantime.
    job.schema = schema

    resource_name = schema.resolved_s3_folder_name or schema.name
    delta_table_ref = DeltaTableRef(
        resource_name=resource_name, job=job, logger=log, expect_missing=schema.table_id is None
    )
    # The version gate and the fold read only the version and the schema, which the deltalite open
    # gives for fewer requests. A run that is certain to need the full scan opens with delta-rs at
    # once, so no run opens the table twice unless a fold fails.
    delta_table: Any = None
    log_snapshot = _open_log_snapshot(delta_table_ref) if _fold_is_possible(existing, columns) else None
    if log_snapshot is None:
        delta_table = async_to_sync(delta_table_ref.get_delta_table)()
        if delta_table is None:
            emit_completed("skipped", reason="no_delta_table")
            return {"status": "skipped", "reason": "no_delta_table"}
        delta_version = delta_table.version()
        table_uri = delta_table.table_uri
        read_schema_json = _delta_rs_schema_reader(delta_table)
    else:
        delta_version = log_snapshot.version
        table_uri = log_snapshot.table_uri
        read_schema_json = _constant(log_snapshot.schema_json)

    stored_version = _most_recent_computed_version(existing, columns)
    # Delta versions are only monotonic within one incarnation (see decide_vacuum's identical
    # caveat): reset_table() purges the log and restarts numbering at 0 for full-refresh/reset tables,
    # so a stored version ahead of the table's current one means the table was recreated since the
    # last computation. Treat that stored version as stale rather than a match, or a table whose
    # refresh always produces the same low version number would skip recomputation indefinitely.
    version_is_stale = stored_version is not None and stored_version > delta_version
    if (
        latest is not None
        and all_columns_have_stats
        and not version_is_stale
        and stored_version == delta_version
        and timezone.now() - latest < MAX_RECOMPUTE_INTERVAL
    ):
        WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table.id).update(checked_at=timezone.now())
        emit_completed("skipped", reason="version_unchanged", delta_version=delta_version)
        return {"status": "skipped", "reason": "version_unchanged"}

    # Checked before the Add-action scan: a table with no registered columns writes no rows, so
    # nothing would stop the scan from repeating on every sync.
    if not columns:
        emit_completed("skipped", reason="no_columns")
        return {"status": "skipped", "reason": "no_columns"}

    folded = _fold_since_stored_version(
        table_uri=table_uri,
        read_schema_json=read_schema_json,
        storage_options=delta_table_ref.get_storage_options(),
        existing=existing,
        columns=columns,
        delta_version=delta_version,
        log=log,
    )
    file_count: int | None = None
    if folded is not None:
        row_count, stats_by_column = folded
        basis = "incremental"
    else:
        if delta_table is None:
            # The fold failed, and the full scan needs the per-file statistics that only the
            # delta-rs handle holds. That handle can be at a later version than the snapshot above,
            # so the statistics are stored for the version that was scanned.
            delta_table = async_to_sync(delta_table_ref.get_delta_table)()
            if delta_table is None:
                emit_completed("skipped", reason="no_delta_table")
                return {"status": "skipped", "reason": "no_delta_table"}
            delta_version = delta_table.version()
        file_count = len(delta_table.file_uris())
        if file_count * len(columns) > MAX_ADD_ACTION_CELLS:
            emit_completed(
                "skipped",
                reason="too_many_files",
                file_count=file_count,
                target_columns=len(columns),
                delta_version=delta_version,
            )
            return {"status": "skipped", "reason": "too_many_files"}
        add_actions = delta_table.get_add_actions(flatten=True)
        if add_actions.num_rows == 0:
            emit_completed("skipped", reason="no_files")
            return {"status": "skipped", "reason": "no_files"}
        row_count, stats_by_column = _aggregate_add_action_stats(add_actions, columns)
        basis = "full"

    try:
        wrote = _write_statistics(
            team,
            table,
            schema.id,
            row_count,
            stats_by_column,
            delta_version,
            basis,
            expected_queryable_folder=scanned_queryable_folder,
            expected_column_mapping=scanned_column_mapping,
        )
    except (OperationalError, InterfaceError):
        # The Delta-log read above can run long enough for the Postgres connection opened by the
        # earlier metadata queries (team/schema/existing-stats) to go stale — server restart, proxy
        # idle-close — before these writes run. Django only clears a stale connection at thread
        # entry/exit, not mid-call, so the first write here is the first thing to notice. Retry once
        # after reconnecting rather than failing the whole activity and forcing Temporal to redo the
        # Delta-log read just to redo a handful of upserts.
        if not settings.TEST:
            close_old_connections()
        wrote = _write_statistics(
            team,
            table,
            schema.id,
            row_count,
            stats_by_column,
            delta_version,
            basis,
            expected_queryable_folder=scanned_queryable_folder,
            expected_column_mapping=scanned_column_mapping,
        )

    if not wrote:
        log.info("warehouse_statistics.skipped", reason="snapshot_changed", target_columns=len(columns))
        emit_completed("skipped", reason="snapshot_changed", delta_version=delta_version)
        return {"status": "skipped", "reason": "snapshot_changed"}

    log.info(
        "warehouse_statistics.done",
        columns=len(stats_by_column),
        row_count=row_count,
        basis=basis,
        file_count=file_count,
        target_columns=len(columns),
    )
    emit_completed("done", columns=len(stats_by_column), row_count=row_count, delta_version=delta_version, basis=basis)
    return {"status": "done", "columns": len(stats_by_column), "row_count": row_count, "basis": basis}


def _fold_is_possible(existing: dict[str, WarehouseColumnStatistics], columns: dict[str, Any]) -> bool:
    """Whether the stored statistics can take an incremental fold at all (see `_fold_since_stored_version`)."""
    base_version = _most_recent_computed_version(existing, columns)
    last_full_scan = _most_recent_full_scan_at(existing, columns)
    return (
        base_version is not None
        and last_full_scan is not None
        and timezone.now() - last_full_scan < MAX_RECOMPUTE_INTERVAL
    )


@frozen
class _LogSnapshot:
    table_uri: str
    version: int
    schema_json: str


def _open_log_snapshot(delta_table_ref: Any) -> _LogSnapshot | None:
    """The table URI, the latest version and the schema JSON, read through a deltalite open, or None.

    deltalite loads the same snapshot as delta-rs (the newest commit at the time of the open) and
    reads the checkpoint in one request. The handle is released here, so its file list does not
    stay in memory. None covers a missing table, a log that deltalite cannot load, and a table that
    deltalite does not support. The caller then opens with delta-rs, which keeps the handling of
    those cases where it was.
    """
    import deltalite  # noqa: PLC0415 — heavy dep kept off this module's flag-check import path
    from asgiref.sync import async_to_sync  # noqa: PLC0415

    try:
        table_uri = async_to_sync(delta_table_ref.get_table_uri)()
        table = deltalite.DeltaLiteTable.open(table_uri, delta_table_ref.get_storage_options())
        return _LogSnapshot(table_uri=table_uri, version=table.version(), schema_json=table.schema_json())
    except Exception:
        return None


def _delta_rs_schema_reader(delta_table: Any) -> Callable[[], str]:
    def read() -> str:
        return delta_table.schema().to_json()

    return read


def _constant(value: str) -> Callable[[], str]:
    def read() -> str:
        return value

    return read


def _fold_since_stored_version(
    *,
    table_uri: str,
    read_schema_json: Callable[[], str],
    storage_options: dict[str, str],
    existing: dict[str, WarehouseColumnStatistics],
    columns: dict[str, Any],
    delta_version: int,
    log: Any,
) -> tuple[int, dict[str, _ColumnStat]] | None:
    """Try the incremental fold; None means the caller runs the full Add-action scan.

    Only while the last full scan is inside MAX_RECOMPUTE_INTERVAL: the periodic full scan still
    happens, so a fold that drifted (a truncated string bound, say) is corrected within that window.
    Gating on the last full scan rather than the last write matters because a fold does not reset
    the clock (see `_upsert_statistics`) — otherwise a table folding more often than that interval
    would never fall back to a full scan at all.
    """
    base_version = _most_recent_computed_version(existing, columns)
    if base_version is None or not _fold_is_possible(existing, columns):
        return None
    try:
        return _fold_commit_stats(
            existing=existing,
            columns=columns,
            delta_schema_fields=_delta_schema_fields(read_schema_json()),
            base_version=base_version,
            delta_version=delta_version,
            read_commit_actions=lambda version: _read_commit_actions(table_uri, storage_options, version),
        )
    except Exception as e:
        # A commit file the log retention already removed is expected; anything else is a
        # representation the fold did not anticipate, worth a look but never worth failing over.
        if not isinstance(e, FileNotFoundError):
            capture_exception(e)
        log.warning("warehouse_statistics.incremental_fold_failed", error=str(e), base_version=base_version)
        return None


_SNAPSHOT_UNSET = object()


def _snapshot_column_mapping(
    raw_config: Any, table_id: uuid.UUID, queryable_folder: str | None = None
) -> dict[str, str] | None:
    config = raw_config if isinstance(raw_config, dict) else {}
    table_key = str(table_id)
    if queryable_folder:
        raw_by_folder = config.get("snapshot_column_mappings_by_folder")
        folder_entry = raw_by_folder.get(f"{table_key}:{queryable_folder}") if isinstance(raw_by_folder, dict) else None
        if isinstance(folder_entry, dict) and isinstance(folder_entry.get("mapping"), dict):
            return {k: v for k, v in folder_entry["mapping"].items() if isinstance(k, str) and isinstance(v, str)}
    raw_folders = config.get("column_source_names_folder_by_table_id")
    recorded_folder = raw_folders.get(table_key) if isinstance(raw_folders, dict) else None
    if isinstance(recorded_folder, str) and recorded_folder and queryable_folder != recorded_folder:
        return None
    raw_by_table = config.get("column_source_names_by_table_id")
    raw_table_map = raw_by_table.get(table_key) if isinstance(raw_by_table, dict) else None
    raw_source_map = raw_table_map if isinstance(raw_table_map, dict) else config.get("column_source_names")
    return (
        {k: v for k, v in raw_source_map.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_source_map, dict)
        else None
    )


@frozen
class _StatisticsPublishState:
    queryable_folder: str | None
    masked_columns: list[str] | None
    column_mapping: dict[str, str] | None
    known_source_columns: list[str] | None


def _write_statistics(
    team: Team,
    table: DataWarehouseTable,
    schema_id: uuid.UUID,
    row_count: int,
    stats_by_column: dict[str, _ColumnStat],
    delta_version: int,
    basis: str,
    *,
    expected_queryable_folder: Any = _SNAPSHOT_UNSET,
    expected_column_mapping: Any = _SNAPSHOT_UNSET,
) -> bool:
    """Persist every column's stats, with no bounds for a column masked at write time.

    Returns False without publishing if the table's snapshot or column mapping changed since the scan.
    """
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
        expand_masked_storage_names,
        is_storage_column_masked,
    )

    def current_state() -> _StatisticsPublishState:
        current_folder = (
            DataWarehouseTable.raw_objects.filter(team_id=team.id, id=table.id)
            .values_list("queryable_folder", flat=True)
            .first()
        )
        row = (
            ExternalDataSchema.objects.filter(team_id=team.id, id=schema_id)
            .values_list("masked_columns", "sync_type_config")
            .first()
        )
        if row is None:
            return _StatisticsPublishState(
                queryable_folder=current_folder,
                masked_columns=None,
                column_mapping=None,
                known_source_columns=None,
            )
        raw_masked, raw_config = row
        config = raw_config if isinstance(raw_config, dict) else {}
        source_map = _snapshot_column_mapping(config, table.id, current_folder)
        raw_metadata = config.get("schema_metadata")
        raw_meta_cols = raw_metadata.get("columns") if isinstance(raw_metadata, dict) else None
        known_cols = (
            [col["name"] for col in raw_meta_cols if isinstance(col, dict) and isinstance(col.get("name"), str)]
            if isinstance(raw_meta_cols, list)
            else None
        )
        return _StatisticsPublishState(
            queryable_folder=current_folder,
            masked_columns=raw_masked,
            column_mapping=source_map,
            known_source_columns=known_cols,
        )

    def snapshot_drifted(state: _StatisticsPublishState) -> bool:
        if expected_queryable_folder is not _SNAPSHOT_UNSET and state.queryable_folder != expected_queryable_folder:
            return True
        if expected_column_mapping is not _SNAPSHOT_UNSET and state.column_mapping != expected_column_mapping:
            return True
        return False

    initial_state = current_state()
    if snapshot_drifted(initial_state):
        return False
    # Always resolve masks using the column mapping that belonged to the scanned snapshot.
    scanned_mapping = (
        initial_state.column_mapping if expected_column_mapping is _SNAPSHOT_UNSET else expected_column_mapping
    )
    resolved_masks = expand_masked_storage_names(
        initial_state.masked_columns or (), scanned_mapping, initial_state.known_source_columns
    )
    columns_by_key: dict[str, list[str]] = {}
    for column_name in stats_by_column:
        columns_by_key.setdefault(stat_column_storage_key(column_name), []).append(column_name)
    colliding_keys = {key for key, cols in columns_by_key.items() if len(cols) > 1}
    written_columns: list[str] = []
    for column_name, stat in stats_by_column.items():
        if stat_column_storage_key(column_name) in colliding_keys:
            # Two distinct physical columns share one shortened storage key; skip writing an ambiguous row.
            continue
        if is_storage_column_masked(column_name, resolved_masks.mapped_exact, resolved_masks.unmapped_folded):
            # A masked column's bounds are plaintext until its rebuild lands, and digests after it.
            stat = dataclasses.replace(stat, min_value=None, max_value=None, has_min_max=False)
        _upsert_statistics(team, table, column_name, row_count, stat, delta_version, basis)
        written_columns.append(column_name)
    # A mask or snapshot switch saved during the writes clears stale bounds after its commit.
    post_state = current_state()
    if snapshot_drifted(post_state):
        written_keys = [stat_column_storage_key(col) for col in written_columns]
        if written_keys:
            WarehouseColumnStatistics.objects.for_team(team.id).filter(
                table_id=table.id, column_name__in=written_keys
            ).update(min_value=None, max_value=None, has_min_max=False)
        return False
    clear_masked_column_bounds(
        team.id,
        table.id,
        post_state.masked_columns,
        column_source_names=scanned_mapping,
        known_source_columns=post_state.known_source_columns,
    )
    delete_stale_column_statistics(team.id, table.id, written_columns)
    return True


def _upsert_statistics(
    team: Team,
    table: DataWarehouseTable,
    column_name: str,
    row_count: int,
    stat: _ColumnStat,
    delta_version: int,
    basis: str,
) -> None:
    """Persist (overwrite) one column's stats. Stats are wholly system-owned, so a plain upsert is correct.

    `full_scan_at` is set only for a full scan (`basis == "full"`). Leaving it out of `defaults` for a
    fold means `update_or_create` leaves the existing row's value untouched, so it keeps anchoring the
    `MAX_RECOMPUTE_INTERVAL` check in `_fold_since_stored_version` to the last real full scan, no matter
    how many folds happen in between.
    """
    null_fraction = (stat.null_count / row_count) if (stat.null_count is not None and row_count > 0) else None
    now = timezone.now()
    defaults: dict[str, Any] = {
        "team": team,
        "column_type": stat.column_type,
        "row_count": row_count,
        "null_count": stat.null_count,
        "null_fraction": null_fraction,
        "min_value": stat.min_value,
        "max_value": stat.max_value,
        "has_min_max": stat.has_min_max,
        "computed_at": now,
        "checked_at": now,
        "computed_for_delta_version": delta_version,
        "stats_basis": "delta_log" if basis == "full" else "incremental",
    }
    if basis == "full":
        defaults["full_scan_at"] = now
    WarehouseColumnStatistics.objects.for_team(team.id).update_or_create(
        table=table,
        column_name=stat_column_storage_key(column_name),
        defaults=defaults,
    )


@activity.defn
async def compute_table_statistics_activity(inputs: ComputeTableStatisticsInputs) -> dict[str, Any]:
    """Activity wrapper. Heartbeats and runs the (sync) computation off the event loop."""
    async with Heartbeater():
        try:
            # The sync computation bridges back to async while opening the Delta table. Its own
            # executor keeps the outer call from occupying the pool needed by that nested work.
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="warehouse-table-statistics")
            try:
                return await database_sync_to_async(
                    compute_table_statistics_sync, thread_sensitive=False, executor=executor
                )(inputs.team_id, inputs.schema_id)
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
        except Exception as e:
            # get_delta_table already re-raises known-transient object-store blips as
            # NonReportableError (see DeltaTableRef._capture_unless_transient) and intentionally
            # skips reporting them itself — don't undo that here.
            #
            # The activity interceptor (posthog/temporal/common/posthog_client.py) already skips
            # reporting a transient app-DB blip (e.g. a PgBouncer query_wait_timeout hit while
            # resolving the Team/ExternalDataSchema/ExternalDataJob rows above) via
            # is_transient_db_error — but only for exceptions that reach it unreported. The
            # unconditional capture_exception call below would report it first, so apply the same
            # classifier here to avoid double-reporting a condition nobody can act on.
            if not isinstance(e, NonReportableError) and not is_transient_db_error(e):
                capture_exception(e)
            try:
                posthoganalytics.capture(
                    distinct_id=f"team-{inputs.team_id}",
                    event=EVENT_ERROR,
                    properties={"team_id": inputs.team_id, "schema_id": str(inputs.schema_id), "error": str(e)},
                    groups={"project": str(inputs.team_id)},
                )
            except Exception as capture_error:
                capture_exception(capture_error)
            raise


@workflow.defn(name="compute-warehouse-table-statistics")
class ComputeTableStatisticsWorkflow(PostHogWorkflow):
    @staticmethod
    def parse_inputs(inputs: list[str]) -> ComputeTableStatisticsInputs:
        loaded = json.loads(inputs[0])
        return ComputeTableStatisticsInputs(team_id=loaded["team_id"], schema_id=uuid.UUID(loaded["schema_id"]))

    @workflow.run
    async def run(self, inputs: ComputeTableStatisticsInputs) -> None:
        await workflow.execute_activity(
            compute_table_statistics_activity,
            inputs,
            start_to_close_timeout=timedelta(minutes=15),
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
