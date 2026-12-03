import json
import time
import asyncio
import functools
import contextlib
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Literal

from django.conf import settings

import pyarrow as pa
import deltalake
import pyarrow.compute as pc
import pyarrow.dataset as ds
import deltalake.exceptions

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    MISSING_PRIMARY_KEYS_ERROR,
    MissingPrimaryKeysException,
    align_incoming_decimals_to_delta,
    first_per_pk_table,
    normalize_column_name,
    raise_on_nullability_drift,
    realign_decimal_buffers,
    relax_batch_nullability,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    TransientObjectStoreError,
    is_transient_object_store_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.evolution import evolve_delta_schema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops import (
    DELTA_TABLE_PROPERTIES,
    OBJECT_STORE_PERMISSION_DENIED_MESSAGE,
    OBJECT_STORE_TRANSIENT_MESSAGE,
    ObjectStorePermissionDeniedError,
    delta_merge_spill_kwargs,
    ensure_table_properties,
    execute_with_conflict_retry,
    is_object_store_permission_denied,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.pk_index import (
    PkIndexMode,
    pk_index_mode_for_job,
)
from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_buffer_bytes, report_phase

if TYPE_CHECKING:
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef


# About the size at which a delta-rs `IN (...)` predicate still plans quickly.
DELETE_VALUES_PER_COMMIT = 1000
# Data files that `value_locations` reads at once. The deltalake file system releases the GIL while
# it waits on object storage, so threads overlap those waits.
VALUE_SCAN_CONCURRENCY = 32
# Bounds the memory of each concurrent read of `value_locations`.
VALUE_SCAN_BATCH_ROWS = 16_384


@frozen
class ValueLocations:
    """The distinct values of a text column, and the partitions of the data files that hold each value."""

    # Empty when the table has no partition columns, or one that is not text.
    partition_columns: tuple[str, ...]
    # Each partition is a tuple of values in the order of `partition_columns`.
    partitions_by_value: dict[str, frozenset[tuple[str | None, ...]]]
    files_read: int

    @property
    def values(self) -> set[str]:
        return set(self.partitions_by_value)


def _sql_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql_string_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _is_text_type(data_type: pa.DataType) -> bool:
    return pa.types.is_string(data_type) or pa.types.is_large_string(data_type) or pa.types.is_string_view(data_type)


def _partition_predicate(columns: tuple[str, ...], partitions: Iterable[tuple[str | None, ...]]) -> str:
    """A predicate that matches the rows of `partitions`, so delta-rs prunes every other data file."""
    if len(columns) == 1:
        # One `IN` list plans faster than an `OR` of as many equalities.
        column = _sql_identifier(columns[0])
        values = {partition[0] for partition in partitions}
        texts = sorted(value for value in values if value is not None)
        terms = [f"{column} IN ({', '.join(_sql_string_literal(value) for value in texts)})"] if texts else []
        if None in values:
            terms.append(f"{column} IS NULL")
        return " OR ".join(terms)

    def _equals(column: str, value: str | None) -> str:
        if value is None:
            return f"{_sql_identifier(column)} IS NULL"
        return f"{_sql_identifier(column)} = {_sql_string_literal(value)}"

    terms = sorted(
        " AND ".join(_equals(column, value) for column, value in zip(columns, partition)) for partition in partitions
    )
    return " OR ".join(f"({term})" for term in terms)


class DeltaliteFallbackRefusedError(Exception):
    """Deltalite failed on a partition too large for the delta-rs MERGE fallback.

    Retryable: the retry gives deltalite another attempt, and the MERGE would risk an OOM that kills the worker.
    """


def _write_deltalake(
    table_or_uri: str | deltalake.DeltaTable,
    table_data: pa.Table,
    partition_by: str | None,
    mode: Literal["error", "append", "overwrite", "ignore"],
    schema_mode: Literal["merge", "overwrite"] | None,
    commit_properties: deltalake.CommitProperties | None = None,
) -> None:
    deltalake.write_deltalake(
        table_or_uri=table_or_uri,
        data=table_data,
        partition_by=partition_by,
        mode=mode,
        schema_mode=schema_mode,
        commit_properties=commit_properties,
    )


def _merge_predicate_ops(normalized_primary_keys: list[str]) -> list[str]:
    """Per-key merge match conditions, using NULL-safe equality.

    delta-rs matches source↔target with plain `source.c = target.c`, which is NULL-*un*safe:
    `NULL = NULL` evaluates to NULL (not true). Composite keys with nullable columns — e.g. the
    GoogleAds report resources keyed on `segments.ad_network_type` / `segments.click_type` /
    `segments.device`, which are frequently NULL — therefore never match their existing target row,
    so `when_not_matched_insert_all` re-inserts them on *every* incremental sync and the table
    silently accumulates a duplicate per NULL-keyed row. `IS NOT DISTINCT FROM` treats NULL == NULL,
    matching the source dedup (`first_per_pk_table` groups NULLs together) and stopping the drift.

    Each term is parenthesised: delta-rs's predicate parser (1.6.1) mis-associates a bare
    `a IS NOT DISTINCT FROM b AND c IS NOT DISTINCT FROM d` (it groups `b AND c`), so the parens are
    required for it to plan.
    """
    return [f"(source.{c} IS NOT DISTINCT FROM target.{c})" for c in normalized_primary_keys]


def _deltalite_write_stats(stats: Any) -> dict[str, int | float | str | bool]:
    """Flatten a deltalite ``UpsertStats`` into scalar log fields for structured, parseable output.

    Enumerates the object's public scalar attributes (the pyo3 ``#[pyo3(get)]`` getters — version,
    partitions_touched, files_added/removed/carried_over/probed, rows_updated/inserted/copied,
    source_rows, null_pk_rows, …) rather than a fixed list, so fields added crate-side later (e.g.
    per-phase timings) surface automatically. A dict of scalars (``pk_index_fallbacks``) becomes one
    ``<name>_<key>`` field per key. Best-effort — a stats change must never break the write.
    """
    fields: dict[str, int | float | str | bool] = {}
    for name in dir(stats):
        if name.startswith("_"):
            continue
        try:
            value = getattr(stats, name)
        except Exception:  # noqa: BLE001 - a flaky getter must not break logging a committed write
            continue
        if isinstance(value, bool | int | float | str):
            fields[name] = value
        elif isinstance(value, dict):
            for key, item in value.items():
                if isinstance(key, str) and isinstance(item, bool | int | float | str):
                    fields[f"{name}_{key}"] = item
    return fields


def _stat_int(stats: Any, name: str) -> int:
    try:
        value = getattr(stats, name, 0)
    except Exception:  # noqa: BLE001 - stats are read after the write has committed
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _record_pk_index_metrics(stats: Any, mode: PkIndexMode, *, team_id: Any, schema_id: Any) -> None:
    """Count the primary-key index fields of a committed upsert's ``UpsertStats``."""
    # Lazy for the same reason as the other write metrics in `_write_via_deltalite`.
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
        DELTALITE_PK_INDEX_FALLBACKS_TOTAL,
        DELTALITE_PK_INDEX_FILES_TOTAL,
        DELTALITE_PK_INDEX_SHADOW_FALSE_NEGATIVES_TOTAL,
        DELTALITE_PK_INDEX_SHADOW_FALSE_POSITIVES_TOTAL,
        DELTALITE_PK_INDEX_UPSERTS_TOTAL,
        DELTALITE_PK_INDEX_WRITE_FAILURES_TOTAL,
    )

    DELTALITE_PK_INDEX_UPSERTS_TOTAL.labels(mode=mode).inc()
    for decision in ("hit", "skipped", "unknown"):
        if count := _stat_int(stats, f"files_index_{decision}"):
            DELTALITE_PK_INDEX_FILES_TOTAL.labels(mode=mode, decision=decision).inc(count)
    fallbacks = getattr(stats, "pk_index_fallbacks", None)
    if isinstance(fallbacks, dict):
        for reason, count in fallbacks.items():
            if isinstance(reason, str) and isinstance(count, int) and count > 0:
                DELTALITE_PK_INDEX_FALLBACKS_TOTAL.labels(reason=reason).inc(count)
    if getattr(stats, "pk_index_write_failed", False) is True:
        DELTALITE_PK_INDEX_WRITE_FAILURES_TOTAL.labels(mode=mode).inc()
    if false_negatives := _stat_int(stats, "pk_index_shadow_false_negatives"):
        DELTALITE_PK_INDEX_SHADOW_FALSE_NEGATIVES_TOTAL.labels(team_id=str(team_id), schema_id=str(schema_id)).inc(
            false_negatives
        )
    if false_positives := _stat_int(stats, "pk_index_shadow_false_positives"):
        DELTALITE_PK_INDEX_SHADOW_FALSE_POSITIVES_TOTAL.inc(false_positives)


