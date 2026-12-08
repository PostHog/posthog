import io
import json
import random
import typing
import hashlib
import datetime as dt
import functools
import collections.abc

import pytest

import pyarrow as pa
import pyarrow.parquet as pq
from structlog.testing import capture_logs

from products.warehouse_destinations.backend.core.json_type import JsonType
from products.warehouse_destinations.backend.core.table import Table, TypeTupleToCastMapping, _make_ensure_array
from products.warehouse_destinations.backend.core.transformer import (
    ChunkTransformerProtocol,
    IncompatibleTypesError,
    ParquetStreamTransformer,
    PipelineTransformer,
    ProjectionTransformer,
    SchemaTransformer,
)


async def iterate_record_batches(
    record_batches: list[pa.RecordBatch],
) -> collections.abc.AsyncIterator[pa.RecordBatch]:
    for record_batch in record_batches:
        yield record_batch


async def collect_parquet_files(
    transformer: ChunkTransformerProtocol, record_batches: list[pa.RecordBatch]
) -> list[bytes]:
    files: list[bytes] = []
    current_file = b""
    async for chunk in transformer.iter(iterate_record_batches(record_batches)):
        current_file += chunk.data
        if chunk.is_eof:
            files.append(current_file)
            current_file = b""
    assert current_file == b""
    return files


@pytest.mark.parametrize(
    "max_file_size_bytes,compression",
    [(0, None), (256 * 1024, None), (256 * 1024, "zstd")],
)
@pytest.mark.asyncio
async def test_parquet_stream_transformer_writes_small_record_batches_as_large_row_groups(
    max_file_size_bytes, compression
):
    records = [
        {
            "uuid": f"uuid-{index}",
            "properties": json.dumps(
                {
                    "index": index,
                    "padding": "".join(hashlib.sha256(f"{index}-{n}".encode()).hexdigest() for n in range(16)),
                }
            ),
        }
        for index in range(1000)
    ]
    record_batches = pa.Table.from_pylist(records).to_batches(max_chunksize=10)

    transformer = ParquetStreamTransformer(
        compression=compression, max_file_size_bytes=max_file_size_bytes, max_buffered_arrow_bytes=64 * 1024
    )
    files = await collect_parquet_files(transformer, record_batches)

    parquet_files = [pq.ParquetFile(io.BytesIO(file)) for file in files]
    assert all(parquet_file.metadata.num_rows > 0 for parquet_file in parquet_files)
    # Writing each record batch as its own row group would give one row group per batch. The exact count
    # depends on where files split and on the learned compression ratio, so only check that batches are combined.
    assert sum(parquet_file.metadata.num_row_groups for parquet_file in parquet_files) < len(record_batches) / 2
    assert [row for parquet_file in parquet_files for row in parquet_file.read().to_pylist()] == records
    # A file closes when less than 5% of its max size is left, and can go over by the error in the compression
    # ratio, so full files land near the max but not on it. The last file holds the remaining rows, so it can be small.
    if max_file_size_bytes:
        assert len(files) > 1
        assert all(0.9 * max_file_size_bytes <= len(file) <= 1.1 * max_file_size_bytes for file in files[:-1])


@pytest.mark.asyncio
async def test_parquet_stream_transformer_bounds_file_size_when_compression_gets_worse():
    max_file_size_bytes = 1024 * 1024
    rng = random.Random(0)
    compressible = [
        pa.RecordBatch.from_pydict({"properties": ['{"a": "' + "x" * 10_000 + '"}'] * 20}) for _ in range(30)
    ]
    incompressible = [
        pa.RecordBatch.from_pydict({"properties": [rng.randbytes(5_000).hex() for _ in range(20)]}) for _ in range(40)
    ]

    transformer = ParquetStreamTransformer(compression="zstd", max_file_size_bytes=max_file_size_bytes)
    files = await collect_parquet_files(transformer, compressible + incompressible)

    assert max(len(file) for file in files) <= 2 * max_file_size_bytes


