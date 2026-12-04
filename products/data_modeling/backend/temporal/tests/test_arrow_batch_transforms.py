"""The Arrow transforms ahead of the Delta write, in isolation: pyarrow and a local Delta table,
no database.

The incremental suite proves the transforms are wired into both write paths. These cover the
type mappings themselves, where Delta Lake's lack of unsigned integers and of decimals wider
than 128 bits reaches values nested in a list, a struct or a map, and where Delta readers
refuse strings that are not valid UTF-8.
"""

import datetime as dt
import tracemalloc
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path

import pytest

import pyarrow as pa
import deltalake
from temporalio.exceptions import ApplicationError

from products.data_modeling.backend.temporal.activities.arrow_batch_transforms import (
    UTF8_REPAIR_MAX_BYTES,
    InvalidUtf8KeyError,
    UnstorableDecimalError,
    UnstorableIntegerError,
    _replace_invalid_utf8,
    _transform_date_and_datetimes,
    _transform_unsigned_integers,
    _transform_unsupported_decimals,
)

Transform = Callable[[pa.RecordBatch], pa.RecordBatch]

WIDE_DECIMAL = pa.decimal256(76, 10)
NARROWED_DECIMAL = pa.decimal128(38, 10)


def _stored(table_path: Path, batch: pa.RecordBatch) -> list:
    deltalake.write_deltalake(str(table_path), batch)
    return deltalake.DeltaTable(str(table_path)).to_pyarrow_table().column("c").to_pylist()


@pytest.mark.parametrize(
    "transform,column,expected_type",
    [
        pytest.param(
            _transform_unsigned_integers, pa.array([200], pa.uint8()), pa.int16(), id="uint8_widens_past_its_signed_max"
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([60000], pa.uint16()),
            pa.int32(),
            id="uint16_widens_past_its_signed_max",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([4000000000], pa.uint32()),
            pa.int64(),
            id="uint32_widens_past_its_signed_max",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([5000000000], pa.uint64()),
            pa.int64(),
            id="uint64_has_no_wider_signed_type",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([[1, 2]], pa.list_(pa.uint64())),
            pa.list_(pa.int64()),
            id="list_value",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([[1, 2]], pa.large_list(pa.uint64())),
            pa.large_list(pa.int64()),
            id="large_list_value",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([{"a": 250}], pa.struct([pa.field("a", pa.uint8())])),
            pa.struct([pa.field("a", pa.int16())]),
            id="struct_field",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([[("k", 7)]], pa.map_(pa.string(), pa.uint32())),
            pa.map_(pa.string(), pa.int64()),
            id="map_value",
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array(["x"], pa.string()),
            pa.string(),
            id="a_type_delta_already_stores_is_untouched",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([Decimal("12.5"), Decimal("1234567.1234567890"), Decimal("-99.0000000001"), None], WIDE_DECIMAL),
            NARROWED_DECIMAL,
            id="decimal256",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([Decimal("12.5")], pa.decimal256(20, 2)),
            pa.decimal128(20, 2),
            id="decimal256_that_fits_in_128_bits",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([[Decimal("12.5"), None]], pa.list_(WIDE_DECIMAL)),
            pa.list_(NARROWED_DECIMAL),
            id="decimal256_list_value",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([[Decimal("12.5")]], pa.large_list(WIDE_DECIMAL)),
            pa.large_list(NARROWED_DECIMAL),
            id="decimal256_large_list_value",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([{"amount": Decimal("12.5")}], pa.struct([pa.field("amount", WIDE_DECIMAL)])),
            pa.struct([pa.field("amount", NARROWED_DECIMAL)]),
            id="decimal256_struct_field",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([[("k", Decimal("12.5"))]], pa.map_(pa.string(), WIDE_DECIMAL)),
            pa.map_(pa.string(), NARROWED_DECIMAL),
            id="decimal256_map_value",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([[{"amount": Decimal("12.5")}]], pa.list_(pa.struct([pa.field("amount", WIDE_DECIMAL)]))),
            pa.list_(pa.struct([pa.field("amount", NARROWED_DECIMAL)])),
            id="decimal256_in_a_struct_in_a_list",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([Decimal("12.5")], pa.decimal128(38, 2)),
            pa.decimal128(38, 2),
            id="decimal128_is_untouched",
        ),
    ],
)
def test_columns_become_a_type_delta_stores(
    tmp_path: Path, transform: Transform, column: pa.Array, expected_type: pa.DataType
) -> None:
    batch = pa.RecordBatch.from_arrays([column], names=["c"])

    transformed = transform(batch)

    assert transformed.schema.field("c").type.equals(expected_type)
    assert transformed.column("c").to_pylist() == column.to_pylist()
    assert _stored(tmp_path, transformed) == column.to_pylist()


