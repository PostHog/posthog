from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal, cast

import pyarrow as pa
import pyarrow.compute as pc

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import fold_column_name
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
    is_multi_value_operator,
)

_SCALAR_COMPUTE_OPS = {
    "=": pc.equal,
    "!=": pc.not_equal,
    ">": pc.greater,
    ">=": pc.greater_equal,
    "<": pc.less,
    "<=": pc.less_equal,
}


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _resolve_column_name(table: pa.Table, column_name: str, folded_lookup: dict[str, str]) -> str | None:
    if column_name in table.column_names:
        return column_name
    return folded_lookup.get(fold_column_name(column_name))


def _coerce_integer_column_and_values(
    column: pa.ChunkedArray, raw_values: Sequence[int]
) -> tuple[pa.ChunkedArray, pa.Array]:
    col_type = column.type
    ints = [int(v) for v in raw_values]
    try:
        return column, pa.array(ints, type=col_type)
    except (OverflowError, pa.ArrowInvalid):
        pass

    if not pa.types.is_uint64(col_type):
        try:
            widened_values = pa.array(ints, type=pa.int64())
            return pc.cast(column, pa.int64()), widened_values
        except (OverflowError, pa.ArrowInvalid):
            pass

    decimal_type = pa.decimal128(38, 0)
    return pc.cast(column, decimal_type), pa.array([Decimal(v) for v in ints], type=decimal_type)


def _coerce_decimal_column_and_values(
    column: pa.ChunkedArray, raw_values: Sequence[Decimal | int]
) -> tuple[pa.ChunkedArray, pa.Array]:
    col_type = column.type
    decimals = [v if isinstance(v, Decimal) else Decimal(str(v)) for v in raw_values]
    try:
        return column, pa.array(decimals, type=col_type)
    except (OverflowError, pa.ArrowInvalid):
        pass

    needed_scale = col_type.scale
    for value in decimals:
        exponent = value.as_tuple().exponent
        if isinstance(exponent, int) and exponent < 0:
            needed_scale = max(needed_scale, -exponent)

    if needed_scale <= 38:
        widened_type = pa.decimal128(38, needed_scale)
        try:
            return pc.cast(column, widened_type), pa.array(decimals, type=widened_type)
        except (OverflowError, pa.ArrowInvalid):
            pass

    return pc.cast(column, pa.float64()), pa.array([float(v) for v in decimals], type=pa.float64())


def _parse_iso_timestamp_strings(column: pa.ChunkedArray) -> pa.ChunkedArray | pa.Array:
    target_type = pa.timestamp("us", tz="UTC")
    try:
        return pc.cast(column, target_type)
    except pa.ArrowInvalid:
        pass

    parsed: list[datetime | None] = []
    for raw in column.to_pylist():
        if raw is None:
            parsed.append(None)
            continue
        try:
            text = str(raw).strip()
            if text.endswith(("Z", "z")):
                text = f"{text[:-1]}+00:00"
            parsed.append(_to_utc(datetime.fromisoformat(text)))
        except ValueError:
            parsed.append(None)
    return pa.array(parsed, type=target_type)


def _parse_iso_date_strings(column: pa.ChunkedArray) -> pa.ChunkedArray | pa.Array:
    try:
        return pc.cast(column, pa.date32())
    except pa.ArrowInvalid:
        pass

    parsed: list[date | None] = []
    for raw in column.to_pylist():
        if raw is None:
            parsed.append(None)
            continue
        try:
            parsed.append(date.fromisoformat(str(raw).strip()[:10]))
        except ValueError:
            parsed.append(None)
    return pa.array(parsed, type=pa.date32())


def _coerce_timestamp_column_and_values(
    column: pa.ChunkedArray, raw_values: Sequence[datetime]
) -> tuple[pa.ChunkedArray | pa.Array, pa.Array] | None:
    col_type = column.type
    utc_values = [_to_utc(v) for v in raw_values]

    if pa.types.is_timestamp(col_type):
        target_unit: Literal["ns", "us"] = "ns" if col_type.unit == "ns" else "us"
        if col_type.tz is not None:
            target_type = pa.timestamp(target_unit, tz="UTC")
            target_col = column if col_type == target_type else pc.cast(column, target_type)
            return target_col, pa.array(utc_values, type=target_type)
        target_type = pa.timestamp(target_unit)
        target_col = column if col_type == target_type else pc.cast(column, target_type)
        return target_col, pa.array([dt.replace(tzinfo=None) for dt in utc_values], type=target_type)

    if pa.types.is_integer(col_type):
        if all(dt.microsecond == 0 for dt in utc_values):
            epoch_ints = [int(dt.timestamp()) for dt in utc_values]
            target_col = column if pa.types.is_int64(col_type) else pc.cast(column, pa.int64())
            return target_col, pa.array(epoch_ints, type=pa.int64())
        epoch_floats = [dt.timestamp() for dt in utc_values]
        return pc.cast(column, pa.float64()), pa.array(epoch_floats, type=pa.float64())

    if pa.types.is_date(col_type):
        target_type = pa.timestamp("us")
        return pc.cast(column, target_type), pa.array([dt.replace(tzinfo=None) for dt in utc_values], type=target_type)

    if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
        target_type = pa.timestamp("us", tz="UTC")
        return _parse_iso_timestamp_strings(column), pa.array(utc_values, type=target_type)

    return None