def _shadow_compared_files(stats: Any, mode: PkIndexMode) -> dict[str, int]:
    """In shadow mode, the files that the index decided and the upsert also read to check the decision.
    Zero false negatives proves something only when this count is above zero."""
    if mode != "shadow":
        return {}
    return {
        "pk_index_shadow_compared_files": _stat_int(stats, "files_index_hit") + _stat_int(stats, "files_index_skipped")
    }


def upsert_parallelism_kwargs(governor_kwargs: dict[str, int]) -> dict[str, int]:
    """The parallelism knobs of one upsert: the governor's values, else the configured partitions."""
    return {
        "max_parallel_partitions": max(1, settings.DATA_WAREHOUSE_DELTALITE_MAX_PARALLEL_PARTITIONS),
        **governor_kwargs,
    }


def _delta_table_identity(delta_table: deltalake.DeltaTable, table_ref: "DeltaTableRef") -> tuple[str, int] | None:
    """The (table id, version) a delta-rs handle observes, or None when it cannot say.

    None makes the deltalite write open a fresh handle instead of trusting a cached one: reuse is
    only safe when the caller can prove which table the cached snapshot belongs to. The version is
    the newest `table_ref` knows of, so a handle that a deltalite commit left behind does not make
    the cached deltalite handle look ahead of the live log.
    """
    try:
        # Typed as object: a test double stands in for the handle here, and its attributes are not
        # the str and int the delta-rs stubs promise.
        table_id: object = delta_table.metadata().id
        version: object = table_ref.latest_known_version(delta_table)
    except Exception:  # noqa: BLE001 - an unreadable identity only costs a fresh open
        return None
    if not isinstance(table_id, str) or not isinstance(version, int):
        return None
    return table_id, version


def _committed_version(stats: Any) -> int | None:
    """The table version a deltalite ``UpsertStats`` reports, or None when it cannot be read."""
    try:
        version = getattr(stats, "version", None)
    except Exception:  # noqa: BLE001 - stats are read after the write has committed
        return None
    return version if isinstance(version, int) else None


def _committed_file_count_change(stats: Any) -> int | None:
    """Files a deltalite commit added minus files it removed, or None when the stats cannot say."""
    try:
        added = getattr(stats, "files_added", None)
        removed = getattr(stats, "files_removed", None)
    except Exception:  # noqa: BLE001 - stats are read after the write has committed
        return None
    if not isinstance(added, int) or not isinstance(removed, int):
        return None
    return added - removed


def _commit_metadata_layouts(commit: dict[str, Any]) -> list[dict[str, Any]]:
    """The places a commit's custom metadata can live: inlined onto the commit dict (delta-rs 1.x)
    or nested under `userMetadata` as a dict or a JSON string (older/other layouts)."""
    layouts: list[dict[str, Any]] = [commit]
    raw = commit.get("userMetadata")
    if isinstance(raw, str):
        try:
            nested = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            nested = None
        if isinstance(nested, dict):
            layouts.append(nested)
    elif isinstance(raw, dict):
        layouts.append(raw)
    return layouts


def commit_matches(commit: dict[str, Any], match: dict[str, str]) -> bool:
    """Return True iff every (k, v) in `match` is present in this commit's metadata."""
    return any(all(layout.get(k) == v for k, v in match.items()) for layout in _commit_metadata_layouts(commit))


