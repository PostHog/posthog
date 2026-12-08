from __future__ import annotations

import math
import operator as py_operator
from bisect import bisect_left
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

import pyarrow as pa
import pyarrow.compute as pc

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import fold_column_name
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
    is_multi_value_operator,
)
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException

_SCALAR_COMPUTE_OPS = {
    "=": pc.equal,
    "!=": pc.not_equal,
    ">": pc.greater,
    ">=": pc.greater_equal,
    "<": pc.less,
    "<=": pc.less_equal,
}

_PY_SCALAR_OPS = {
    "=": py_operator.eq,
    "!=": py_operator.ne,
    ">": py_operator.gt,
    ">=": py_operator.ge,
    "<": py_operator.lt,
    "<=": py_operator.le,
}


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _resolve_column_name(table: pa.Table, column_name: str, folded_lookup: dict[str, str]) -> str | None:
    if column_name in table.column_names:
        return column_name
    return folded_lookup.get(fold_column_name(column_name))


def _is_coercible_to_string(col_type: pa.DataType) -> bool:
    return (
        pa.types.is_integer(col_type)
        or pa.types.is_floating(col_type)
        or pa.types.is_decimal(col_type)
        or pa.types.is_boolean(col_type)
        or pa.types.is_date(col_type)
        or pa.types.is_timestamp(col_type)
    )


def _to_exact_decimal(value: Decimal | int | float | str) -> Decimal | None:
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, float):
        return Decimal.from_float(value) if math.isfinite(value) else None
    try:
        dec = Decimal(value) if isinstance(value, int) else Decimal(str(value))
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _int_fits_float64_exactly(value: int) -> bool:
    try:
        as_float = float(value)
    except OverflowError:
        return False
    return math.isfinite(as_float) and int(as_float) == value


def _decimal_fits_float64_for_float_col(value: Decimal) -> bool:
    try:
        as_float = float(value)
    except OverflowError:
        return False
    if not math.isfinite(as_float):
        return False
    # At or above 2^52 every float64 is an exact integer (ULP >= 1), so Decimal.from_float has no
    # binary-fraction mismatch and exact Decimal comparison avoids rounding thresholds onto neighbor floats.
    if abs(value) >= (1 << 52):
        return Decimal.from_float(as_float) == value
    return True


def _evaluate_exact_decimal_mask(
    raw_items: Sequence[Decimal | int | float | str | None], operator: str, decimals: Sequence[Decimal]
) -> pa.Array:
    """Exact Python `Decimal` fallback when Arrow widening would overflow or lose precision.

    Uses sorted binary search for `IN` / `NOT IN` so adversarial `Decimal` hash collisions cannot
    degrade membership lookups to O(N * M).
    """
    if operator in ("IN", "NOT IN"):
        sorted_values = sorted(decimals)
        is_not_in = operator == "NOT IN"
        results: list[bool | None] = []
        for item in raw_items:
            if item is None:
                results.append(False)
                continue
            dec = _to_exact_decimal(item)
            if dec is None:
                results.append(False)
                continue
            idx = bisect_left(sorted_values, dec)
            matched = idx < len(sorted_values) and sorted_values[idx] == dec
            results.append(not matched if is_not_in else matched)
        return pa.array(results, type=pa.bool_())

    compare = _PY_SCALAR_OPS[operator]
    target = decimals[0]
    results = []
    for item in raw_items:
        if item is None:
            results.append(None)
            continue
        dec = _to_exact_decimal(item)
        if dec is None:
            results.append(None)
            continue
        results.append(bool(compare(dec, target)))
    return pa.array(results, type=pa.bool_())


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
) -> tuple[pa.ChunkedArray, pa.Array] | None:
    col_type = column.type
    decimals = [v if isinstance(v, Decimal) else Decimal(str(v)) for v in raw_values]
    try:
        return column, pa.array(decimals, type=col_type)
    except (OverflowError, pa.ArrowInvalid):
        pass

    needed_scale = col_type.scale
    max_int_digits = max(col_type.precision - col_type.scale, 1)
    for value in decimals:
        digits = value.as_tuple()
        exponent = digits.exponent
        if isinstance(exponent, int):
            scale = -exponent if exponent < 0 else 0
            int_digits = max(len(digits.digits) + exponent, 1)
            needed_scale = max(needed_scale, scale)
            max_int_digits = max(max_int_digits, int_digits)

    needed_precision = max_int_digits + needed_scale
    if needed_precision <= 38 and needed_scale <= 38:
        widened_128 = pa.decimal128(38, needed_scale)
        try:
            return pc.cast(column, widened_128), pa.array(decimals, type=widened_128)
        except (OverflowError, pa.ArrowInvalid):
            pass

    if needed_precision <= 76 and needed_scale <= 76:
        widened_256 = pa.decimal256(76, needed_scale)
        try:
            return pc.cast(column, widened_256), pa.array(decimals, type=widened_256)
        except (OverflowError, pa.ArrowInvalid):
            pass

    # Caller falls back to exact Python Decimal comparison rather than rounding to float64.
    return None