@pytest.mark.parametrize(
    "column",
    [
        pytest.param(pa.array([[Decimal("1" * 40)]], pa.list_(WIDE_DECIMAL)), id="nested_in_a_list"),
        pytest.param(
            pa.array([Decimal("12.5"), Decimal("12345678901234567890123456789.5")], WIDE_DECIMAL),
            id="more_integer_digits_than_fit",
        ),
        pytest.param(
            pa.array([Decimal("12.5"), Decimal("123456789012345678901234567890.1234567890")], WIDE_DECIMAL),
            id="more_digits_than_fit",
        ),
        pytest.param(
            pa.array([Decimal("0.12345678901234567890123456789012345678")], pa.decimal256(76, 38)),
            id="more_decimal_places_than_fit",
        ),
    ],
)
def test_a_decimal_too_wide_for_delta_fails_without_a_retry(column: pa.Array) -> None:
    batch = pa.RecordBatch.from_arrays([column], names=["amount"])

    with pytest.raises(UnstorableDecimalError, match='Column "amount"') as raised:
        _transform_unsupported_decimals(batch)

    assert raised.value.non_retryable is True


@pytest.mark.parametrize(
    "transform,column,error",
    [
        pytest.param(
            _transform_unsigned_integers, pa.array([2**64 - 1], pa.uint64()), UnstorableIntegerError, id="uint64_scalar"
        ),
        pytest.param(
            _transform_unsigned_integers,
            pa.array([[2**64 - 1]], pa.list_(pa.uint64())),
            UnstorableIntegerError,
            id="uint64_nested_in_a_list",
        ),
        pytest.param(
            _transform_unsupported_decimals,
            pa.array([[Decimal("1" * 40)]], pa.list_(WIDE_DECIMAL)),
            UnstorableDecimalError,
            id="decimal256_nested_in_a_list",
        ),
    ],
)
def test_a_value_too_large_for_delta_names_its_column(
    transform: Transform, column: pa.Array, error: type[UnstorableIntegerError | UnstorableDecimalError]
) -> None:
    batch = pa.RecordBatch.from_arrays([column], names=["hash_id"])

    with pytest.raises(error, match='Column "hash_id"'):
        transform(batch)


INSTANT = dt.datetime(2024, 6, 1, 12, 34, 56, tzinfo=dt.UTC)
INSTANT_SECONDS = int(INSTANT.timestamp())
INSTANT_NS = INSTANT_SECONDS * 10**9 + 123456789
TODAY = dt.date(2024, 6, 1)