def dedupe_incremental_batch(
    data: pa.Table, primary_keys: Sequence[Any], use_partitioning: bool
) -> tuple[pa.Table, list[str]]:
    """Drop all but the last occurrence of each PK (+ partition) tuple in a batch.

    Returns the batch and the keys it was deduplicated on. The batch comes back as it is when no key
    repeats, or when none of `primary_keys` is a column of it.
    """
    dedupe_keys = [n for x in primary_keys if (n := normalize_column_name(x)) in data.column_names]
    if not dedupe_keys:
        return data, []
    if use_partitioning:
        dedupe_keys.append(PARTITION_KEY)
    return first_per_pk_table(data, dedupe_keys, keep="last"), dedupe_keys


def commit_members_tag(members: Sequence[tuple[str, int]]) -> str:
    """The `members` commit tag for a set that spans runs: `run_uuid:batch_index` per member."""
    return ",".join(f"{run_uuid}:{batch_index}" for run_uuid, batch_index in members)


_MAINTENANCE_OPERATIONS = frozenset({"OPTIMIZE", "VACUUM START", "VACUUM END"})
_MAX_HISTORY_SCAN = 2000


def commit_covers_batch(commit: dict[str, Any], run_uuid: str, batch_index: int) -> bool:
    """Whether this commit wrote `batch_index` of `run_uuid`, alone or as one member of a set.

    A write of several batches is tagged with the head's run and index under `run_uuid` and
    `batch_index`, the head run's members under `batch_indexes`, and every member of every run under
    `members` when the set spans runs, so a member's redelivery has to look in all three.
    """
    wanted = str(batch_index)
    wanted_member = f"{run_uuid}:{wanted}"
    for layout in _commit_metadata_layouts(commit):
        members = layout.get("members")
        if isinstance(members, str) and wanted_member in members.split(","):
            return True
        if layout.get("run_uuid") != run_uuid:
            continue
        if layout.get("batch_index") == wanted:
            return True
        indexes = layout.get("batch_indexes")
        if isinstance(indexes, str) and wanted in indexes.split(","):
            return True
    return False