def _parse_integer_strings(column: pa.ChunkedArray) -> pa.ChunkedArray | pa.Array:
    try:
        return pc.cast(column, pa.int64())
    except pa.ArrowInvalid:
        pass

    parsed: list[int | None] = []
    for raw in column.to_pylist():
        if raw is None:
            parsed.append(None)
            continue
        try:
            parsed.append(int(str(raw).strip()))
        except ValueError:
            parsed.append(None)
    return pa.array(parsed, type=pa.int64())


def _parse_decimal_strings(column: pa.ChunkedArray) -> list[Decimal | None]:
    parsed: list[Decimal | None] = []
    for raw in column.to_pylist():
        if raw is None:
            parsed.append(None)
            continue
        try:
            dec = Decimal(str(raw).strip())
            parsed.append(dec if dec.is_finite() else None)
        except InvalidOperation:
            parsed.append(None)
    return parsed


def _parse_boolean_strings(column: pa.ChunkedArray) -> pa.Array:
    parsed: list[bool | None] = []
    for raw in column.to_pylist():
        if raw is None:
            parsed.append(None)
            continue
        normalized = str(raw).strip().lower()
        if normalized in ("true", "1"):
            parsed.append(True)
        elif normalized in ("false", "0"):
            parsed.append(False)
        else:
            parsed.append(None)
    return pa.array(parsed, type=pa.bool_())


def _parse_boolean_ints(column: pa.ChunkedArray) -> pa.Array:
    parsed: list[bool | None] = []
    for raw in column.to_pylist():
        if raw == 1:
            parsed.append(True)
        elif raw == 0:
            parsed.append(False)
        else:
            parsed.append(None)
    return pa.array(parsed, type=pa.bool_())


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

    if pa.types.is_floating(col_type):
        return pc.cast(column, pa.float64()), pa.array([dt.timestamp() for dt in utc_values], type=pa.float64())

    if pa.types.is_date(col_type):
        target_type = pa.timestamp("us")
        return pc.cast(column, target_type), pa.array([dt.replace(tzinfo=None) for dt in utc_values], type=target_type)

    if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
        target_type = pa.timestamp("us", tz="UTC")
        return _parse_iso_timestamp_strings(column), pa.array(utc_values, type=target_type)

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