@pytest.mark.asyncio
async def test_parquet_stream_transformer_skips_statistics_and_dictionaries_only_for_json_columns():
    record_batch = pa.RecordBatch.from_pylist(
        [
            {"uuid": "a", "tags": ["x", "y"], "person": {"name": "a"}, "properties": '{"a": 1}', "details": '{"v": 1}'},
            {"uuid": "b", "tags": ["z"], "person": {"name": "b"}, "properties": '{"b": 2}', "details": '{"v": 2}'},
        ]
    )

    record_batch = record_batch.set_column(4, "details", record_batch["details"].cast(pa.json_()))

    transformer = ParquetStreamTransformer()
    (data,) = await collect_parquet_files(transformer, [record_batch])

    row_group = pq.ParquetFile(io.BytesIO(data)).metadata.row_group(0)
    columns = [row_group.column(index) for index in range(row_group.num_columns)]
    assert {
        column.path_in_schema: column.statistics is not None and column.statistics.has_min_max for column in columns
    } == {
        "uuid": True,
        "tags.list.element": True,
        "person.name": True,
        "properties": False,
        "details": False,
    }
    assert {column.path_in_schema: "RLE_DICTIONARY" in column.encodings for column in columns} == {
        "uuid": True,
        "tags.list.element": True,
        "person.name": True,
        "properties": False,
        "details": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("select", [("name", "id"), (2, 0), None])
async def test_parquet_preserves_projected_columns(select: tuple[str, ...] | tuple[int, ...] | None) -> None:
    batch = pa.record_batch({"id": [1], "_inserted_at": [120], "name": ["a"]})
    parquet = ParquetStreamTransformer()
    transformer = parquet if select is None else PipelineTransformer((ProjectionTransformer(select), parquet))
    (file,) = await collect_parquet_files(transformer, [batch])

    expected = batch if select is None else batch.select(["name", "id"])
    assert pq.read_table(io.BytesIO(file)).equals(pa.Table.from_batches([expected]))


def test_projection_rejects_empty_selection() -> None:
    with pytest.raises(ValueError, match="empty"):
        ProjectionTransformer([])


class FakeField:
    def __init__(self, name: str, data_type: pa.DataType):
        self.name = name
        self.alias = name
        self.data_type = data_type

    @classmethod
    def from_arrow_field(cls, field: pa.Field) -> typing.Self:
        raise NotImplementedError()

    def to_arrow_field(cls) -> pa.Field:
        raise NotImplementedError()

    def with_new_arrow_type(self, new_type: pa.DataType) -> "FakeField":
        raise NotImplementedError()


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [False, True])
async def test_pipeline_applies_compatible_types_before_encoding(override: bool) -> None:
    timestamp = pa.timestamp("ms", tz="UTC")
    table = Table("test", [FakeField("time", pa.int64())])
    batch = pa.record_batch({"time": pa.array([12_345, None], type=timestamp), "_inserted_at": [0, 0]})
    overrides: TypeTupleToCastMapping = {(timestamp, pa.int64()): lambda arr: arr.cast(pa.int64())} if override else {}
    pipeline = PipelineTransformer((SchemaTransformer(table, overrides), ParquetStreamTransformer()))

    (file,) = await collect_parquet_files(pipeline, [batch])

    assert pq.read_table(io.BytesIO(file)).to_pydict() == {"time": [12_345 if override else 12, None]}


FIBO = [0, 1, 1, 2, 3, 5, 8, 13, 21, 34]
NUMBERS = pa.array(FIBO)
NUMBERS_RECORD_BATCH = pa.RecordBatch.from_arrays([NUMBERS], names=["number"])

EPOCH = dt.datetime(1970, 1, 1, 0, 0, 0, tzinfo=dt.UTC)
DATES = [dt.datetime(2025, 1, 1, 1, 1, 1, tzinfo=dt.UTC), dt.datetime(2025, 1, 2, 1, 1, 1, tzinfo=dt.UTC)]
DATES_SECONDS_RECORD_BATCH = pa.RecordBatch.from_arrays(
    [pa.array(DATES, type=pa.timestamp("s", tz="UTC"))], names=["date"]
)
DATES_MILLISECONDS_RECORD_BATCH = pa.RecordBatch.from_arrays(
    [pa.array(DATES, type=pa.timestamp("ms", tz="UTC"))], names=["date"]
)
DATES_MICROSECONDS_RECORD_BATCH = pa.RecordBatch.from_arrays(
    [pa.array(DATES, type=pa.timestamp("us", tz="UTC"))], names=["date"]
)


