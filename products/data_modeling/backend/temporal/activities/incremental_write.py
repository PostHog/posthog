"""Upsert a batch of materialized rows into an existing Delta table, via deltalite.

deltalite rather than delta-rs's MERGE because it commits once per batch instead of once per
partition, keeps memory bounded, re-plans internally on a commit conflict, and — the reason that
matters most here — has no DataFusion in its dependency tree. delta-rs's MERGE routes through
DataFusion, which lowercases identifiers and then cannot resolve them again; data modeling is this
codebase's main producer of camelCase columns, so that path is a live hazard for us specifically.

deltalite's contract differs from MERGE's in four ways that each need handling rather than trust:

1. A NULL in a key column never matches, so the row is inserted instead of updated and the table
   gains a duplicate on every run, silently, forever.
2. Duplicate keys within one batch are a hard error that aborts the whole upsert.
3. There is no schema evolution. An extra source column errors; a *missing* one is null-padded,
   which overwrites the stored value with NULL.
4. It cannot create a table, only open one.

The first three are checked here, before the write, so each surfaces as a message naming the
column rather than as a Rust error or as quiet drift. The fourth is why the full-refresh path
stays on delta-rs.
"""

import json
import shutil
import struct
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional

from django.conf import settings

import pyarrow as pa
import pyarrow.compute as pc
from pyarrow.lib import concat_batches

from posthog.temporal.common.errors import NonReportableError

# Exact duplicate detection has to remember every distinct key a run has produced. Past this budget
# the keys move to a local SQLite index, so a huge materialization cannot OOM the worker. Peak memory
# of the in-memory check is about this state plus one slice, and a worker runs many activities at
# once, so the budget has to stay a small share of a pod.
MAX_UNIQUE_KEY_CHECK_BYTES = 1024 * 1024 * 1024

# The spilled index shares the worker's temporary disk with every other activity on it. Past this
# size, or once that disk has less than the reserve free, the check fails the run loudly rather than
# filling the disk under its neighbors.
MAX_UNIQUE_KEY_SPILL_BYTES = 4 * 1024 * 1024 * 1024
MIN_FREE_SPILL_DISK_BYTES = 2 * 1024 * 1024 * 1024
_SPILL_FILE = "keys.sqlite3"

# A materialization batch is about 100 MB, so a narrow key-only table sends ~12M rows at once, and the
# group-by hash table for that many rows dwarfs the stored keys. Checking in slices keeps that bounded.
UNIQUE_KEY_CHECK_SLICE_ROWS = 1_000_000

_ROW_NUMBER = "__ph_row_number"
_FIRST_ROW_NUMBER = f"{_ROW_NUMBER}_min"


class IncrementalWriteError(Exception):
    """A batch cannot be safely upserted. Carries a message meant for the run's error field."""


class DuplicateUniqueKeyError(IncrementalWriteError, NonReportableError):
    """The unique key matches more than one row of the query's result. A rebuild reads every row the
    failed window read, so a retry or a full refresh fails on the same repeat, after a longer scan."""


class UniqueKeyCapError(IncrementalWriteError):
    """The run produced more distinct keys than the check can hold on disk. A smaller window of the
    incremental key produces fewer keys, so a windowed build retries the window at half its span."""


class _TrackerClosed(Exception):
    """The run closed the tracker while a check was still running on its thread."""


class SchemaDriftError(IncrementalWriteError):
    """The query's output no longer matches the stored table.

    Separate from its parent because the caller reacts differently: it clears the watermark so the
    next attempt rebuilds the table at the new schema, instead of null-padding rows into the old one.
    """


class TableUnreadableError(IncrementalWriteError):
    """deltalite found no usable log for a table that opened earlier in the same run.

    The cause can be a storage listing glitch or a concurrent rewrite. An upsert cannot repair the
    table in place, so the caller clears the watermark and the retry rebuilds it.
    """


