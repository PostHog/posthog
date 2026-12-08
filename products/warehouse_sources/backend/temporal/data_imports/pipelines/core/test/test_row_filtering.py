from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

import pyarrow as pa

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.row_filtering import (
    apply_row_filters_to_table,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException


class TestApplyRowFiltersToTable:
    @pytest.mark.parametrize(
        "operator,value,expected_ids",
        [
            ("=", 20, [2]),
            ("!=", 20, [1, 3]),
            (">", 20, [3]),
            (">=", 20, [2, 3]),
            ("<", 20, [1]),
            ("<=", 20, [1, 2]),
            ("IN", [10, 30], [1, 3]),
            ("NOT IN", [10, 30], [2]),
        ],
    )
    def test_all_operators_and_sql_null_semantics(self, operator: str, value: Any, expected_ids: list[int]) -> None:
        table = pa.table({"id": [1, 2, 3, 4], "amount": pa.array([10, 20, 30, None], type=pa.int64())})
        row_filter = ValidatedRowFilter(
            column="amount", operator=operator, value=value, category=ColumnTypeCategory.INTEGER
        )
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == expected_ids

    def test_multiple_filters_are_anded(self) -> None:
        table = pa.table(
            {
                "id": [1, 2, 3, 4],
                "status": pa.array(["paid", "paid", "draft", "paid"], type=pa.large_string()),
                "amount": [50, 150, 200, 120],
            }
        )
        filters = [
            ValidatedRowFilter(column="status", operator="=", value="paid", category=ColumnTypeCategory.STRING),
            ValidatedRowFilter(column="amount", operator=">=", value=100, category=ColumnTypeCategory.INTEGER),
        ]
        result = apply_row_filters_to_table(table, filters)
        assert result["id"].to_pylist() == [2, 4]

    def test_missing_column_returns_empty_table_with_same_schema(self) -> None:
        table = pa.table({"id": [1, 2], "status": ["paid", "draft"]})
        row_filter = ValidatedRowFilter(
            column="currency", operator="=", value="usd", category=ColumnTypeCategory.STRING
        )
        result = apply_row_filters_to_table(table, [row_filter])
        assert result.num_rows == 0
        assert result.schema == table.schema

    def test_all_null_column_returns_empty_table(self) -> None:
        table = pa.table({"id": [1, 2], "status": pa.array([None, None], type=pa.null())})
        row_filter = ValidatedRowFilter(
            column="status", operator="!=", value="draft", category=ColumnTypeCategory.STRING
        )
        result = apply_row_filters_to_table(table, [row_filter])
        assert result.num_rows == 0

    def test_case_folded_column_lookup(self) -> None:
        table = pa.table({"id": [1, 2], "customer_id": ["cus_1", "cus_2"]})
        row_filter = ValidatedRowFilter(
            column="CustomerId", operator="=", value="cus_2", category=ColumnTypeCategory.STRING
        )
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == [2]

    @pytest.mark.parametrize(
        "arrow_type,values,filter_value,category,expected_ids",
        [
            (pa.float16(), [1.5, 2.5, 3.5], Decimal("2.5"), ColumnTypeCategory.NUMERIC, [2, 3]),
            (
                pa.decimal128(10, 2),
                [Decimal("10.00"), Decimal("20.50"), Decimal("30.00")],
                Decimal("20.505"),
                ColumnTypeCategory.NUMERIC,
                [3],
            ),
            (pa.bool_(), [True, False, None], True, ColumnTypeCategory.BOOLEAN, [1]),
            (
                pa.date32(),
                [date(2024, 1, 1), date(2024, 2, 1), None],
                date(2024, 2, 1),
                ColumnTypeCategory.DATE,
                [2],
            ),
            (
                pa.date64(),
                [date(2024, 1, 1), date(2024, 2, 1)],
                date(2024, 2, 1),
                ColumnTypeCategory.DATE,
                [2],
            ),
        ],
    )
    def test_scalar_type_coercion(
        self,
        arrow_type: pa.DataType,
        values: list[Any],
        filter_value: Any,
        category: ColumnTypeCategory,
        expected_ids: list[int],
    ) -> None:
        table = pa.table({"id": list(range(1, len(values) + 1)), "val": pa.array(values, type=arrow_type)})
        row_filter = ValidatedRowFilter(column="val", operator=">=", value=filter_value, category=category)
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == expected_ids

    @pytest.mark.parametrize(
        "arrow_type,col_values,filter_dt,expected_ids",
        [
            (
                pa.timestamp("us", tz="UTC"),
                [datetime(2024, 1, 1, 0, 0, tzinfo=UTC), datetime(2024, 1, 2, 0, 0, tzinfo=UTC)],
                datetime(2024, 1, 1, 12, 0),
                [2],
            ),
            (
                pa.timestamp("us"),
                [datetime(2024, 1, 1, 0, 0), datetime(2024, 1, 2, 0, 0)],
                datetime(2024, 1, 1, 18, 0, tzinfo=timezone(timedelta(hours=-5))),
                [2],
            ),
            (
                pa.timestamp("s", tz="UTC"),
                [datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2024, 1, 1, 0, 0, 1, tzinfo=UTC)],
                datetime(2024, 1, 1, 0, 0, 0, 500000, tzinfo=UTC),
                [2],
            ),
            (
                pa.string(),
                ["2024-01-01T00:00:00Z", "2024-01-02T00:00:00+00:00", None],
                datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
                [2],
            ),
        ],
    )
    def test_timestamp_variants(
        self,
        arrow_type: pa.DataType,
        col_values: list[Any],
        filter_dt: datetime,
        expected_ids: list[int],
    ) -> None:
        table = pa.table(
            {"id": list(range(1, len(col_values) + 1)), "created_at": pa.array(col_values, type=arrow_type)}
        )
        row_filter = ValidatedRowFilter(
            column="created_at", operator=">", value=filter_dt, category=ColumnTypeCategory.TIMESTAMP
        )
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == expected_ids

    @pytest.mark.parametrize(
        "operator,filter_value,expected_ids",
        [
            (">=", datetime(2024, 1, 2, 0, 0, tzinfo=UTC), [2, 3]),
            ("!=", datetime(2024, 1, 2, 0, 0, tzinfo=UTC), [1, 3]),
            (">", datetime(2024, 1, 2, 0, 0, 0, 500000, tzinfo=UTC), [3]),
            (
                "IN",
                [datetime(2024, 1, 1, 0, 0, tzinfo=UTC), datetime(2024, 1, 3, 0, 0, tzinfo=UTC)],
                [1, 3],
            ),
        ],
    )
    def test_datetime_filter_against_int64_unix_epoch_column(
        self, operator: str, filter_value: Any, expected_ids: list[int]
    ) -> None:
        epochs = [
            int(datetime(2024, 1, 1, 0, 0, tzinfo=UTC).timestamp()),
            int(datetime(2024, 1, 2, 0, 0, tzinfo=UTC).timestamp()),
            int(datetime(2024, 1, 3, 0, 0, tzinfo=UTC).timestamp()),
            None,
        ]
        table = pa.table({"id": [1, 2, 3, 4], "created": pa.array(epochs, type=pa.int64())})
        row_filter = ValidatedRowFilter(
            column="created", operator=operator, value=filter_value, category=ColumnTypeCategory.TIMESTAMP
        )
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == expected_ids

    def test_integer_widens_when_filter_exceeds_int32_range(self) -> None:
        table = pa.table({"id": [1, 2], "val": pa.array([10, 20], type=pa.int32())})
        row_filter = ValidatedRowFilter(column="val", operator="<", value=10**12, category=ColumnTypeCategory.INTEGER)
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == [1, 2]

    def test_chunked_and_parsed_columns_combine_cleanly(self) -> None:
        part1 = pa.table({"id": [1, 2], "created_at": ["2024-01-01T00:00:00Z", "2024-01-03T00:00:00Z"]})
        part2 = pa.table({"id": [3, 4], "created_at": ["2024-01-04T00:00:00Z", "2024-01-05T00:00:00Z"]})
        table = pa.concat_tables([part1, part2])
        filters = [
            ValidatedRowFilter(column="id", operator=">=", value=2, category=ColumnTypeCategory.INTEGER),
            ValidatedRowFilter(
                column="created_at",
                operator="<",
                value=datetime(2024, 1, 5, 0, 0, tzinfo=UTC),
                category=ColumnTypeCategory.TIMESTAMP,
            ),
        ]
        result = apply_row_filters_to_table(table, filters)
        assert result["id"].to_pylist() == [2, 3]

    def test_exact_decimal128_widening_beyond_float64_precision(self) -> None:
        max_38 = Decimal("99999999999999999999999999999999999999")
        threshold = Decimal("99999999999999999999999999999999999999.1")
        table = pa.table({"id": [1, 2], "amount": pa.array([max_38, None], type=pa.decimal128(38, 0))})

        eq_filter = ValidatedRowFilter(
            column="amount", operator="=", value=threshold, category=ColumnTypeCategory.NUMERIC
        )
        lt_filter = ValidatedRowFilter(
            column="amount", operator="<", value=threshold, category=ColumnTypeCategory.NUMERIC
        )
        assert apply_row_filters_to_table(table, [eq_filter])["id"].to_pylist() == []
        assert apply_row_filters_to_table(table, [lt_filter])["id"].to_pylist() == [1]

    def test_exact_decimal_fallback_beyond_decimal256_precision(self) -> None:
        val = Decimal("10")
        huge_threshold = Decimal("1" + "0" * 78 + ".5")
        table = pa.table({"id": [1, 2], "amount": pa.array([val, None], type=pa.decimal128(10, 0))})
        lt_filter = ValidatedRowFilter(
            column="amount", operator="<", value=huge_threshold, category=ColumnTypeCategory.NUMERIC
        )
        assert apply_row_filters_to_table(table, [lt_filter])["id"].to_pylist() == [1]

    @pytest.mark.parametrize(
        "arrow_type,values,operator,filter_value,category,expected_ids",
        [
            (pa.int64(), [100, 200, None], "=", "200", ColumnTypeCategory.STRING, [2]),
            (pa.bool_(), [True, False, None], "=", "true", ColumnTypeCategory.STRING, [1]),
            (pa.string(), ["10", "25", "bad", None], ">", 15, ColumnTypeCategory.INTEGER, [2]),
            (pa.string(), ["10.50", "20.75", "bad", None], ">=", Decimal("20.75"), ColumnTypeCategory.NUMERIC, [2]),
            (pa.string(), ["true", "false", "unknown", None], "=", True, ColumnTypeCategory.BOOLEAN, [1]),
            (pa.int64(), [1, 0, 2, None], "=", False, ColumnTypeCategory.BOOLEAN, [2]),
            (
                pa.float64(),
                [datetime(2024, 1, 1, tzinfo=UTC).timestamp(), datetime(2024, 1, 2, tzinfo=UTC).timestamp(), None],
                ">",
                datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
                ColumnTypeCategory.TIMESTAMP,
                [2],
            ),
        ],
    )
    def test_coerces_compatible_scalar_batch_type_drift(
        self,
        arrow_type: pa.DataType,
        values: list[Any],
        operator: str,
        filter_value: Any,
        category: ColumnTypeCategory,
        expected_ids: list[int],
    ) -> None:
        table = pa.table({"id": list(range(1, len(values) + 1)), "col": pa.array(values, type=arrow_type)})
        row_filter = ValidatedRowFilter(column="col", operator=operator, value=filter_value, category=category)
        result = apply_row_filters_to_table(table, [row_filter])
        assert result["id"].to_pylist() == expected_ids

    @pytest.mark.parametrize("filter_column", ["is_public", "_is_public"])
    def test_rejects_ambiguous_folded_column_collision(self, filter_column: str) -> None:
        normalized_table = pa.table({"id": [1, 2], "_is_public": [False, False], "is_public": [True, True]})
        row_filter = ValidatedRowFilter(
            column=filter_column, operator="=", value=True, category=ColumnTypeCategory.BOOLEAN
        )
        with pytest.raises(NonRetryableException, match=filter_column):
            apply_row_filters_to_table(
                normalized_table,
                [row_filter],
                source_column_names=["id", "isPublic", "is_public"],
            )

    def test_unrelated_filter_succeeds_despite_other_column_collision(self) -> None:
        normalized_table = pa.table(
            {"id": [1, 2], "_is_public": [False, True], "is_public": [True, False], "status": ["keep", "drop"]}
        )
        row_filter = ValidatedRowFilter(column="status", operator="=", value="keep", category=ColumnTypeCategory.STRING)
        result = apply_row_filters_to_table(
            normalized_table,
            [row_filter],
            source_column_names=["id", "isPublic", "is_public", "status"],
        )
        assert result["id"].to_pylist() == [1]

    def test_preserve_column_names_allows_exact_match_and_rejects_ambiguous_folded_lookup(self) -> None:
        table = pa.table({"id": [1, 2], "isPublic": [True, False], "is_public": [False, True]})
        exact_filter = ValidatedRowFilter(
            column="isPublic", operator="=", value=True, category=ColumnTypeCategory.BOOLEAN
        )
        result = apply_row_filters_to_table(
            table,
            [exact_filter],
            source_column_names=table.column_names,
            preserve_column_names=True,
        )
        assert result["id"].to_pylist() == [1]

        folded_filter = ValidatedRowFilter(
            column="IsPublic", operator="=", value=True, category=ColumnTypeCategory.BOOLEAN
        )
        with pytest.raises(NonRetryableException, match="IsPublic"):
            apply_row_filters_to_table(
                table,
                [folded_filter],
                source_column_names=table.column_names,
                preserve_column_names=True,
            )

    def test_mixed_numeric_comparisons_avoid_float64_precision_loss(self) -> None:
        float_table = pa.table({"id": [1], "account_id": pa.array([9007199254740992.0], type=pa.float64())})
        int_eq = ValidatedRowFilter(
            column="account_id", operator="=", value=9007199254740993, category=ColumnTypeCategory.INTEGER
        )
        int_lt = ValidatedRowFilter(
            column="account_id", operator="<", value=9007199254740993, category=ColumnTypeCategory.INTEGER
        )
        assert apply_row_filters_to_table(float_table, [int_eq])["id"].to_pylist() == []
        assert apply_row_filters_to_table(float_table, [int_lt])["id"].to_pylist() == [1]

        int_table = pa.table({"id": [1, 2], "amount": pa.array([9007199254740992, 9007199254740993], type=pa.int64())})
        num_eq = ValidatedRowFilter(
            column="amount", operator="=", value=Decimal("9007199254740993"), category=ColumnTypeCategory.NUMERIC
        )
        assert apply_row_filters_to_table(int_table, [num_eq])["id"].to_pylist() == [2]

        num_half_eq = ValidatedRowFilter(
            column="account_id",
            operator="=",
            value=Decimal("9007199254740992.5"),
            category=ColumnTypeCategory.NUMERIC,
        )
        assert apply_row_filters_to_table(float_table, [num_half_eq])["id"].to_pylist() == []

        price_table = pa.table({"id": [1, 2], "price": pa.array([0.1, 0.2], type=pa.float64())})
        price_eq = ValidatedRowFilter(
            column="price", operator="=", value=Decimal("0.1"), category=ColumnTypeCategory.NUMERIC
        )
        assert apply_row_filters_to_table(price_table, [price_eq])["id"].to_pylist() == [1]

    def test_exact_decimal_in_handles_hash_colliding_values(self) -> None:
        modulus = Decimal(sys.hash_info.modulus)
        colliding = [Decimal(1) + modulus * k for k in range(1, 50)]
        assert len({hash(v) for v in colliding}) == 1
        oversized = Decimal("1" + "0" * 78)
        filter_values = [*colliding, oversized]

        target = colliding[25]
        other = Decimal(1) + modulus * 99
        table = pa.table({"id": [1, 2, 3], "val": pa.array([target, other, None], type=pa.decimal128(38, 0))})

        in_filter = ValidatedRowFilter(
            column="val", operator="IN", value=filter_values, category=ColumnTypeCategory.NUMERIC
        )
        not_in_filter = ValidatedRowFilter(
            column="val", operator="NOT IN", value=filter_values, category=ColumnTypeCategory.NUMERIC
        )
        assert apply_row_filters_to_table(table, [in_filter])["id"].to_pylist() == [1]
        assert apply_row_filters_to_table(table, [not_in_filter])["id"].to_pylist() == [2]