def _evaluate_column_filter(column: pa.ChunkedArray, row_filter: ValidatedRowFilter) -> pa.Array | pa.ChunkedArray:
    if pa.types.is_dictionary(column.type):
        column = pc.cast(column, column.type.value_type)

    col_type = column.type
    raw_values = list(row_filter.value) if is_multi_value_operator(row_filter.operator) else [row_filter.value]
    category = row_filter.category

    if category is ColumnTypeCategory.INTEGER:
        if pa.types.is_integer(col_type):
            target_col, target_vals = _coerce_integer_column_and_values(column, raw_values)
            return _evaluate_filter_mask(target_col, row_filter.operator, target_vals)
        if pa.types.is_floating(col_type):
            ints = [int(v) for v in raw_values]
            if all(_int_fits_float64_exactly(v) for v in ints):
                return _evaluate_filter_mask(
                    pc.cast(column, pa.float64()),
                    row_filter.operator,
                    pa.array([float(v) for v in ints], type=pa.float64()),
                )
            return _evaluate_exact_decimal_mask(
                pc.cast(column, pa.float64()).to_pylist(), row_filter.operator, [Decimal(v) for v in ints]
            )
        if pa.types.is_decimal(col_type):
            decimals = [Decimal(v) for v in raw_values]
            coerced = _coerce_decimal_column_and_values(column, decimals)
            if coerced is None:
                return _evaluate_exact_decimal_mask(column.to_pylist(), row_filter.operator, decimals)
            return _evaluate_filter_mask(coerced[0], row_filter.operator, coerced[1])
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return _evaluate_filter_mask(
                _parse_integer_strings(column),
                row_filter.operator,
                pa.array([int(v) for v in raw_values], type=pa.int64()),
            )

    elif category is ColumnTypeCategory.NUMERIC:
        if pa.types.is_decimal(col_type):
            decimals = [v if isinstance(v, Decimal) else Decimal(str(v)) for v in raw_values]
            coerced = _coerce_decimal_column_and_values(column, decimals)
            if coerced is None:
                return _evaluate_exact_decimal_mask(column.to_pylist(), row_filter.operator, decimals)
            return _evaluate_filter_mask(coerced[0], row_filter.operator, coerced[1])
        if pa.types.is_integer(col_type):
            decimals = [v if isinstance(v, Decimal) else Decimal(str(v)) for v in raw_values]
            decimal_col = pc.cast(column, pa.decimal128(38, 0))
            coerced = _coerce_decimal_column_and_values(decimal_col, decimals)
            if coerced is None:
                return _evaluate_exact_decimal_mask(column.to_pylist(), row_filter.operator, decimals)
            return _evaluate_filter_mask(coerced[0], row_filter.operator, coerced[1])
        if pa.types.is_floating(col_type):
            decimals = [v if isinstance(v, Decimal) else Decimal(str(v)) for v in raw_values]
            if all(_decimal_fits_float64_for_float_col(d) for d in decimals):
                # Cast float16/float32 columns to float64 because PyArrow lacks float16 compare kernels.
                return _evaluate_filter_mask(
                    pc.cast(column, pa.float64()),
                    row_filter.operator,
                    pa.array([float(d) for d in decimals], type=pa.float64()),
                )
            return _evaluate_exact_decimal_mask(
                pc.cast(column, pa.float64()).to_pylist(), row_filter.operator, decimals
            )
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            decimals = [v if isinstance(v, Decimal) else Decimal(str(v)) for v in raw_values]
            return _evaluate_exact_decimal_mask(_parse_decimal_strings(column), row_filter.operator, decimals)

    elif category is ColumnTypeCategory.STRING:
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return _evaluate_filter_mask(
                column, row_filter.operator, pa.array([str(v) for v in raw_values], type=col_type)
            )
        if _is_coercible_to_string(col_type):
            return _evaluate_filter_mask(
                pc.cast(column, pa.string()),
                row_filter.operator,
                pa.array([str(v) for v in raw_values], type=pa.string()),
            )

    elif category is ColumnTypeCategory.BOOLEAN:
        if pa.types.is_boolean(col_type):
            return _evaluate_filter_mask(
                column, row_filter.operator, pa.array([bool(v) for v in raw_values], type=pa.bool_())
            )
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return _evaluate_filter_mask(
                _parse_boolean_strings(column),
                row_filter.operator,
                pa.array([bool(v) for v in raw_values], type=pa.bool_()),
            )
        if pa.types.is_integer(col_type):
            return _evaluate_filter_mask(
                _parse_boolean_ints(column),
                row_filter.operator,
                pa.array([bool(v) for v in raw_values], type=pa.bool_()),
            )

    elif category is ColumnTypeCategory.DATE:
        if pa.types.is_date(col_type):
            return _evaluate_filter_mask(column, row_filter.operator, pa.array(raw_values, type=col_type))
        if pa.types.is_timestamp(col_type):
            datetimes = [datetime(v.year, v.month, v.day, tzinfo=UTC) for v in raw_values]
            coerced_ts = _coerce_timestamp_column_and_values(column, datetimes)
            if coerced_ts is not None:
                return _evaluate_filter_mask(coerced_ts[0], row_filter.operator, coerced_ts[1])
        if pa.types.is_string(col_type) or pa.types.is_large_string(col_type):
            return _evaluate_filter_mask(
                _parse_iso_date_strings(column), row_filter.operator, pa.array(raw_values, type=pa.date32())
            )

    elif category is ColumnTypeCategory.TIMESTAMP:
        coerced_ts = _coerce_timestamp_column_and_values(column, raw_values)
        if coerced_ts is not None:
            return _evaluate_filter_mask(coerced_ts[0], row_filter.operator, coerced_ts[1])

    raise ValueError(f"Cannot apply row filter on column {row_filter.column!r} with Arrow type {column.type}")


