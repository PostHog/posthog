import io
import typing
import asyncio
import functools
import collections.abc

import pyarrow as pa
import structlog
import pyarrow.parquet as pq

from .json_type import JsonType
from .table import Field, Table, TypeTupleToCastMapping, are_types_compatible

logger = structlog.get_logger(__name__)


class Chunk(typing.NamedTuple):
    """A chunk of bytes indicating if they are at the end of a file."""

    data: bytes
    is_eof: bool


class TransformerProtocol[T](typing.Protocol):
    """Transformer protocol iterating record batches into chunks of bytes."""

    async def iter(
        self, record_batches: collections.abc.AsyncIterable[pa.RecordBatch]
    ) -> collections.abc.AsyncIterator[T]:
        if typing.TYPE_CHECKING:
            # We need a yield for mypy to interpret this as Callable[[...], AsyncIterator[int]].
            # Otherwise, it will treat it as Callable[[], Coroutine[Any, Any, AsyncIterator[int]]].
            # See: https://mypy.readthedocs.io/en/stable/more_types.html#asynchronous-iterators
            # Update: Unfortunately, now that the protocol is generic, we cannot yield a
            # Chunk as that is a concrete type. But we still need the yield for the
            # reason above. And if we have a yield, then we must yield something that
            # fits the type hint for mypy to be happy. But no concrete type fits a
            # generic. So, the best we can do is to just cast.
            yield typing.cast(T, Chunk(b"", False))
        raise NotImplementedError


ChunkTransformerProtocol = TransformerProtocol[Chunk]


def get_parquet_column_paths(schema: pa.Schema, field_names: collections.abc.Iterable[str]) -> list[str]:
    """Return the Parquet leaf column paths of the fields named `field_names` in `schema`.

    `ParquetWriter` matches `use_dictionary` and `write_statistics` against leaf column paths, such as
    `tags.list.element` for a list field, not against top-level field names.
    """
    buffer = io.BytesIO()
    pq.write_table(pa.schema([schema.field(name) for name in field_names]).empty_table(), buffer)
    parquet_schema = pq.ParquetFile(buffer).schema
    return [parquet_schema.column(index).path for index in range(len(parquet_schema))]