@pytest.mark.parametrize(
    "target_type,record_batch,compatible_types,expected_pylist",
    (
        # int64 -> string
        (
            pa.string(),
            NUMBERS_RECORD_BATCH,
            {
                (pa.int64(), pa.string()): _make_ensure_array(
                    functools.partial(pa.compute.cast, target_type=pa.string())
                )
            },
            [{"number": str(n)} for n in FIBO],
        ),
        # int64 -> int64, no change required
        (
            pa.int64(),
            NUMBERS_RECORD_BATCH,
            {},
            [{"number": n} for n in FIBO],
        ),
        # string -> JsonType
        (
            JsonType(),
            pa.RecordBatch.from_arrays([pa.array(['{"one": 1}', '{"two": 2}'], type=pa.string())], names=["json"]),
            {},
            [{"json": {"one": 1}}, {"json": {"two": 2}}],
        ),
        (
            pa.json_(),
            pa.record_batch({"json": ['{"a":1}', None]}),
            {},
            [{"json": '{"a":1}'}, {"json": None}],
        ),
        (
            pa.int64(),
            pa.record_batch({"date": pa.array([12_345, None], type=pa.timestamp("ms", tz="Etc/UTC"))}),
            {},
            [{"date": 12}, {"date": None}],
        ),
        # timestamp("s", "UTC") -> int64
        (
            pa.int64(),
            DATES_SECONDS_RECORD_BATCH,
            {},
            [{"date": d.timestamp()} for d in DATES],
        ),
        # timestamp("ms", "UTC") -> int64
        (
            pa.int64(),
            DATES_MILLISECONDS_RECORD_BATCH,
            {
                (pa.timestamp("ms", tz="UTC"), pa.int64()): _make_ensure_array(
                    functools.partial(
                        pa.compute.milliseconds_between, pa.scalar(EPOCH, type=pa.timestamp("ms", tz="UTC"))
                    )
                )
            },
            [{"date": d.timestamp() * 1_000} for d in DATES],
        ),
        # timestamp("us", "UTC") -> int64
        (
            pa.int64(),
            DATES_MICROSECONDS_RECORD_BATCH,
            {
                (pa.timestamp("us", tz="UTC"), pa.int64()): _make_ensure_array(
                    functools.partial(
                        pa.compute.microseconds_between, pa.scalar(EPOCH, type=pa.timestamp("us", tz="UTC"))
                    )
                )
            },
            [{"date": d.timestamp() * 1_000_000} for d in DATES],
        ),
    ),
)
async def test_schema_transformer(
    target_type: pa.DataType,
    record_batch: pa.RecordBatch,
    compatible_types: TypeTupleToCastMapping,
    expected_pylist: list[dict[str, typing.Any]],
):
    """Test `SchemaTransformer` produces record batches with the right types."""

    async def record_batch_iter():
        yield record_batch
        return

    class TestTable(Table):
        pass

    t = TestTable(name="test", fields=[FakeField(record_batch[0]._name, target_type), FakeField("extra", pa.string())])  # type: ignore[attr-defined]
    transformer = SchemaTransformer(t, compatible_types)

    transformed_record_batches = [record_batch async for record_batch in transformer.iter(record_batch_iter())]

    assert len(transformed_record_batches) == 1
    assert transformed_record_batches[0][record_batch[0]._name].type == target_type  # type: ignore[attr-defined]
    assert transformed_record_batches[0].to_pylist() == expected_pylist


async def test_schema_transformer_warns_once_per_distinct_issue() -> None:
    field = FakeField("quantity", pa.binary())
    field.alias = "units"
    table = Table("inventory", [field])

    async def batches() -> collections.abc.AsyncIterator[pa.RecordBatch]:
        for value, extra in [(3, "label"), (5, "label"), ("seven", "note")]:
            yield pa.RecordBatch.from_pylist([{"units": value, extra: ""}])

    with capture_logs() as logs:
        result = [batch.to_pylist() async for batch in SchemaTransformer(table).iter(batches())]

    assert result == [[{"quantity": 3}], [{"quantity": 5}], [{"quantity": "seven"}]]
    assert [log["alias"] for log in logs if log["event"] == "Field aliased"] == ["units"]
    assert [log["name"] for log in logs if log["event"] == "Field missing in target"] == ["label", "note"]
    assert [log["source_type"] for log in logs if log["event"] == "Detected incompatible types"] == [
        pa.int64(),
        pa.string(),
    ]
    with pytest.raises(IncompatibleTypesError, match="quantity"):
        SchemaTransformer(table, raise_on_incompatible=True).cast_record_batch(pa.record_batch({"units": [3]}))