class DeltaWriter:
    """The core write/merge path for one schema's Delta table, plus commit-metadata idempotency.

    Stateless over a `DeltaTableRef`, which holds the cached table handle and the first-sync
    flag — construct one at the call site. Tagging commits with `commit_metadata` and reading the
    tags back (`has_batch_been_committed`) live together because they are two halves of one
    contract: only the terminal commit of a multi-commit write may carry the tag, or a redelivery
    after a mid-write crash would treat the batch as done and lose data.
    """

    def __init__(self, table: "DeltaTableRef") -> None:
        self._table = table
        self._logger = table.logger
        self._deltalite_file_count_change: int | None = None

    @property
    def deltalite_file_count_change(self) -> int | None:
        """The change in the table's file count from the deltalite commit of the last `write`, or
        None when deltalite did not commit that write. The handle `write` returns is one commit
        behind after a deltalite commit, so this is what its file list is off by."""
        return self._deltalite_file_count_change

    async def _dedupe_incremental_batch(
        self, data: pa.Table, primary_keys: Sequence[Any], use_partitioning: bool
    ) -> pa.Table:
        deduped, dedupe_keys = dedupe_incremental_batch(data, primary_keys, use_partitioning)
        dropped = data.num_rows - deduped.num_rows
        if dropped > 0:
            await self._logger.awarning(
                f"write: dropped {dropped} duplicate primary-key rows "
                f"(keys={dedupe_keys}) from a batch of {data.num_rows} before writing"
            )
        return deduped

    async def _fallback_partition_size(
        self, existing_delta_table: deltalake.DeltaTable, data: pa.Table, use_partitioning: bool
    ) -> tuple[int | None, int]:
        """Largest at-rest partition the delta-rs MERGE would touch, and the budget it must fit.

        Reads the in-memory Delta log only, and runs only when deltalite has already failed. The
        size is None when it cannot be measured, and the caller then keeps the fallback.
        """
        # Lazy: the controller pulls in the Django models and the pipeline_v3 chain — circular.
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition import (
            measure_partition_bytes,
        )
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
            target_partition_bytes,
        )

        budget_bytes = target_partition_bytes()
        try:
            sizes = await asyncio.to_thread(measure_partition_bytes, existing_delta_table)
            if use_partitioning and PARTITION_KEY in data.column_names:
                touched = {str(v) for v in pc.unique(data[PARTITION_KEY]).to_pylist()}
                sizes = {k: v for k, v in sizes.items() if k is not None and k in touched}
            return max(sizes.values(), default=0), budget_bytes
        except Exception as e:  # noqa: BLE001 - a failed measurement keeps the fallback
            await self._logger.awarning(f"could not measure the merge partition size before the fallback: {e}")
            return None, budget_bytes

    async def _write_via_deltalite(
        self,
        *,
        existing_delta_table: deltalake.DeltaTable,
        data: pa.Table,
        normalized_primary_keys: list[str],
        use_partitioning: bool,
        commit_metadata: dict[str, str] | None,
    ) -> bool:
        """Perform the incremental merge via deltalite instead of the delta-rs MERGE.

        Returns True if deltalite committed the write (caller then skips the delta-rs MERGE), or False
        to fall back to the MERGE. Falls back on *anything* — import failure, deltalite error / commit
        conflict / refusal — so deltalite can only change which engine writes, never whether the sync
        succeeds; the worst case is the delta-rs behaviour that predates it.

        Every incremental merge with primary keys now goes through here. The rollout flag this used to
        consult was evaluated on the hot path before every merge — two Postgres queries plus a
        non-local ``feature_enabled`` call per batch — and is gone.
        """
        if not normalized_primary_keys:
            return False

        # Cached per job, so only the first batch of a sync in this process evaluates the flag.
        pk_index = await pk_index_mode_for_job(self._table.job)

        # Only the upsert *commit* gates the fallback: a pre-commit failure means
        # nothing was written, so we re-run the delta-rs MERGE. Anything AFTER the commit is best-effort
        # bookkeeping and must NOT return False — otherwise the MERGE would re-run on top of deltalite's
        # already-committed write. (Lazy metrics import keeps the heavy pipeline_v3 chain off the module
        # import path — circular.)
        try:
            import deltalite

            from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.deltalite_handles import (
                get_handle_cache,
            )
            from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.memory_governor import (
                estimate_rewrite_profile,
                get_governor,
            )
            from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.row_group_sizes import (
                RowGroupSizeReader,
            )
            from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
                DELTALITE_WRITE_DURATION_SECONDS,
                DELTALITE_WRITE_TOTAL,
            )

            uri = await self._table.get_table_uri()
            storage_options = self._table.get_storage_options()
            partition_key = PARTITION_KEY if use_partitioning else None
            n_partitions = (
                pc.count_distinct(data[PARTITION_KEY]).as_py()
                if use_partitioning and PARTITION_KEY in data.column_names
                else None
            )
            # The delta-rs handle was opened from the live log this batch, so it says which table
            # (and which version of it) a cached deltalite handle must match to be reused.
            live_identity = _delta_table_identity(existing_delta_table, self._table)

            # Capacity planning: size this upsert's knobs to a fixed per-upsert slice of pod memory,
            # so all MAX_CONCURRENT_ACTIVITIES upserts on this process are guaranteed to fit. deltalite
            # always writes — the governor never falls back to the delta-rs MERGE for capacity, because
            # the MERGE is the *more* memory-hungry path. A source too big for its slice just runs with
            # the smallest plan (governor logs a capacity_exceeded ops signal). The shape of the files
            # the merge can rewrite comes from the handle's add actions. Footers of large candidate
            # files are read only when their whole sizes keep the plan narrow.
            governor = get_governor()
            row_group_reader = (
                RowGroupSizeReader(uri, storage_options)
                if settings.DATA_WAREHOUSE_DELTALITE_GOVERNOR_ROW_GROUP_SIZING
                else None
            )
            rewrite = (
                await asyncio.to_thread(
                    estimate_rewrite_profile,
                    existing_delta_table,
                    data,
                    partition_key,
                    normalized_primary_keys,
                    row_group_reader,
                    functools.partial(
                        governor.row_groups_can_widen, source_bytes=data.nbytes, n_partitions=n_partitions
                    ),
                )
                if governor.config.mode != "off"
                else None
            )
            max_row_group_bytes = settings.DATA_WAREHOUSE_DELTALITE_MAX_ROW_GROUP_BYTES
            # Passed only to turn the cache off, so a deltalite build without the argument keeps working.
            # A probe-cache hit skips the persisted index, so shadow mode turns the cache off to compare
            # every candidate file with the index.
            use_probe_cache = settings.DATA_WAREHOUSE_DELTALITE_PROBE_CACHE and pk_index != "shadow"
            probe_cache_kwargs = {} if use_probe_cache else {"use_probe_cache": False}
            async with governor.admit(source_bytes=data.nbytes, n_partitions=n_partitions, rewrite=rewrite) as adm:

                def _run_upsert(table: Any, upsert_kwargs: dict[str, int]) -> Any:
                    return table.upsert(
                        data,
                        list(normalized_primary_keys),
                        partition_key,
                        commit_metadata=commit_metadata,
                        max_row_group_bytes=max_row_group_bytes if max_row_group_bytes > 0 else None,
                        pk_index=pk_index,
                        **probe_cache_kwargs,
                        **upsert_parallelism_kwargs(upsert_kwargs),
                    )

                def _upsert(upsert_kwargs: dict[str, int] = adm.upsert_kwargs) -> Any:
                    if live_identity is None:
                        return _run_upsert(deltalite.DeltaLiteTable.open(uri, storage_options), upsert_kwargs)
                    table_id, table_version = live_identity
                    with get_handle_cache().lease(
                        uri, storage_options=storage_options, table_id=table_id, table_version=table_version
                    ) as table:
                        return _run_upsert(table, upsert_kwargs)

                started = time.perf_counter()
                stats = await asyncio.to_thread(_upsert)
                duration_s = time.perf_counter() - started
        except Exception as e:  # noqa: BLE001 - pre-commit failure: nothing committed, fall back to MERGE
            partition_bytes, budget_bytes = await self._fallback_partition_size(
                existing_delta_table, data, use_partitioning
            )
            if partition_bytes is not None and partition_bytes > budget_bytes:
                await self._logger.awarning(
                    "deltalite write failed; refusing the delta-rs MERGE fallback above the merge budget",
                    schema_id=str(self._table.job.schema_id),
                    partition_bytes=partition_bytes,
                    budget_bytes=budget_bytes,
                    error=str(e),
                )
                with contextlib.suppress(Exception):
                    DELTALITE_WRITE_TOTAL.labels(outcome="fallback_refused").inc()
                raise DeltaliteFallbackRefusedError(
                    f"deltalite write failed and the largest touched partition ({partition_bytes} bytes) "
                    f"is above the delta-rs MERGE budget ({budget_bytes} bytes)"
                ) from e
            await self._logger.awarning(
                f"deltalite write failed; falling back to delta-rs MERGE (sync unaffected): {e}"
            )
            try:
                DELTALITE_WRITE_TOTAL.labels(outcome="fallback").inc()
            except Exception:  # noqa: BLE001 - the metrics import itself failed; the warning is enough
                pass
            return False

        # Committed — the real table is now deltalite's output. The delta-rs handle is not refreshed
        # here: that costs a log listing per batch, and most batches never read the handle's version
        # or file list again. The ref refreshes it on the next `get_delta_table` call instead.
        self._table.note_deltalite_commit(_committed_version(stats))
        self._deltalite_file_count_change = _committed_file_count_change(stats)

        # NOTHING past this point may raise into the caller: an exception here would leave
        # `deltalite_wrote` unset and either fail/retry the sync or re-run the delta-rs MERGE on top of
        # deltalite's already-committed write. So every post-commit step (log, metric) is wrapped
        # best-effort and we always return True.
        try:
            # Structured, parseable stats (parity with the old `Delta Merge Stats: {json}` line): every
            # UpsertStats field becomes its own log key, plus the wall-clock duration. `_deltalite_write_stats`
            # enumerates the pyo3 getters, so fields added crate-side later (e.g. per-phase timings) flow
            # through here without a code change.
            await self._logger.ainfo(
                "deltalite write: committed",
                duration_ms=round(duration_s * 1000),
                governor_mode=adm.mode,
                governor_predicted_peak_mb=adm.predicted_peak_mb,
                governor_predicted_inuse_mb=adm.estimate.inuse_mb if adm.estimate else None,
                governor_reader_mb=adm.estimate.reader_mb if adm.estimate else None,
                governor_writer_mb=adm.estimate.writer_mb if adm.estimate else None,
                governor_budget_mb=adm.budget_mb,
                governor_capacity_exceeded=adm.capacity_exceeded,
                governor_mpp=adm.planned_mpp,
                governor_mpf=adm.planned_mpf,
                governor_max_row_group_mb=adm.max_row_group_mb,
                governor_row_group_sized_files=adm.row_group_sized_files,
                governor_footers_read=adm.footers_read,
                governor_rewrite_total_mb=adm.rewrite_total_mb,
                governor_rewrite_files=adm.rewrite_files,
                governor_columns=adm.columns,
                governor_reserved_slots=adm.reserved_slots,
                governor_wait_ms=adm.wait_ms,
                governor_wait_timed_out=adm.wait_timed_out,
                governor_borrow_slots=adm.borrow_slots,
                governor_borrow_mpp=adm.borrow_mpp,
                governor_borrow_mpf=adm.borrow_mpf,
                governor_borrow_applied=adm.borrow_applied,
                # Process-wide RSS while this upsert ran; filter on max_concurrent_upserts == 1 for
                # a clean per-upsert signal.
                governor_peak_rss_mb=adm.rss.peak_mb if adm.rss else None,
                governor_rss_delta_mb=adm.rss.delta_mb if adm.rss else None,
                governor_rss_samples=adm.rss.samples if adm.rss else None,
                governor_concurrent_upserts=adm.concurrent_upserts,
                governor_max_concurrent_upserts=adm.rss.max_concurrent if adm.rss else None,
                row_group_cap_bytes=max_row_group_bytes,
                max_parallel_partitions=upsert_parallelism_kwargs(adm.upsert_kwargs)["max_parallel_partitions"],
                pk_index_mode=pk_index,
                **_shadow_compared_files(stats, pk_index),
                **_deltalite_write_stats(stats),
            )
            DELTALITE_WRITE_TOTAL.labels(outcome="written").inc()
            DELTALITE_WRITE_DURATION_SECONDS.observe(duration_s)
            _record_pk_index_metrics(
                stats, pk_index, team_id=self._table.job.team_id, schema_id=self._table.job.schema_id
            )
        except Exception as e:  # noqa: BLE001 - the write is committed; bookkeeping must never raise
            with contextlib.suppress(Exception):
                await self._logger.awarning(f"deltalite write committed but post-commit bookkeeping failed: {e}")
        return True

    async def write(
        self,
        data: pa.Table,
        write_type: Literal["incremental", "full_refresh", "append"],
        should_overwrite_table: bool,
        primary_keys: Sequence[Any] | None,
        progress_callback: Callable[[], None] | None = None,
        commit_metadata: dict[str, str] | None = None,
    ) -> deltalake.DeltaTable:
        # `.nbytes` rather than the slice-accurate accounting: tables reaching the writer are
        # materialised chunks, not zero-copy slices, and the merge working set scales with the full
        # buffers delta-rs will read anyway. This reports the merge *input* only — the decompressed
        # target-partition working set lives inside delta-rs/DataFusion where we can't observe it,
        # and under deltalite the memory governor bounds it; the input batch is the per-activity
        # share we can actually attribute.
        report_phase("merge")
        report_buffer_bytes(data.nbytes)
        self._deltalite_file_count_change = None

        # Guard against delta-rs aborting the worker on misaligned decimal buffers (see
        # realign_decimal_buffers). Sub-tables derived below via filter()/take() are
        # freshly allocated by pyarrow and so inherit safe alignment.
        data = realign_decimal_buffers(data)

        # A source can declare a column NOT NULL and still send nulls in it, and every delta path
        # below refuses such a batch. Correct the claim first, which also creates a new table with
        # nullability that matches its data (see relax_batch_nullability).
        data = relax_batch_nullability(data)

        # A write that overwrites the table gives the same result with or without a table there, so
        # a probe that the caller made through the same ref a moment ago is enough. Any other write
        # looks again: a table that another writer created since then must be appended to, not
        # replaced.
        delta_table = await self._table.get_delta_table(allow_known_missing=should_overwrite_table)

        if delta_table:
            delta_table = await evolve_delta_schema(delta_table, data.schema)

        is_first_sync = self._table.is_first_sync
        await self._logger.adebug(
            f"write: is_first_sync = {is_first_sync}. should_overwrite_table = {should_overwrite_table}"
        )

        use_partitioning = False
        if PARTITION_KEY in data.column_names:
            use_partitioning = True
            await self._logger.adebug(f"Using partitioning on {PARTITION_KEY}")

        # The column can exist without the table being partitioned by it; defer to the
        # table's real partition_columns or delta-rs rejects the write as a mismatch.
        if use_partitioning and delta_table is not None:
            existing_partition_columns = getattr(delta_table.metadata(), "partition_columns", None) or []
            if PARTITION_KEY not in existing_partition_columns:
                use_partitioning = False
                await self._logger.adebug(
                    f"Existing table is not partitioned by {PARTITION_KEY}; skipping partitioning to match its layout"
                )

        commit_properties: deltalake.CommitProperties | None = (
            deltalake.CommitProperties(custom_metadata=commit_metadata) if commit_metadata else None
        )

        if write_type == "incremental" and primary_keys:
            # Sources can emit the same key twice in one batch (re-listed parents, retried
            # pages, genuinely non-unique upstream ids). The merge treats PK (+ partition)
            # as row identity, and duplicates on the source side either error the merge or
            # get double-inserted by `when_not_matched_insert_all` — after which every later
            # merge multi-matches those rows and blows up. Keep only the last occurrence.
            data = await self._dedupe_incremental_batch(data, primary_keys, use_partitioning)

        if write_type == "incremental" and delta_table is not None and not is_first_sync:
            if not primary_keys or len(primary_keys) == 0:
                raise MissingPrimaryKeysException()

            # The merge casts every source column to its stored column type; a scale-heavy decimal
            # column (e.g. decimal128(38, 32)) overflows that cast on larger values. Align to the
            # stored types up front so the merge cast is a no-op, or raise a clean reset signal.
            data = align_incoming_decimals_to_delta(data, delta_table.schema())

            existing_delta_table = delta_table

            await self._logger.adebug(f"write: merging...")

            # Normalize keys and check the keys actually exist in the dataset
            py_table_column_names = data.column_names
            normalized_primary_keys: list[str] = []
            for x in primary_keys:
                n = normalize_column_name(x)
                if n in py_table_column_names:
                    normalized_primary_keys.append(n)

            if not normalized_primary_keys:
                # None of the configured primary key columns survived into this batch (e.g. a stale
                # persisted key name that no longer matches the source's columns). Left unguarded, the
                # unpartitioned path below joins an empty predicate_ops into "" and hands delta-rs an
                # empty predicate, which its SQL parser rejects with an opaque "Expected: an expression,
                # found: EOF" — and the partitioned path would merge on partition alone, matching rows
                # that were never actually the same record. Fail clearly instead of either.
                raise MissingPrimaryKeysException(
                    f"{MISSING_PRIMARY_KEYS_ERROR}: none of {list(primary_keys)!r} were found in the "
                    f"synced data (columns: {py_table_column_names!r})"
                )

            predicate_ops = _merge_predicate_ops(normalized_primary_keys)

            # Phase 2 canary: try deltalite for the real merge. On success the delta-rs MERGE (and the
            # now-redundant forward shadow) below are skipped; on any failure this returns False and we
            # fall through to the MERGE, so a deltalite issue can never fail the sync.
            deltalite_wrote = await self._write_via_deltalite(
                existing_delta_table=existing_delta_table,
                data=data,
                normalized_primary_keys=normalized_primary_keys,
                use_partitioning=use_partitioning,
                commit_metadata=commit_metadata,
            )

            if not deltalite_wrote:
                # A batch with nulls in a column the table declares non-nullable: deltalite relaxes
                # the column to nullable in the table metadata and writes, but the delta-rs MERGE
                # cannot relax in place and would silently write the nulls under a schema that
                # denies them. Guard only the fallback path with the reset signal.
                raise_on_nullability_drift(data, delta_table.schema())

            if not deltalite_wrote and use_partitioning:
                predicate_ops.append(f"source.{PARTITION_KEY} = target.{PARTITION_KEY}")

                # Group the table by the partition key and merge multiple times with streamed_exec=True for optimised merging
                unique_partitions = list(pc.unique(data[PARTITION_KEY]))

                await self._logger.adebug(f"Running {len(unique_partitions)} optimised merges")

                # Only tag the FINAL partition merge with `commit_properties`. Intermediate
                # merges must remain untagged so a crash mid-loop doesn't leave behind a
                # tagged commit that would cause `has_batch_been_committed` to skip the
                # remaining partitions on Kafka redelivery (which would lose data).
                last_partition_index = len(unique_partitions) - 1
                for i, partition in enumerate(unique_partitions):
                    partition_predicate_ops = predicate_ops.copy()
                    partition_predicate_ops.append(f"target.{PARTITION_KEY} = '{partition}'")
                    predicate = " AND ".join(partition_predicate_ops)

                    filtered_table = data.filter(pc.equal(data[PARTITION_KEY], partition))

                    await self._logger.adebug(f"Merging partition={partition} with predicate={predicate}")

                    merge_commit_properties = commit_properties if i == last_partition_index else None

                    # Bind the current loop values as defaults so a conflict retry (which re-calls
                    # this closure) can't accidentally pick up a later iteration's values.
                    def _do_merge(
                        filtered_table: pa.Table = filtered_table,
                        predicate: str = predicate,
                        merge_commit_properties: deltalake.CommitProperties | None = merge_commit_properties,
                    ) -> dict:
                        return (
                            existing_delta_table.merge(
                                source=filtered_table,
                                source_alias="source",
                                target_alias="target",
                                predicate=predicate,
                                streamed_exec=True,
                                commit_properties=merge_commit_properties,
                                **delta_merge_spill_kwargs(),
                            )
                            .when_matched_update_all()
                            .when_not_matched_insert_all()
                            .execute()
                        )

                    merge_stats = await execute_with_conflict_retry(
                        existing_delta_table, _do_merge, "write: merge", self._logger
                    )

                    await self._logger.adebug(f"Delta Merge Stats: {json.dumps(merge_stats)}")

                    if progress_callback:
                        progress_callback()
            elif not deltalite_wrote:
                # Single merge call → safe to tag directly; this is the terminal commit.
                def _do_merge_unpartitioned(data: pa.Table, predicate_ops: list[str]):
                    return (
                        existing_delta_table.merge(
                            source=data,
                            source_alias="source",
                            target_alias="target",
                            predicate=" AND ".join(predicate_ops),
                            streamed_exec=False,
                            commit_properties=commit_properties,
                            **delta_merge_spill_kwargs(),
                        )
                        .when_matched_update_all()
                        .when_not_matched_insert_all()
                        .execute()
                    )

                merge_stats = await execute_with_conflict_retry(
                    existing_delta_table,
                    lambda: _do_merge_unpartitioned(data, predicate_ops),
                    "write: merge",
                    self._logger,
                )
                await self._logger.adebug(f"Delta Merge Stats: {json.dumps(merge_stats)}")
        elif (
            write_type == "full_refresh"
            or (write_type == "incremental" and delta_table is None)
            or (write_type == "incremental" and is_first_sync)
        ):
            mode: Literal["error", "append", "overwrite", "ignore"] = "append"
            schema_mode: Literal["merge", "overwrite"] | None = "merge"
            if should_overwrite_table or delta_table is None:
                mode = "overwrite"
                schema_mode = "overwrite"

            await self._logger.adebug(f"write: mode = {mode}")

            if delta_table is None:
                storage_options = self._table.get_storage_options()
                delta_uri = await self._table.get_table_uri()
                # mode="ignore": a zombie Temporal attempt (heartbeat-timed-out but still running
                # while its retry starts — see this package's README) or a stale get_delta_table()
                # check can race another writer that already created this table. "ignore" opens
                # the winner's table instead of erroring; the write below then applies our data on
                # top of it, so the race can only change who created the table, never the outcome.
                delta_table = await asyncio.to_thread(
                    deltalake.DeltaTable.create,
                    table_uri=delta_uri,
                    schema=data.schema,
                    storage_options=storage_options,
                    partition_by=PARTITION_KEY if use_partitioning else None,
                    mode="ignore",
                    configuration=DELTA_TABLE_PROPERTIES,
                )
                self._table.adopt_created_table(delta_table)

            if mode == "append":
                # Each batch of a full_refresh (or first incremental sync) infers its own decimal
                # types independently, same as the incremental-merge and append-continuation paths
                # above. Without reconciling to the table's already-established type here, a later
                # batch whose inferred scale is wider than an earlier one hits delta-rs's
                # merge-schema SchemaMismatchError, since schema_mode="merge" can't widen a stored
                # column's type in place.
                data = align_incoming_decimals_to_delta(data, delta_table.schema())

            # Bound outside the lambdas: mypy does not carry the None narrowing into a closure.
            overwrite_target = delta_table
            try:
                await execute_with_conflict_retry(
                    delta_table,
                    lambda: _write_deltalake(
                        overwrite_target,
                        data,
                        partition_by=PARTITION_KEY if use_partitioning else None,
                        mode=mode,
                        schema_mode=schema_mode,
                        commit_properties=commit_properties,
                    ),
                    "write: overwrite",
                    self._logger,
                )
            except deltalake.exceptions.SchemaMismatchError as e:
                await self._logger.adebug("SchemaMismatchError: attempting to overwrite schema instead", exc_info=e)
                capture_exception(e)

                await execute_with_conflict_retry(
                    delta_table,
                    lambda: _write_deltalake(
                        overwrite_target,
                        data,
                        partition_by=None,
                        mode=mode,
                        schema_mode="overwrite",
                        commit_properties=commit_properties,
                    ),
                    "write: overwrite (schema retry)",
                    self._logger,
                )
        elif write_type == "append":
            if delta_table is None:
                storage_options = self._table.get_storage_options()
                delta_uri = await self._table.get_table_uri()
                # See the full_refresh branch above for why mode="ignore" is required here.
                delta_table = await asyncio.to_thread(
                    deltalake.DeltaTable.create,
                    table_uri=delta_uri,
                    schema=data.schema,
                    storage_options=storage_options,
                    partition_by=PARTITION_KEY if use_partitioning else None,
                    mode="ignore",
                    configuration=DELTA_TABLE_PROPERTIES,
                )
                self._table.adopt_created_table(delta_table)
            else:
                # An append re-casts each source column to its stored type, same as a merge. A decimal
                # column that outgrew decimal128 arrives here as text (decimal256 renders to string),
                # and delta-rs can't parse the scientific notation arrow emits for scale-heavy zeros
                # (e.g. '0E-18') back into the stored decimal — an opaque DeltaError that retries
                # forever. Align to the stored decimal types up front, exactly as the merge path does.
                data = align_incoming_decimals_to_delta(data, delta_table.schema())

            await self._logger.adebug(f"write: write_type = append")

            append_target = delta_table
            await execute_with_conflict_retry(
                delta_table,
                lambda: _write_deltalake(
                    append_target,
                    data,
                    partition_by=PARTITION_KEY if use_partitioning else None,
                    mode="append",
                    schema_mode="merge",
                    commit_properties=commit_properties,
                ),
                "write: append",
                self._logger,
            )

        # After a deltalite write the handle is one commit behind the log. The property check reads
        # only the table configuration, which deltalite never changes, and the commit it may make
        # goes through delta-rs's own conflict check, which rejects a commit built on a superseded
        # metadata and lets `execute_with_conflict_retry` refresh and retry. The returned handle
        # carries the same lag; a caller that needs the version or the file list must read them
        # through `get_delta_table()`, which catches the handle up.
        delta_table = await self._table.get_delta_table(allow_stale=True)
        assert delta_table is not None

        merges = write_type == "incremental" and bool(primary_keys)
        await ensure_table_properties(delta_table, self._logger, merge_batch=data if merges else None)

        return delta_table

    async def restore(self, version: int, commit_metadata: dict[str, str] | None = None) -> dict[str, Any]:
        """Put the table back to the data and schema it had at `version`.

        The restore is one commit that removes the files added after `version` and adds back the
        files removed after it. It reads and writes the log only. It fails when a file of `version`
        is gone, which a vacuum can cause.
        """
        delta_table = await self._table.get_delta_table()
        if delta_table is None:
            return {}
        commit_properties: deltalake.CommitProperties | None = (
            deltalake.CommitProperties(custom_metadata=commit_metadata) if commit_metadata else None
        )
        restore_target = delta_table
        restore_metrics = await execute_with_conflict_retry(
            delta_table,
            lambda: restore_target.restore(version, commit_properties=commit_properties),
            "restore",
            self._logger,
            conflict_retries=0,
        )
        # The deltalite handle of this table still describes the files that the restore removed.
        self._table.invalidate_cached_table()
        return restore_metrics

    async def value_locations(self, column: str) -> ValueLocations | None:
        """The distinct non-null values of a text `column` and the partitions that hold them, or None
        when the table or the column is missing.

        Every data file is read, but only that column, and `VALUE_SCAN_CONCURRENCY` files at once.
        The read of a file is a few object storage requests that each wait a round trip, so a read
        of one file at a time spends almost all of its time waiting.
        """
        delta_table = await self._table.get_delta_table()
        if delta_table is None or column not in {field.name for field in delta_table.schema().fields}:
            return None
        dataset = delta_table.to_pyarrow_dataset()
        partition_columns = tuple(delta_table.metadata().partition_columns)
        if not all(_is_text_type(dataset.schema.field(name).type) for name in partition_columns):
            # A predicate compares a partition column with text literals, so other types can't scope it.
            partition_columns = ()
        read_schema = pa.schema([dataset.schema.field(column)])

        def _read_file(fragment: ds.Fragment) -> tuple[tuple[str | None, ...], set[str]]:
            keys = ds.get_partition_keys(fragment.partition_expression)
            # A null partition value has no key, because its expression is `is_null` and not an equality.
            partition = tuple(None if keys.get(name) is None else str(keys[name]) for name in partition_columns)
            values: set[str] = set()
            # `schema` reads the column as null from a file written before the column existed.
            for batch in fragment.to_batches(
                schema=read_schema, columns=[column], batch_size=VALUE_SCAN_BATCH_ROWS, use_threads=False
            ):
                values.update(str(value) for value in pc.unique(batch.column(0)).drop_null().to_pylist())
            return partition, values

        def _scan() -> ValueLocations:
            partitions_by_value: dict[str, set[tuple[str | None, ...]]] = {}
            files = 0
            with ThreadPoolExecutor(max_workers=VALUE_SCAN_CONCURRENCY) as executor:
                for partition, values in executor.map(_read_file, dataset.get_fragments()):
                    files += 1
                    for value in values:
                        partitions_by_value.setdefault(value, set()).add(partition)
            return ValueLocations(
                partition_columns=partition_columns,
                partitions_by_value={value: frozenset(found) for value, found in partitions_by_value.items()},
                files_read=files,
            )

        return await asyncio.to_thread(_scan)

    async def delete_where(
        self,
        column: str,
        values: Iterable[str],
        *,
        locations: ValueLocations | None = None,
        chunk_size: int = DELETE_VALUES_PER_COMMIT,
        commit_metadata: dict[str, str] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> int:
        """Delete the rows whose text `column` holds one of `values`, and return how many went.

        Each commit names at most `chunk_size` values, which keeps the predicate small enough to
        plan. A crash between commits leaves some values deleted, so a caller must be able to run
        the same delete again. `before_commit` runs before each commit.

        `locations` from `value_locations` of the same `column` makes the delete skip the values the
        table doesn't hold, and limits each commit to the partitions that hold its values. Without
        that limit, a delete reads every data file, because the statistics of a long text value are
        truncated and a common prefix then makes every file match.

        Never pass a batch tag in `commit_metadata`: `has_batch_been_committed` would then skip the
        write of a batch whose delete committed and whose write did not.
        """
        delta_table = await self._table.get_delta_table()
        ordered = sorted(set(values))
        if locations is not None:
            ordered = [value for value in ordered if value in locations.partitions_by_value]
        if delta_table is None or not ordered:
            return 0
        commit_properties = deltalake.CommitProperties(custom_metadata=commit_metadata) if commit_metadata else None
        target = delta_table
        deleted = 0
        for start in range(0, len(ordered), chunk_size):
            chunk = ordered[start : start + chunk_size]
            literals = ", ".join(_sql_string_literal(value) for value in chunk)
            predicate = f"{_sql_identifier(column)} IN ({literals})"
            if locations is not None and locations.partition_columns:
                partitions = set().union(*(locations.partitions_by_value[value] for value in chunk))
                predicate = f"{predicate} AND ({_partition_predicate(locations.partition_columns, partitions)})"

            # Inside the operation, so a retry after a commit conflict checks ownership again.
            def _delete(predicate: str = predicate) -> dict[str, Any]:
                if before_commit is not None:
                    before_commit()
                return target.delete(predicate, commit_properties=commit_properties)

            metrics = await execute_with_conflict_retry(
                target,
                _delete,
                "delete_where",
                self._logger,
            )
            deleted += int(metrics.get("num_deleted_rows") or 0)
        return deleted

    async def _read_history(self, delta_table: deltalake.DeltaTable, limit: int) -> list[dict[str, Any]]:
        """Read delta commit history, classifying object-store errors the same way every other
        read/write here already does (see `execute_with_conflict_retry`), instead of letting one
        reach the caller as a bare, unclassified OSError/DeltaError.

        Checked in the same order as `execute_with_conflict_retry`: a permission denial first, since
        the broad transient-error matcher's "Generic S3 error" needle also prefixes a permanent
        privilege refusal, and classifying that as transient would silently drop a reportable bug.
        """
        try:
            return await asyncio.to_thread(delta_table.history, limit=limit)
        except (OSError, deltalake.exceptions.DeltaError) as e:
            if is_object_store_permission_denied(e):
                await self._logger.awarning(f"history: the object store denied the read ({type(e).__name__})")
                raise ObjectStorePermissionDeniedError(OBJECT_STORE_PERMISSION_DENIED_MESSAGE) from e
            if is_transient_object_store_error(e):
                await self._logger.awarning(f"history: transient object-store error, not reporting: {e}")
                raise TransientObjectStoreError(OBJECT_STORE_TRANSIENT_MESSAGE) from e
            raise

    async def has_commit_with_metadata(self, match: dict[str, str], *, scan_limit: int = 50) -> bool:
        """Check whether any recent delta commit has custom metadata matching all entries in `match`.

        Used to detect that a given (run_uuid, batch_index) has already been written
        even when a faster external dedup cache (e.g. Redis) is missing the marker —
        the canonical case is a writer crash between a successful `write`
        and the subsequent cache update.

        delta-rs `history()` returns commits where `CommitProperties.custom_metadata`
        entries are flattened directly into the commit dict alongside `operation`,
        `timestamp`, etc. Older versions nested them under a `userMetadata` key, so
        we accept both layouts for forward compatibility.
        """
        delta_table = await self._table.get_delta_table()
        if delta_table is None:
            return False

        history = await self._read_history(delta_table, scan_limit)

        for commit in history:
            if commit_matches(commit, match):
                return True

        return False

    async def has_batch_been_committed(self, run_uuid: str, batch_index: int, *, scan_limit: int = 50) -> bool:
        """Check whether a specific (run_uuid, batch_index) has already been committed to delta,
        on its own or as a member of a coalesced write (see `commit_covers_batch`).

        The scan covers the last `scan_limit` commits that wrote data. A chunked compaction can commit
        many times after the batch write, so compaction and vacuum commits do not use up the window.
        """
        delta_table = await self._table.get_delta_table()
        if delta_table is None:
            return False

        limit = scan_limit
        while True:
            history = await self._read_history(delta_table, limit)
            if any(commit_covers_batch(commit, run_uuid, batch_index) for commit in history):
                return True
            data_commits = sum(1 for commit in history if commit.get("operation") not in _MAINTENANCE_OPERATIONS)
            if len(history) < limit or data_commits >= scan_limit or limit >= _MAX_HISTORY_SCAN:
                return False
            limit = min(limit * 2, _MAX_HISTORY_SCAN)