class ParquetStreamTransformer:
    """A transformer to convert record batches into Parquet.

    Record batches are held until `max_buffered_arrow_bytes` of them are pending, then written as one
    row group. The limit counts Arrow bytes, so the row group in the file is usually smaller.
    """

    # Close a file when less than this fraction of its max size is left. Otherwise, the last row
    # group ends up being very small and we're also more likely to go over the max file size.
    MIN_REMAINING_FILE_SIZE_FRACTION = 0.05
    JSON_COLUMNS = frozenset({"properties", "person_properties", "set", "set_once"})

    def __init__(
        self,
        compression: str | None = None,
        compression_level: int | None = None,
        max_file_size_bytes: int = 0,
        max_buffered_arrow_bytes: int | None = None,
    ) -> None:
        self.compression = compression
        self.compression_level = compression_level
        self.max_file_size_bytes = max_file_size_bytes

        if max_buffered_arrow_bytes is None:
            max_buffered_arrow_bytes = 32 * 1024 * 1024
        if max_file_size_bytes:
            max_buffered_arrow_bytes = min(max_buffered_arrow_bytes, max_file_size_bytes)
        self.max_buffered_arrow_bytes = max_buffered_arrow_bytes

        self._parquet_writer: pq.ParquetWriter | None = None
        self._parquet_buffer = io.BytesIO()
        self._schema: pa.Schema | None = None
        self._pending_record_batches: list[pa.RecordBatch] = []
        self._pending_record_batches_bytes = 0
        self._non_json_column_paths: list[str] = []
        self._current_file_size = 0
        # The compression ratio (Parquet bytes written per Arrow byte) achieved when writing the
        # previous row group. We use this as an estimate for calculating how many bytes will be
        # written next time. It starts at 1 because Parquet output is usually no larger than its
        # Arrow input.
        self._compression_ratio = 1.0

    async def iter(
        self, record_batches: collections.abc.AsyncIterable[pa.RecordBatch]
    ) -> collections.abc.AsyncIterator[Chunk]:
        """Iterate over record batches transforming them into chunks."""
        async for record_batch in record_batches:
            self.schema = record_batch.schema
            self._add_pending_record_batch(record_batch)

            if not self._is_row_group_ready():
                continue

            # Running write in a thread to yield control back to event loop.
            chunk = await asyncio.to_thread(self._flush_row_group)

            yield Chunk(chunk, False)
            self._current_file_size += len(chunk)

            if self._is_current_file_full():
                footer = await asyncio.to_thread(self._finish_parquet_file)

                yield Chunk(footer, True)

        # Nothing is left to finish when no record batches arrived, or when the last file was finished in the loop.
        if self._current_file_size == 0 and not self._pending_record_batches:
            return

        footer = await asyncio.to_thread(self._finish_parquet_file)
        yield Chunk(footer, True)

    def _get_parquet_writer(self) -> pq.ParquetWriter:
        if self._parquet_writer is None:
            self._parquet_writer = pq.ParquetWriter(
                self._parquet_buffer,
                schema=self.schema,
                compression="none" if self.compression is None else self.compression,  # type: ignore
                compression_level=self.compression_level,
                use_dictionary=self._non_json_column_paths,  # type: ignore
                # Min/max statistics on JSON strings cannot help a reader skip row groups, so we do
                # not write statistics for them to save on file size.
                write_statistics=self._non_json_column_paths,
            )
        assert self._parquet_writer is not None
        return self._parquet_writer

    @property
    def schema(self) -> pa.Schema:
        if not self._schema:
            raise ValueError("Schema not set, is the transformer running?")
        return self._schema

    @schema.setter
    def schema(self, schema: pa.Schema) -> None:
        if self._schema is not None:
            return

        self._schema = schema
        self._non_json_column_paths = get_parquet_column_paths(
            schema,
            [
                field.name
                for field in schema
                if field.name not in self.JSON_COLUMNS and not isinstance(field.type, (JsonType, pa.JsonType))
            ],
        )

    def _finish_parquet_file(self) -> bytes:
        """Write any pending row group, close the file, and return the rest of its bytes."""
        self._write_pending_row_group()
        self._get_parquet_writer().close()
        self._parquet_writer = None
        self._current_file_size = 0

        return self._drain_parquet_buffer()

    def _is_current_file_full(self) -> bool:
        """Return whether the current file has too little space left for another row group."""
        if not self.max_file_size_bytes:
            return False

        remaining_bytes = self.max_file_size_bytes - self._current_file_size
        return remaining_bytes < self.max_file_size_bytes * self.MIN_REMAINING_FILE_SIZE_FRACTION

    def _is_row_group_ready(self) -> bool:
        """Return whether enough record batches are pending to write a row group."""
        if not self.max_file_size_bytes:
            return self._pending_record_batches_bytes >= self.max_buffered_arrow_bytes

        # Near the end of a file, the limit is the space left in the file converted to Arrow bytes
        # using our compression ratio estimate.
        remaining_bytes = self.max_file_size_bytes - self._current_file_size
        limit_bytes = min(self.max_buffered_arrow_bytes, remaining_bytes / self._compression_ratio)
        return self._pending_record_batches_bytes >= limit_bytes

    def _add_pending_record_batch(self, record_batch: pa.RecordBatch) -> None:
        """Hold a record batch until enough record batches are pending to write a row group."""
        record_batch = record_batch.select(self.schema.names)
        self._pending_record_batches.append(record_batch)
        self._pending_record_batches_bytes += record_batch.nbytes

    def _flush_row_group(self) -> bytes:
        """Write all pending record batches as one row group, and return the bytes written."""
        pending_record_batches_bytes = self._pending_record_batches_bytes
        self._write_pending_row_group()
        data = self._drain_parquet_buffer()

        if pending_record_batches_bytes:
            self._compression_ratio = len(data) / pending_record_batches_bytes

        return data

    def _drain_parquet_buffer(self) -> bytes:
        """Return the bytes in the buffer, and empty it for the next write."""
        data = self._parquet_buffer.getvalue()
        self._parquet_buffer.seek(0)
        self._parquet_buffer.truncate(0)
        return data

    def _write_pending_row_group(self) -> None:
        """Write all pending record batches to buffer as a single Parquet row group."""
        if not self._pending_record_batches:
            return

        table = pa.Table.from_batches(self._pending_record_batches, schema=self.schema)
        self._get_parquet_writer().write_table(table, row_group_size=max(table.num_rows, 1))

        self._pending_record_batches = []
        self._pending_record_batches_bytes = 0