def ambiguous_row_filter_columns(
    filters: Sequence[ValidatedRowFilter],
    source_column_names: Iterable[str],
    *,
    preserve_column_names: bool = False,
) -> list[str]:
    """Filtered columns that cannot be bound unambiguously to a single source column.

    When normalization folds two source columns to the same name (for example `isPublic` and
    `is_public`), `normalize_table_column_names` prefixes `_` to the colliding column. A filter
    saved under `is_public` (or the `_is_public` alias) can no longer identify which source
    column it targets, so callers reject the batch instead of evaluating against the wrong column.
    """
    raw_names = list(source_column_names)
    exact_counts: dict[str, int] = {}
    folded_counts: dict[str, int] = {}
    for name in raw_names:
        exact_counts[name] = exact_counts.get(name, 0) + 1
        folded = fold_column_name(name)
        folded_counts[folded] = folded_counts.get(folded, 0) + 1

    ambiguous: list[str] = []
    for row_filter in filters:
        col = row_filter.column
        if preserve_column_names and col in exact_counts:
            if exact_counts[col] > 1:
                ambiguous.append(col)
            continue

        folded = fold_column_name(col)
        if folded_counts.get(folded, 0) > 1:
            ambiguous.append(col)
            continue

        if col.startswith("_") and folded not in folded_counts:
            stripped = col.lstrip("_")
            if stripped and folded_counts.get(fold_column_name(stripped), 0) > 1:
                ambiguous.append(col)

    return ambiguous


def apply_row_filters_to_table(
    table: pa.Table,
    filters: Sequence[ValidatedRowFilter],
    *,
    source_column_names: Iterable[str] | None = None,
    preserve_column_names: bool = False,
) -> pa.Table:
    """Filter an Arrow table in memory using SQL three-valued NULL semantics.

    Returns rows matching every filter (AND). A column absent from the batch or typed as
    `pa.null()` is treated as all-NULL, so any predicate over it drops all rows in the batch.
    Raises `NonRetryableException` if a filtered column matches multiple source columns after
    normalization so a name collision cannot silently evaluate against the wrong column.
    """
    if not filters:
        return table

    effective_source_names = table.column_names if source_column_names is None else source_column_names
    ambiguous = ambiguous_row_filter_columns(
        filters, effective_source_names, preserve_column_names=preserve_column_names
    )
    if ambiguous:
        raise NonRetryableException(
            f"Cannot apply row filter on {sorted(set(ambiguous))}: multiple source columns have this name "
            "after normalization. Rename one of the source columns or update the row filter to sync this table."
        )

    if table.num_rows == 0:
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

        mask = _evaluate_column_filter(column, row_filter)
        combined_mask = (
            mask if combined_mask is None else cast(pa.Array | pa.ChunkedArray, pc.and_kleene(combined_mask, mask))
        )

    if combined_mask is None:
        return table
    return table.filter(combined_mask)