def assert_schema_matches(batch: pa.RecordBatch, target: pa.Schema) -> None:
    """Refuse to upsert unless the batch's columns and types match the table's exactly.

    deltalite null-pads a column the batch is missing, which would overwrite stored values with
    NULL, and errors on a column the table lacks. Neither is recoverable in place, so any drift
    routes to a full refresh instead.
    """
    batch_names = set(batch.schema.names)
    target_names = set(target.names)

    missing = sorted(target_names - batch_names)
    extra = sorted(batch_names - target_names)
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"no longer returns {', '.join(missing)}")
        if extra:
            parts.append(f"now returns {', '.join(extra)}")
        raise SchemaDriftError(f"The query's output changed: it {' and '.join(parts)}.")

    retyped = [
        f"{name} ({target.field(name).type} to {batch.schema.field(name).type})"
        for name in target.names
        if not batch.schema.field(name).type.equals(target.field(name).type)
    ]
    if retyped:
        raise SchemaDriftError(f"The query's column types changed: {', '.join(retyped)}.")


def assert_no_null_keys(batch: pa.RecordBatch, unique_key: tuple[str, ...]) -> None:
    """A null key can never match an existing row, so it would insert a duplicate every run."""
    for column in unique_key:
        null_count = pc.sum(pc.cast(pc.is_null(batch.column(column)), pa.int64())).as_py() or 0
        if null_count:
            raise IncrementalWriteError(
                f'Unique key column "{column}" is null in {null_count} row(s). A null key would add '
                f"duplicate rows on every run. Wrap it in coalesce() to give it a fallback value."
            )


def _spill_key(row: tuple[Any, ...]) -> str:
    # Arrow compares float keys by their bits: NaN payloads stay apart, and so do 0.0 and -0.0.
    values = [struct.pack(">d", value).hex() if isinstance(value, float) else value for value in row]
    return json.dumps(values, default=str, ensure_ascii=False, separators=(",", ":"))