def _prepare_column_and_values(
    column: pa.ChunkedArray, row_filter: ValidatedRowFilter
) -> tuple[pa.ChunkedArray | pa.Array, pa.Array] | None:
    if pa.types.is_dictionary(column.type):
        column = pc.cast(column, column.type.value_type)

    col_type = column.type
    raw_values = list(row_filter.value) if is_multi_value_operator(row_filter.operator) else [row_filter.value]
    category = row_filter.category

    if category is ColumnTypeCategory.INTEGER:
        if pa.types.is_integer(col_type):
            return _coerce_integer_column_and_values(column, raw_values)
        if pa.types.is_floating(col_type):
            return pc.cast(column, pa.float64()), pa.array([float(v) for v in raw_values], type=pa.float64())
        if pa.types.is_decimal(col_type):
            return _coerce_decimal_column_and_values(column, raw_values)
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return pc.cast(column, pa.int64()), pa.array([int(v) for v in raw_values], type=pa.int64())
        return None

    if category is ColumnTypeCategory.NUMERIC:
        if pa.types.is_decimal(col_type):
            return _coerce_decimal_column_and_values(column, raw_values)
        if pa.types.is_floating(col_type) or pa.types.is_integer(col_type):
            # Cast float16/float32/integer columns to float64 because PyArrow lacks float16 compare kernels.
            return pc.cast(column, pa.float64()), pa.array([float(v) for v in raw_values], type=pa.float64())
        return None

    if category is ColumnTypeCategory.STRING:
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return column, pa.array([str(v) for v in raw_values], type=col_type)
        return None

    if category is ColumnTypeCategory.BOOLEAN:
        if pa.types.is_boolean(col_type):
            return column, pa.array([bool(v) for v in raw_values], type=pa.bool_())
        return None

    if category is ColumnTypeCategory.DATE:
        if pa.types.is_date(col_type):
            return column, pa.array(raw_values, type=col_type)
        if pa.types.is_timestamp(col_type):
            datetimes = [datetime(v.year, v.month, v.day, tzinfo=UTC) for v in raw_values]
            return _coerce_timestamp_column_and_values(column, datetimes)
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return _parse_iso_date_strings(column), pa.array(raw_values, type=pa.date32())
        return None

    if category is ColumnTypeCategory.TIMESTAMP:
        return _coerce_timestamp_column_and_values(column, raw_values)

    return None


def _evaluate_filter_mask(
    column: pa.ChunkedArray | pa.Array, operator: str, values: pa.Array
) -> pa.Array | pa.ChunkedArray:
    if operator == "IN":
        # Mask with is_valid so NULL rows evaluate to false under SQL three-valued NULL semantics.
        return cast(pa.Array | pa.ChunkedArray, pc.and_kleene(pc.is_in(column, value_set=values), pc.is_valid(column)))
    if operator == "NOT IN":
        # PyArrow is_in returns False (not null) on nulls, so invert alone would keep NULL rows.
        return cast(
            pa.Array | pa.ChunkedArray,
            pc.and_kleene(pc.invert(pc.is_in(column, value_set=values)), pc.is_valid(column)),
        )

    compute_fn = _SCALAR_COMPUTE_OPS[operator]
    return cast(pa.Array | pa.ChunkedArray, compute_fn(column, values[0]))


def apply_row_filters_to_table(table: pa.Table, filters: Sequence[ValidatedRowFilter]) -> pa.Table:
    """Filter an Arrow table in memory using SQL three-valued NULL semantics.

    Returns rows matching every filter (AND). A column absent from the batch or typed as
    `pa.null()` is treated as all-NULL, so any predicate over it drops all rows in the batch.
    """
    if not filters or table.num_rows == 0:
        return table

    folded_lookup = {fold_column_name(name): name for name in table.column_names}
    combined_mask: pa.Array | pa.ChunkedArray | None = None

    for row_filter in filters:
        resolved_name = _resolve_column_name(table, row_filter.column, folded_lookup)
        if resolved_name is None:
            return table.slice(0, 0)

        column = table.column(resolved_name)
        if pa.types.is_null(column.type):
            return table.slice(0, 0)

        prepared = _prepare_column_and_values(column, row_filter)
        if prepared is None:
            raise ValueError(f"Cannot apply row filter on column {row_filter.column!r} with Arrow type {column.type}")
        target_column, target_values = prepared
        mask = _evaluate_filter_mask(target_column, row_filter.operator, target_values)
        combined_mask = (
            mask if combined_mask is None else cast(pa.Array | pa.ChunkedArray, pc.and_kleene(combined_mask, mask))
        )

    if combined_mask is None:
        return table
    return table.filter(combined_mask)
