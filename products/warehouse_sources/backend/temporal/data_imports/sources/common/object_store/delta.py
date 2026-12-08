import re
import time
import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from typing import IO, ClassVar, cast

import pyarrow as pa
import pyarrow.fs as pa_fs
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from deltalake import DeltaTable
from deltalake.exceptions import DeltaError, DeltaProtocolError, TableNotFoundError
from structlog.types import FilteringBoundLogger

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.sources.common.file_parsing import FILE_PATH_COLUMN
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.errors import (
    ACCESS_DENIED_ERROR,
    DELTA_UNSUPPORTED_ERROR,
    FILE_PARSE_ERROR,
    NO_TABLE_FILES_ERROR,
    ObjectStorageError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.settings import (
    DELTA_BATCH_BYTES,
    DELTA_BATCH_ROWS,
    DELTA_MAX_BATCHES_PER_ROW_GROUP,
    DELTA_MISSING_RETRY_DELAYS_SECONDS,
    DELTA_SAMPLE_BUFFER_BYTES,
    DELTA_SAMPLE_LEAVES_PER_PASS,
    DELTA_SAMPLE_ROWS,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import ReplaceScope

# Whole words only, so a status code doesn't match inside an object key such as `sales403/part.parquet`.
_ACCESS_DENIED_MARKERS = re.compile(r"\b(403|AccessDenied|Forbidden|InvalidAccessKeyId|SignatureDoesNotMatch)\b")


def _raise_if_access_denied(error: Exception, table_name: str) -> None:
    # delta-rs reports object store failures as text, so a rejected credential shows only as the
    # HTTP status or the S3 error code inside the message.
    if _ACCESS_DENIED_MARKERS.search(str(error)):
        raise ObjectStorageError(
            f"{ACCESS_DENIED_ERROR} for the Delta table '{table_name}'. Check that these credentials can read its folder."
        ) from error


# The table version a row was imported at. An append-only sync needs a column for the pipeline's
# incremental field, and the version is the one value that grows with every sync.
DELTA_VERSION_COLUMN = "_delta_version"


@frozen
class ObjectStorageDeltaCursor:
    """What the destination holds: a version of a Delta table, or a listing of a files table."""

    cursor_kind: ClassVar[str] = "object_storage_delta_v1"

    version: int | None = None
    # Delta gives a table a new ID when it is dropped and created again, which restarts its versions.
    table_id: str | None = None
    # The digest of a files table's listing (see `listing_digest`). None for a Delta table.
    files_digest: str | None = None
    # Whether each row the destination holds names its data file, which a read by file needs.
    file_names: bool = False


@contextmanager
def _delta_errors(table_name: str) -> Iterator[None]:
    try:
        yield
    except DeltaProtocolError as e:
        raise ObjectStorageError(f"{DELTA_UNSUPPORTED_ERROR}: {e}") from e
    except TableNotFoundError as e:
        raise ObjectStorageError(
            f"{NO_TABLE_FILES_ERROR} '{table_name}'. The Delta table is no longer at its folder in the bucket."
        ) from e
    except (DeltaError, OSError) as e:
        _raise_if_access_denied(e, table_name)
        raise


def _leaf_count(data_type: pa.DataType) -> int:
    if isinstance(data_type, pa.ExtensionType):
        return _leaf_count(data_type.storage_type)
    if pa.types.is_struct(data_type):
        return sum(_leaf_count(data_type.field(index).type) for index in range(data_type.num_fields))
    if pa.types.is_map(data_type):
        return _leaf_count(data_type.key_type) + _leaf_count(data_type.item_type)
    if (
        pa.types.is_list(data_type)
        or pa.types.is_large_list(data_type)
        or pa.types.is_fixed_size_list(data_type)
        or pa.types.is_list_view(data_type)
        or pa.types.is_large_list_view(data_type)
    ):
        return _leaf_count(data_type.value_type)
    return 1


def _kept_leaves(metadata: pq.FileMetaData, columns: frozenset[str]) -> list[int] | None:
    """The Parquet leaf column indices of the top-level columns the read keeps.

    Parquet joins a nested field's path with dots, and a top-level name can hold dots too, so a path
    can't tell column "a.b" from field "b" of column "a". The leaves are numbered depth first, so each
    top-level column owns the next run of them, and the Arrow schema gives the length of each run.
    None when the runs can't be trusted: the Arrow schema doesn't account for every leaf, or a kept
    name appears twice, since the scan reads only one field of that name.
    """
    leaves: list[int] = []
    seen: set[str] = set()
    start = 0
    for field in metadata.schema.to_arrow_schema():
        count = _leaf_count(field.type)
        if field.name in columns:
            if field.name in seen:
                return None
            seen.add(field.name)
            leaves.extend(range(start, start + count))
        start += count
    return leaves if start == metadata.num_columns else None


@frozen
class _FooterSizes:
    # Bytes per row of the widest row group, counting only the leaves the read keeps.
    row_bytes: float
    largest_row_group_rows: int


def _footer_sizes(metadata: pq.FileMetaData, leaves: list[int]) -> _FooterSizes:
    row_bytes = 0.0
    largest_row_group_rows = 0
    for index in range(metadata.num_row_groups):
        row_group = metadata.row_group(index)
        if not row_group.num_rows:
            continue
        largest_row_group_rows = max(largest_row_group_rows, row_group.num_rows)
        kept_bytes = sum(row_group.column(leaf).total_uncompressed_size for leaf in leaves)
        row_bytes = max(row_bytes, kept_bytes / row_group.num_rows)
    return _FooterSizes(row_bytes=row_bytes, largest_row_group_rows=largest_row_group_rows)


def _sampled_row_bytes(fragment: ds.ParquetFileFragment, leaves: list[int]) -> float:
    """Decoded bytes per row of the file's first rows, over the leaves the read keeps.

    The Parquet footer counts a dictionary-encoded value once, but each row decodes to the whole value,
    so only decoded rows show the real width. The rows are decoded one at a time, and each pass stops
    at DELTA_BATCH_BYTES, so a file of very wide rows can't take more than one batch budget at once.
    """
    first_group = next(
        (index for index in range(fragment.metadata.num_row_groups) if fragment.metadata.row_group(index).num_rows),
        None,
    )
    if first_group is None:
        return 0.0
    # Unlike the dataset scanner, this reader decodes one batch at a time instead of a whole row group.
    # It is opened bare because ParquetFile also indexes every nested path prefix, which this read by
    # leaf index doesn't use. Pre-buffering would load whole column chunks, so it is off. One reader
    # serves every pass, because opening one builds the file's whole schema.
    reader = pq.ParquetReader()
    reader.open(fragment.open(), metadata=fragment.metadata, buffer_size=DELTA_SAMPLE_BUFFER_BYTES, pre_buffer=False)
    # The reader gives each leaf its own input buffer and its own range reads, so the leaves are
    # sampled in passes of a bounded size, from the first row group only.
    return sum(
        _sampled_pass_bytes(reader, first_group, leaves[start : start + DELTA_SAMPLE_LEAVES_PER_PASS])
        for start in range(0, len(leaves), DELTA_SAMPLE_LEAVES_PER_PASS)
    )


def _sampled_pass_bytes(reader: pq.ParquetReader, row_group: int, leaves: list[int]) -> float:
    rows = 0
    decoded_bytes = 0
    for batch in reader.iter_batches(1, row_groups=[row_group], column_indices=leaves, use_threads=False):
        rows += batch.num_rows
        decoded_bytes += batch.nbytes
        if rows >= DELTA_SAMPLE_ROWS or decoded_bytes >= DELTA_BATCH_BYTES:
            break
    return decoded_bytes / rows if rows else 0.0


def _file_batch_rows(fragment: ds.FileFragment, columns: frozenset[str], max_rows: int) -> int:
    """Rows per batch for one data file, so a batch decodes to about DELTA_BATCH_BYTES."""
    if not isinstance(fragment, ds.ParquetFileFragment):
        return max_rows
    fragment.ensure_complete_metadata()
    leaves = _kept_leaves(fragment.metadata, columns)
    if leaves is None:
        # Without a trusted leaf mapping the sample could decode columns the read skips, so the
        # footer sizes the file from all of its leaves instead.
        sizes = _footer_sizes(fragment.metadata, list(range(fragment.metadata.num_columns)))
        return _batch_rows(sizes.row_bytes, max_rows, _min_batch_rows(sizes))
    sizes = _footer_sizes(fragment.metadata, leaves)
    row_bytes = max(sizes.row_bytes, _sampled_row_bytes(fragment, leaves))
    return _batch_rows(row_bytes, max_rows, _min_batch_rows(sizes))


def _min_batch_rows(sizes: _FooterSizes) -> int:
    return max(1, -(-sizes.largest_row_group_rows // DELTA_MAX_BATCHES_PER_ROW_GROUP))


def _batch_rows(row_bytes: float, max_rows: int, min_rows: int = 1) -> int:
    if row_bytes <= 0:
        return max_rows
    return min(max_rows, max(min_rows, int(DELTA_BATCH_BYTES // row_bytes)))


@frozen
class DeltaRead:
    """One planned read of a Delta table.

    The version is pinned when the plan is made, so commits that land during the read don't mix two
    versions into one import.
    """

    table_name: str
    dataset: ds.FileSystemDataset = dataclasses.field(repr=False)
    # What the destination holds once this read is written.
    cursor: ObjectStorageDeltaCursor
    # The data files to read. None means the whole snapshot.
    added_files: tuple[ds.FileFragment, ...] | None = dataclasses.field(default=None, repr=False)
    # The stored cursor can't be extended by appending, so the destination must be rebuilt.
    reset_required: bool = False
    # Set for a read by data file: the rows of the files it reads, and of the files that are gone, go
    # before the read loads. None when nothing changed.
    replace_scope: ReplaceScope | None = dataclasses.field(default=None, repr=False)

    def iter_tables(
        self, batch_rows: int = DELTA_BATCH_ROWS, with_version: bool = False, with_file_names: bool = False
    ) -> Iterator[pa.Table]:
        """Stream the planned rows. The scan reads one data file at a time on one thread to bound memory.

        `batch_rows` caps the rows of a batch. Wide rows get fewer, so a batch decodes to about DELTA_BATCH_BYTES.
        `with_file_names` adds the path of each row's data file, which a replace scope names rows by.
        """
        fragments = list(self.added_files) if self.added_files is not None else None
        if fragments is not None and not fragments:
            return
        yielded = False
        columns = frozenset(self.dataset.schema.names)
        try:
            # One scan per file, so each file gets a batch size for its own row width, and a batch
            # can name the file it came from.
            for fragment in fragments if fragments is not None else self.dataset.get_fragments():
                file_name = fragment.path if with_file_names else None
                with self._opened(fragment) as opened:
                    rows = _file_batch_rows(opened, columns, batch_rows)
                    for batch in self._scanner([opened], rows).to_batches():
                        if batch.num_rows:
                            yielded = True
                            yield self._tagged(pa.Table.from_batches([batch]), with_version, with_file_names, file_name)
        except pa.ArrowInvalid as e:
            raise ObjectStorageError(
                f"{FILE_PARSE_ERROR} a data file of the Delta table '{self.table_name}': {e}"
            ) from e
        except (DeltaError, OSError) as e:
            # The scan reads the data files lazily, so a key that can read the log but not the data fails here.
            _raise_if_access_denied(e, self.table_name)
            raise
        if not yielded and self.added_files is None:
            # An empty snapshot still has to reach the pipeline as a schema, or the table is dropped and
            # never recreated.
            yield self._tagged(self.dataset.schema.empty_table(), with_version, with_file_names, None)

    @contextmanager
    def _opened(self, fragment: ds.FileFragment) -> Iterator[ds.FileFragment]:
        """The fragment, read through one open of its data file.

        The footer, the sample and the scan then share that open. s3fs looks up the size of a file
        on each open, so separate opens would add a request per data file.
        """
        with self.dataset.filesystem.open_input_file(fragment.path) as data_file:
            # make_fragment reads a NativeFile like any file object, but the pyarrow stubs leave it out.
            source = cast(IO[bytes], data_file)
            yield cast(
                ds.FileFragment,
                self.dataset.format.make_fragment(source, partition_expression=fragment.partition_expression),
            )

    def _scanner(self, fragments: list[ds.FileFragment], batch_rows: int) -> ds.Scanner:
        # Built from the snapshot's own fragments, so partition columns come back as in a full read.
        dataset = ds.FileSystemDataset(
            cast(list[ds.Fragment], fragments), self.dataset.schema, self.dataset.format, self.dataset.filesystem
        )
        return dataset.scanner(batch_size=batch_rows, batch_readahead=1, fragment_readahead=1, use_threads=False)

    def _tagged(self, table: pa.Table, with_version: bool, with_file_names: bool, file_name: str | None) -> pa.Table:
        columns: list[tuple[str, pa.Array]] = []
        if with_version:
            columns.append(
                (DELTA_VERSION_COLUMN, pa.repeat(pa.scalar(self.cursor.version, pa.int64()), table.num_rows))
            )
        if with_file_names:
            columns.append((FILE_PATH_COLUMN, pa.repeat(pa.scalar(file_name, pa.string()), table.num_rows)))
        for name, values in columns:
            if name in table.column_names:
                table = table.drop_columns([name])
            table = table.append_column(name, values)
        return table


def _files_at_version(uri: str, storage_options: dict[str, str], version: int) -> set[str] | None:
    """The data files of an earlier version, or None when that version can no longer be read."""
    try:
        dataset = DeltaTable(uri, version=version, storage_options=storage_options).to_pyarrow_dataset()
    except DeltaError:
        # delta-rs reports a version whose log entries were cleaned up as a `DeltaError`. Object store
        # failures such as timeouts, throttling or outages come as `OSError` and propagate, so the sync
        # retries instead of rebuilding the whole table.
        return None
    return {fragment.path for fragment in dataset.get_fragments()}


def plan_delta_read(
    uri: str,
    storage_options: dict[str, str],
    table_name: str,
    stored: ObjectStorageDeltaCursor | None = None,
    logger: FilteringBoundLogger | None = None,
    by_file: bool = False,
    data_filesystem: pa_fs.FileSystem | None = None,
) -> DeltaRead:
    """Pin the table's current version and decide what to read to bring the destination up to it.

    Without a stored cursor the whole snapshot is read. With one, only the data files added since
    the cursor's version are read. A file that is gone was removed by a delete, an update, a merge,
    an overwrite or a compaction, all of which change or move rows the destination already holds.

    An append can't repair that, so the plan then asks for a rebuild from the whole snapshot. A read
    `by_file` can: each row names its data file, and the plan's replace scope deletes the rows of
    the files that are gone and of the files it reads. Such a read still rebuilds when the table was
    created again, when it is at an earlier version, when the stored version can't be read, and when
    the stored rows don't name their files.

    `data_filesystem` reads the data files instead of delta-rs. It must be rooted at the table folder.
    """
    with _delta_errors(table_name):
        # A writer that replaces the table deletes its folder and writes it again, so a missing
        # table can come back seconds later.
        for attempt, delay in enumerate(DELTA_MISSING_RETRY_DELAYS_SECONDS, start=1):
            try:
                table = DeltaTable(uri, storage_options=storage_options)
                break
            except TableNotFoundError:
                if logger is not None:
                    logger.info("Delta table not found, retrying", table=table_name, attempt=attempt)
                time.sleep(delay)
        else:
            table = DeltaTable(uri, storage_options=storage_options)
        version = table.version()
        cursor = ObjectStorageDeltaCursor(version=version, table_id=str(table.metadata().id), file_names=by_file)
        dataset = cast(ds.FileSystemDataset, table.to_pyarrow_dataset(filesystem=data_filesystem))

    if logger is not None:
        logger.info("Reading Delta table snapshot", table=table_name, delta_version=cursor.version)

    def planned(added: list[ds.FileFragment] | None, *, reset: bool = False) -> DeltaRead:
        scope: ReplaceScope | None = None
        # Also when nothing changed: a keyless incremental run without a scope fails before it reads.
        if by_file:
            current = frozenset(fragment.path for fragment in dataset.get_fragments())
            replaced = current if added is None else frozenset(fragment.path for fragment in added)
            scope = ReplaceScope(column=FILE_PATH_COLUMN, replaced=replaced, retained=current)
        return DeltaRead(
            table_name=table_name,
            dataset=dataset,
            cursor=cursor,
            added_files=None if added is None else tuple(added),
            reset_required=reset,
            replace_scope=scope,
        )

    if stored is None or stored.version is None:
        # Rows from a sync that did not name their files can't be deleted by file, so they go with a rebuild.
        return planned(None, reset=by_file)

    reset_reason: str | None = None
    added_files: list[ds.FileFragment] = []
    if by_file and not stored.file_names:
        reset_reason = "the rows of the last sync do not name their data files"
    elif stored.table_id != cursor.table_id:
        reset_reason = "the table was created again"
    elif stored.version > version:
        reset_reason = "the table is at an earlier version than the last sync"
    elif stored.version < version:
        with _delta_errors(table_name):
            earlier_files = _files_at_version(uri, storage_options, stored.version)
        fragments: list[ds.FileFragment] = list(dataset.get_fragments())
        current_files = {fragment.path for fragment in fragments}
        if earlier_files is None:
            reset_reason = "the version of the last sync can no longer be read"
        elif not earlier_files <= current_files and not by_file:
            reset_reason = "a commit since the last sync removed or rewrote data files"
        else:
            added_files = [fragment for fragment in fragments if fragment.path not in earlier_files]

    if reset_reason is not None:
        if logger is not None:
            logger.warning(
                "Rebuilding the Delta table import from the whole snapshot",
                table=table_name,
                reason=reset_reason,
                stored_version=stored.version,
                delta_version=cursor.version,
            )
        return planned(None, reset=True)
    return planned(added_files)


def iter_delta_tables(
    uri: str,
    storage_options: dict[str, str],
    table_name: str,
    batch_rows: int = DELTA_BATCH_ROWS,
    logger: FilteringBoundLogger | None = None,
    data_filesystem: pa_fs.FileSystem | None = None,
) -> Iterator[pa.Table]:
    """Stream one whole Delta snapshot."""
    yield from plan_delta_read(
        uri, storage_options, table_name, logger=logger, data_filesystem=data_filesystem
    ).iter_tables(batch_rows)


def check_delta_table(uri: str, storage_options: dict[str, str], table_name: str) -> None:
    """Load the table's `_delta_log`, which needs the same read access as a sync, without reading data."""
    with _delta_errors(table_name):
        DeltaTable(uri, storage_options=storage_options, without_files=True)