class UniqueKeyTracker:
    """Exact unique-key enforcement across every batch of one materialization.

    Duplicate keys mean the declared unique key does not identify a row, and a duplicate is not
    deduplicated silently the way the import pipeline does: there a source genuinely emits a key
    twice, whereas here a duplicate means the config is wrong and quietly keeping one row would
    hide it. A per-batch check cannot see a duplicate split across batches — deltalite would turn
    it into an update, silently — so the distinct keys seen so far are carried across ``check``
    calls. Only key columns are retained, and a local SQLite index takes over when they exceed the
    memory budget. The index has its own disk budget, and hitting it fails the run loudly rather
    than quietly skipping verification.

    The caller must ``close`` the tracker when the run ends, including on cancellation. A check runs
    on an executor thread that cancelling the caller does not stop, so ``close`` also tells a running
    check to stop at its next chunk.

    In memory, each call groups only the new batch, then probes the stored keys with a hash join whose
    build side is that small grouped batch. The stored keys are kept as a list of per-batch chunks and
    are never merged into one buffer or inserted into a hash table again. Each call only looks them up
    in the batch's small table, which is much cheaper than regrouping everything seen so far.

    A caller that reads in ranges can wrap each range in ``begin_window`` and ``commit_window``. A
    range that fails is dropped with ``rollback_window``, and its keys leave the tracker, so the
    retry of that range is not counted as a repeat of its own earlier rows.
    """

    def __init__(
        self,
        unique_key: tuple[str, ...],
        max_bytes: int = MAX_UNIQUE_KEY_CHECK_BYTES,
        *,
        drop_repeated_keys: bool = False,
    ) -> None:
        self._columns = list(unique_key)
        self._max_bytes = max_bytes
        self._drop_repeated_keys = drop_repeated_keys
        self._seen_chunks: list[pa.Table] = []
        self._seen_bytes = 0
        self._spill: sqlite3.Connection | None = None
        self._spill_directory: TemporaryDirectory[str] | None = None
        # The chunks and bytes held in memory when the open window began, None without an open window.
        self._window_mark: tuple[int, int] | None = None
        self._running = threading.Lock()
        self._closed = threading.Event()

    def close(self) -> None:
        """Remove the spilled index. Safe to call from any thread: a running check stops at its next
        chunk and removes the index itself."""
        self._closed.set()
        if not self._running.acquire(blocking=False):
            return
        try:
            if self._spill is not None:
                self._spill.close()
            if self._spill_directory is not None:
                self._spill_directory.cleanup()
        finally:
            self._running.release()

    def begin_window(self) -> None:
        """Start a window whose keys ``rollback_window`` can take out again."""
        with self._running:
            self._raise_if_closed()
            self._window_mark = (len(self._seen_chunks), self._seen_bytes)

    def commit_window(self) -> None:
        """Keep the keys of the open window."""
        with self._running:
            self._window_mark = None
            if self._spill is not None and not self._closed.is_set():
                self._spill.commit()

    def rollback_window(self) -> None:
        """Forget every key the open window added."""
        with self._running:
            mark, self._window_mark = self._window_mark, None
            if mark is None or self._closed.is_set():
                return
            if self._spill is not None:
                # Keys stored before the window are committed. Only the window's own are rolled back.
                self._spill.rollback()
            else:
                del self._seen_chunks[mark[0] :]
                self._seen_bytes = mark[1]

    def _raise_if_closed(self) -> None:
        if self._closed.is_set():
            raise _TrackerClosed()

    def _duplicate_key_error(self, occurrences: int) -> DuplicateUniqueKeyError:
        return DuplicateUniqueKeyError(
            f"The unique key ({', '.join(self._columns)}) does not identify a single row: one key "
            f"appears {occurrences} times in this run's result. Add the columns that tell those rows apart."
        )

    def _raise_if_over_disk_budget(self) -> None:
        assert self._spill_directory is not None
        directory = Path(self._spill_directory.name)
        # A window's rollback journal sits beside the index, so it counts against the same budget.
        journal = directory / f"{_SPILL_FILE}-journal"
        spill_bytes = (directory / _SPILL_FILE).stat().st_size + (journal.stat().st_size if journal.exists() else 0)
        if spill_bytes > MAX_UNIQUE_KEY_SPILL_BYTES or (shutil.disk_usage(directory).free < MIN_FREE_SPILL_DISK_BYTES):
            raise UniqueKeyCapError(
                "This query returns too many unique keys to verify. Reduce the rows the query returns, or "
                "turn off incremental materialization for this view to fall back to a full refresh."
            )

    def _spill_keys(self, keys: pa.Table) -> Iterator[tuple[str]]:
        for batch in keys.to_batches(max_chunksize=8192):
            self._raise_if_closed()
            self._raise_if_over_disk_budget()
            for row in zip(*batch.to_pydict().values(), strict=True):
                yield (_spill_key(row),)

    def _store(self, distinct_keys: pa.Table) -> None:
        assert self._spill is not None
        insert = "INSERT INTO unique_keys (key) VALUES (?)"
        try:
            if self._window_mark is not None:
                # The open window's transaction stays open until it commits or rolls back.
                self._spill.executemany(insert, self._spill_keys(distinct_keys))
            else:
                with self._spill:
                    self._spill.executemany(insert, self._spill_keys(distinct_keys))
        except sqlite3.IntegrityError as error:
            # The keys are distinct, so a rejected one appears here once and was stored once before.
            raise self._duplicate_key_error(2) from error

    def _check_disk(self, keys: pa.Table) -> None:
        assert self._spill is not None
        grouped = keys.group_by(self._columns).aggregate([([], "count_all")])
        if grouped.num_rows == keys.num_rows:
            self._store(keys)
            return
        # The run fails either way. Only a key at the slice's top count can appear once more than
        # that, if an earlier slice stored it.
        top = pc.max(grouped.column("count_all")).as_py()
        candidates = grouped.filter(pc.equal(grouped.column("count_all"), top)).select(self._columns)
        lookup = "SELECT 1 FROM unique_keys WHERE key = ?"
        stored = any(self._spill.execute(lookup, key).fetchone() for key in self._spill_keys(candidates))
        raise self._duplicate_key_error(top + stored)

    def _start_spill(self) -> None:
        self._spill_directory = TemporaryDirectory(prefix="posthog-materialization-keys-")
        # Each check is awaited before the next starts, but asyncio.to_thread may choose another thread.
        self._spill = sqlite3.connect(Path(self._spill_directory.name) / _SPILL_FILE, check_same_thread=False)
        # The index is discarded with the run, so fsync buys nothing. The rollback journal stays on
        # disk: a window can touch most of the index, and an in-memory journal would grow with it.
        self._spill.execute("PRAGMA journal_mode=TRUNCATE")
        self._spill.execute("PRAGMA synchronous=OFF")
        self._spill.execute("CREATE TABLE unique_keys (key TEXT PRIMARY KEY) WITHOUT ROWID")
        window_mark, self._window_mark = self._window_mark, None
        before_window = len(self._seen_chunks) if window_mark is None else window_mark[0]
        for chunk in self._seen_chunks[:before_window]:
            self._store(chunk)
        # What the open window added goes in after the committed keys, so a rollback leaves those.
        self._window_mark = None if window_mark is None else (0, 0)
        for chunk in self._seen_chunks[before_window:]:
            self._store(chunk)
        self._seen_chunks = []

    def check(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Fail if ``batch`` has a missing, null, or duplicate key — including a key already seen
        in an earlier batch of this run. Meant to run before the batch is written, so a violating
        batch never lands."""
        missing = [column for column in self._columns if column not in batch.schema.names]
        if missing:
            raise IncrementalWriteError(
                f"Unique key column(s) {', '.join(missing)} are not in the query's output. "
                f"Update the incremental configuration to match the query's columns."
            )
        assert_no_null_keys(batch, tuple(self._columns))
        kept_slices: list[pa.RecordBatch] = []
        try:
            with self._running:
                for offset in range(0, max(batch.num_rows, 1), UNIQUE_KEY_CHECK_SLICE_ROWS):
                    self._raise_if_closed()
                    kept_slices.append(self._check_slice(batch.slice(offset, UNIQUE_KEY_CHECK_SLICE_ROWS)))
        finally:
            if self._closed.is_set():
                self.close()
        if not self._drop_repeated_keys or sum(kept.num_rows for kept in kept_slices) == batch.num_rows:
            return batch
        return kept_slices[0] if len(kept_slices) == 1 else concat_batches(kept_slices)

    def _check_slice(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        if self._drop_repeated_keys:
            return self._first_unseen_rows(batch)
        keys = pa.Table.from_batches([batch]).select(self._columns)
        if self._spill is not None:
            self._check_disk(keys)
            return batch
        grouped = keys.group_by(self._columns).aggregate([([], "count_all")])
        worst = pc.max(grouped.column("count_all")).as_py() if grouped.num_rows != keys.num_rows else 1
        if self._seen_chunks:
            # Acero builds the hash table on the right input, so the grouped batch goes on the right
            # and the stored keys are only streamed through it. Every stored key is distinct, so a
            # key found there occurs once more than its count in this batch.
            already_seen = pa.concat_tables(self._seen_chunks).join(grouped, keys=self._columns, join_type="right semi")
            if already_seen.num_rows:
                worst = max(worst, pc.max(already_seen.column("count_all")).as_py() + 1)
        if worst > 1:
            raise self._duplicate_key_error(worst)

        self._remember(grouped.select(self._columns))
        return batch

    def _remember(self, distinct_keys: pa.Table) -> None:
        if self._spill is not None:
            self._store(distinct_keys)
            return
        distinct = distinct_keys.combine_chunks()
        self._seen_chunks.append(distinct)
        self._seen_bytes += distinct.nbytes
        if self._seen_bytes > self._max_bytes:
            self._start_spill()

    def _first_unseen_rows(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        row_numbers = pa.array(range(batch.num_rows), type=pa.int64())
        keys = pa.Table.from_batches([batch]).select(self._columns).append_column(_ROW_NUMBER, row_numbers)
        first_rows = keys.group_by(self._columns).aggregate([(_ROW_NUMBER, "min")])
        unseen = self._unseen_on_disk(first_rows) if self._spill is not None else self._unseen_in_memory(first_rows)
        self._remember(unseen.select(self._columns))
        if unseen.num_rows == batch.num_rows:
            return batch
        return batch.filter(pc.is_in(row_numbers, value_set=unseen.column(_FIRST_ROW_NUMBER).combine_chunks()))

    def _unseen_in_memory(self, first_rows: pa.Table) -> pa.Table:
        if not self._seen_chunks:
            return first_rows
        return pa.concat_tables(self._seen_chunks).join(first_rows, keys=self._columns, join_type="right anti")

    def _unseen_on_disk(self, first_rows: pa.Table) -> pa.Table:
        assert self._spill is not None
        lookup = "SELECT 1 FROM unique_keys WHERE key = ?"
        unseen = [
            self._spill.execute(lookup, key).fetchone() is None
            for key in self._spill_keys(first_rows.select(self._columns))
        ]
        return first_rows.filter(pa.array(unseen, type=pa.bool_()))


def max_of(batch: pa.RecordBatch, column: str, running: Any = None) -> Any:
    """Running max of the incremental key, which becomes the next run's lower bound."""
    value = pc.max(batch.column(column)).as_py()
    if value is None:
        return running
    if running is None:
        return value
    try:
        return max(running, value)
    except TypeError:
        # Mixed types across batches mean the key is not comparable, so no watermark can be
        # trusted. Keeping the earlier value makes the next run re-read, which is the safe way to
        # be wrong.
        return running


def upsert_batch(
    table_uri: str,
    storage_options: dict[str, str],
    batch: pa.RecordBatch,
    unique_key: tuple[str, ...],
    *,
    commit_metadata: Optional[dict[str, str]] = None,
) -> Any:
    """Insert-or-replace ``batch`` keyed on ``unique_key``. Returns deltalite's UpsertStats.

    Opened per call because deltalite re-reads the log on every upsert anyway, and a handle held
    across a long streaming read would only go stale.
    """
    import deltalite

    max_row_group_bytes = settings.DATA_WAREHOUSE_DELTALITE_MAX_ROW_GROUP_BYTES
    try:
        lite = deltalite.DeltaLiteTable.open(table_uri, storage_options)
    except deltalite.DeltaLiteTableNotFoundError as err:
        raise TableUnreadableError(
            "The stored table could not be read during an incremental update. It will be rebuilt on the next attempt."
        ) from err
    return lite.upsert(
        pa.Table.from_batches([batch]),
        list(unique_key),
        None,
        commit_metadata=commit_metadata,
        max_row_group_bytes=max_row_group_bytes if max_row_group_bytes > 0 else None,
    )


def table_exists(table_uri: str, storage_options: dict[str, str]) -> bool:
    import deltalite

    try:
        return bool(deltalite.DeltaLiteTable.is_deltatable(table_uri, storage_options))
    except Exception:
        # Treated as absent, which routes to a full refresh: correct, just more expensive.
        return False


def upsert_stats_fields(stats: Any) -> dict[str, int | float | str | bool]:
    """Flatten UpsertStats into scalar log fields.

    Enumerated rather than named one by one so fields added crate-side show up without a change
    here. Best-effort: a stats read must never fail a committed write.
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
    return fields