@pytest.mark.parametrize(
    "column,ch_type,expected",
    [
        pytest.param(pa.array([INSTANT_SECONDS], pa.uint32()), "DateTime('UTC')", [INSTANT], id="datetime"),
        pytest.param(
            pa.array([INSTANT_SECONDS, None], pa.uint32()),
            "Nullable(DateTime('UTC'))",
            [INSTANT, None],
            id="nullable_datetime",
        ),
        pytest.param(
            pa.array([INSTANT_NS // 10**6], pa.timestamp("ms", tz="UTC")),
            "DateTime64(3, 'UTC')",
            [INSTANT.replace(microsecond=123000)],
            id="datetime64_3",
        ),
        pytest.param(
            pa.array([INSTANT_NS], pa.timestamp("ns", tz="UTC")),
            "DateTime64(9, 'UTC')",
            [INSTANT.replace(microsecond=123456)],
            id="datetime64_9_keeps_whole_microseconds",
        ),
        pytest.param(
            pa.array([[INSTANT_SECONDS, None]], pa.list_(pa.uint32())),
            "Array(Nullable(DateTime('UTC')))",
            [[INSTANT, None]],
            id="array_datetime",
        ),
        pytest.param(
            pa.array([[INSTANT_NS // 10**6]], pa.list_(pa.timestamp("ms", tz="UTC"))),
            "Array(DateTime64(3, 'UTC'))",
            [[INSTANT.replace(microsecond=123000)]],
            id="array_datetime64_3",
        ),
        pytest.param(
            pa.array([[INSTANT_NS // 10**3]], pa.list_(pa.timestamp("us", tz="UTC"))),
            "Array(DateTime64(6, 'UTC'))",
            [[INSTANT.replace(microsecond=123456)]],
            id="array_datetime64_6",
        ),
        pytest.param(
            pa.array([[INSTANT_NS]], pa.list_(pa.timestamp("ns", tz="UTC"))),
            "Array(DateTime64(9, 'UTC'))",
            [[INSTANT.replace(microsecond=123456)]],
            id="array_datetime64_9",
        ),
        pytest.param(
            pa.array([[[INSTANT_SECONDS]]], pa.list_(pa.list_(pa.uint32()))),
            "Array(Array(DateTime('UTC')))",
            [[[INSTANT]]],
            id="nested_array_datetime",
        ),
        pytest.param(
            pa.array([[[TODAY]]], pa.list_(pa.list_(pa.date32()))),
            "Array(Array(Date))",
            [[[TODAY]]],
            id="nested_array_date",
        ),
        pytest.param(
            pa.array([[("k", TODAY)]], pa.map_(pa.string(), pa.date32())),
            "Map(String, Date)",
            [[("k", TODAY)]],
            id="map_date",
        ),
        pytest.param(
            pa.array([[("k", INSTANT_SECONDS)]], pa.map_(pa.string(), pa.uint32())),
            "Map(String, DateTime('UTC'))",
            [[("k", INSTANT)]],
            id="map_datetime",
        ),
        pytest.param(
            pa.array([{"a": 1, "b": INSTANT_SECONDS}], pa.struct([("a", pa.uint32()), ("b", pa.uint32())])),
            "Tuple(a UInt32, b DateTime('UTC'))",
            [{"a": 1, "b": INSTANT}],
            id="tuple_datetime",
        ),
        pytest.param(
            pa.array([{"updated_count": 1}], pa.struct([("updated_count", pa.uint8())])),
            "Tuple(updated_count UInt8)",
            [{"updated_count": 1}],
            id="tuple_field_named_like_a_date",
        ),
        pytest.param(
            pa.array([[{"ts": INSTANT_SECONDS}]], pa.list_(pa.struct([("ts", pa.uint32())]))),
            "Nested(ts DateTime('UTC'))",
            [[{"ts": INSTANT}]],
            id="nested_datetime",
        ),
        pytest.param(
            pa.array(["candidate"], pa.string()),
            "Enum8('candidate' = 1, 'other' = 2)",
            ["candidate"],
            id="enum_label_named_like_a_date",
        ),
    ],
)
def test_dates_and_times_are_stored_as_the_values_clickhouse_sent(
    tmp_path: Path, column: pa.Array, ch_type: str, expected: list
) -> None:
    batch = pa.RecordBatch.from_arrays([column], names=["c"])

    transformed = _transform_unsigned_integers(_transform_date_and_datetimes(batch, [("c", ch_type)]))

    assert _stored(tmp_path, transformed) == expected


def _strings(values: Sequence[bytes | None], *, large: bool = False) -> pa.Array:
    if large:
        return pa.array(values, pa.large_binary()).view(pa.large_string())
    return pa.array(values, pa.binary()).view(pa.string())


INVALID = [b"ok", b"caf\xc3", None, b"\xff\xfe ok"]
REPLACED = ["ok", "caf\ufffd", None, "\ufffd\ufffd ok"]
# ClickHouse stores a Decimal(18, x) in 64 bits, so it can send a value with 19 digits. Arrow's
# full validation refuses that value, but Delta stores it unchanged.
OVERFLOWING = [Decimal("900000000.0000000001"), None, Decimal("-900000000.0000000001"), Decimal("1.5")]


def _overflowing_decimals() -> pa.Array:
    values = pa.array(OVERFLOWING, pa.decimal128(38, 10))
    return pa.Array.from_buffers(pa.decimal128(18, 10), len(values), values.buffers())


@pytest.mark.parametrize(
    "column,expected",
    [
        pytest.param(_strings(INVALID), REPLACED, id="string"),
        pytest.param(_strings(INVALID, large=True), REPLACED, id="large_string"),
        pytest.param(
            pa.ListArray.from_arrays(pa.array([0, 2, 4], pa.int32()), _strings(INVALID)),
            [REPLACED[:2], REPLACED[2:]],
            id="list_value",
        ),
        pytest.param(
            pa.ListArray.from_arrays(pa.array([0, 2, 4], pa.int32()), _strings(INVALID)).slice(1),
            [REPLACED[2:]],
            id="sliced_list_value",
        ),
        pytest.param(
            pa.StructArray.from_arrays([_strings(INVALID)], names=["label"]),
            [{"label": value} for value in REPLACED],
            id="struct_field",
        ),
        pytest.param(
            pa.array([[(b"k\xff", b"v")], [(b"k", b"v\xc3")]], pa.map_(pa.binary(), pa.binary())).view(
                pa.map_(pa.string(), pa.string())
            ),
            [[("k\ufffd", "v")], [("k", "v\ufffd")]],
            id="map_key_and_value",
        ),
        pytest.param(_strings([b"caf\xc3\xa9", None]), ["café", None], id="valid_utf8_is_untouched"),
        pytest.param(_overflowing_decimals(), OVERFLOWING, id="decimal_wider_than_its_precision_is_untouched"),
        pytest.param(
            pa.StructArray.from_arrays([_overflowing_decimals(), _strings(INVALID)], names=["amount", "label"]),
            [{"amount": amount, "label": label} for amount, label in zip(OVERFLOWING, REPLACED)],
            id="struct_field_next_to_a_decimal_wider_than_its_precision",
        ),
    ],
)
def test_strings_that_are_not_valid_utf8_become_readable(tmp_path: Path, column: pa.Array, expected: list) -> None:
    batch = pa.RecordBatch.from_arrays([column], names=["c"])

    transformed = _replace_invalid_utf8(batch)

    assert transformed.schema.field("c").type.equals(column.type)
    assert _stored(tmp_path, transformed) == expected


def test_repairing_one_invalid_value_decodes_only_a_bounded_slice() -> None:
    values = [b"x" * 1024] * (32 * UTF8_REPAIR_MAX_BYTES // 1024)
    values[len(values) // 2] = b"\xff"
    batch = pa.RecordBatch.from_arrays([_strings(values)], names=["c"])

    tracemalloc.start()
    try:
        transformed = _replace_invalid_utf8(batch)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert transformed.column("c")[len(values) // 2].as_py() == "\ufffd"
    assert peak < 8 * UTF8_REPAIR_MAX_BYTES


@pytest.mark.parametrize(
    "column,key_columns,error,match",
    [
        pytest.param(_strings([b"k\xff", b"k\xfe"]), ("c",), InvalidUtf8KeyError, 'Key column "c"', id="key_column"),
        pytest.param(
            pa.DictionaryArray.from_arrays(pa.array([0, 0], pa.int32()), _strings([b"k\xff"])),
            (),
            ApplicationError,
            'Column "c" .* still has invalid UTF-8',
            id="type_the_repair_does_not_rebuild",
        ),
    ],
)
def test_a_string_that_cannot_be_replaced_fails_instead_of_being_stored(
    column: pa.Array, key_columns: tuple[str, ...], error: type[ApplicationError], match: str
) -> None:
    batch = pa.RecordBatch.from_arrays([column, _strings([b"ok", b"\xff"])], names=["c", "label"])

    with pytest.raises(error, match=match) as raised:
        _replace_invalid_utf8(batch, key_columns=key_columns)

    assert raised.value.non_retryable is True