class IncompatibleTypesError(TypeError):
    """Exception for incompatible types between source and destination.

    We subclass `TypeError` as Temporal matches on exception name to decide whether to
    retry or not. With a subclass this means we can decide whether this particular error
    is retryable or not while allowing callers to still handle it with
    `except TypeError`.
    """

    def __init__(self, field: Field, array_type: pa.DataType) -> None:
        super().__init__(
            f"'{field.name}' has incoming type '{array_type}' which is not compatible with destination field's type: '{field.data_type}'"
        )


class SchemaTransformer:
    """Transformer to cast record batches into a new schema."""

    def __init__(
        self,
        table: Table,
        extra_compatible_types: TypeTupleToCastMapping | None = None,
        raise_on_incompatible: bool = False,
    ) -> None:
        self.table = table
        self.extra_compatible_types = extra_compatible_types
        self.raise_on_incompatible = raise_on_incompatible
        self._seen_warnings: set[tuple[str | pa.DataType, ...]] = set()

    def _warn_once(self, event: str, **fields: str | pa.DataType) -> None:
        key = (event, *fields.values())
        if key in self._seen_warnings:
            return
        self._seen_warnings.add(key)
        logger.warning(event, table=self.table.fully_qualified_name, **fields)

    async def iter(
        self,
        record_batches: collections.abc.AsyncIterable[pa.RecordBatch],
    ) -> collections.abc.AsyncIterator[pa.RecordBatch]:
        async for record_batch in record_batches:
            yield self.cast_record_batch(record_batch)

    def cast_record_batch(self, record_batch: pa.RecordBatch) -> pa.RecordBatch:
        """Cast a record batch into a new schema that matches `self.table`.

        If the record batch's schema already matches table, then nothing is cast. If a
        particular field cannot be cast to the corresponding target field type, then an
        exception is raised when `self.raise_on_incompatible` is `True`, otherwise we
        optimistically assume the destination can handle the inconsistency.
        """
        field_names = record_batch.schema.names

        arrays = []
        new_field_names = []
        for field_name, array in zip(field_names, record_batch.select(field_names).itercolumns()):
            try:
                field = self.table[field_name]
            except KeyError:
                self._warn_once("Field missing in target", name=field_name)
                continue

            if field.name != field_name:
                self._warn_once("Field aliased", field=field.name, alias=field.alias)
            new_field_names.append(field.name)

            if array.type == field.data_type:
                arrays.append(array)
                continue

            compatible, cast = are_types_compatible(array.type, field.data_type, self.extra_compatible_types)

            if compatible:
                assert cast is not None, "If types are compatible cast function should be defined"
                arrays.append(cast(array))
            else:
                if self.raise_on_incompatible:
                    raise IncompatibleTypesError(field, array.type)

                self._warn_once(
                    "Detected incompatible types",
                    field=field.name,
                    source_type=array.type,
                    field_type=field.data_type,
                )
                arrays.append(array)

        return pa.RecordBatch.from_arrays(
            arrays,
            names=new_field_names,
        )


class ProjectionTransformer:
    """Transformer to project only given columns from each record batch."""

    def __init__(self, select: collections.abc.Sequence[str] | collections.abc.Sequence[int]) -> None:
        if len(select) == 0:
            raise ValueError("Projection selection cannot be empty")

        self.select = select

    async def iter(
        self,
        record_batches: collections.abc.AsyncIterable[pa.RecordBatch],
    ) -> collections.abc.AsyncIterator[pa.RecordBatch]:
        async for record_batch in record_batches:
            yield record_batch.select(self.select)


class PipelineTransformer:
    """Transformer that pipes multiple transformers together.

    It is expected that the 1..n-1 transformers will yield record batches, and the n
    transformer will yield a `Chunk`. Thus, the pipeline in its entirety is a
    `ChunkTransformerProtocol`.

    Unfortunately, we don't really have a way to enforce this.
    """

    def __init__(self, transformers: collections.abc.Sequence[TransformerProtocol]) -> None:
        self.transformers = transformers

    async def iter(
        self, record_batches: collections.abc.AsyncIterable[pa.RecordBatch]
    ) -> collections.abc.AsyncIterator[Chunk]:
        async def generate[T](
            record_batches_iter: collections.abc.AsyncIterable[pa.RecordBatch], transformer: TransformerProtocol[T]
        ) -> collections.abc.AsyncIterator[T]:
            async for chunk in transformer.iter(record_batches_iter):
                yield chunk

        pipeline = functools.reduce(generate, self.transformers, record_batches)

        async for chunk in typing.cast(collections.abc.AsyncIterable[Chunk], pipeline):
            yield chunk
