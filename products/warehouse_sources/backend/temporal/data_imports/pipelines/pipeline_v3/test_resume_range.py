import datetime as dt
import tempfile
from typing import Any

import pytest
from unittest.mock import patch

import pyarrow as pa
from deltalake import DeltaTable, write_deltalake
from parameterized import parameterized

from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.resume_range import (
    RESUME_RANGE_RUNS_KEY,
    ResumeRange,
    ResumeRangeRuns,
    ResumeRangeViolationError,
    resume_range_for_batch,
)

_RESUME_RANGE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.resume_range"
_UTC = dt.UTC
_PLUS_2 = dt.timezone(dt.timedelta(hours=2))


def _table(values: list[Any], arrow_type: pa.DataType) -> pa.Table:
    return pa.table({"id": list(range(len(values))), "n": pa.array(values, arrow_type)})


class TestResumeRangeForBatch:
    @parameterized.expand(
        [
            ("integer", [11, 12], pa.int64(), 10, ResumeRange(column="n", kind="integer", value=10)),
            ("unsigned_integer", [11], pa.uint32(), 10, ResumeRange(column="n", kind="integer", value=10)),
            (
                "date",
                [dt.date(2024, 1, 2)],
                pa.date32(),
                dt.date(2024, 1, 1),
                ResumeRange(column="n", kind="date", value="2024-01-01"),
            ),
            (
                "aware_timestamp_in_another_zone",
                [dt.datetime(2024, 1, 1, 12, tzinfo=_UTC)],
                pa.timestamp("us", tz="UTC"),
                dt.datetime(2024, 1, 1, 13, tzinfo=_PLUS_2),
                ResumeRange(column="n", kind="timestamp", value="2024-01-01T11:00:00+00:00"),
            ),
            (
                "naive_timestamp",
                [dt.datetime(2024, 1, 1, 12)],
                pa.timestamp("us"),
                dt.datetime(2024, 1, 1, 11),
                ResumeRange(column="n", kind="timestamp", value="2024-01-01T11:00:00"),
            ),
            ("bool_value", [11], pa.int64(), True, None),
            ("float_column", [1.5], pa.float64(), 1, None),
            ("text_column", ["b"], pa.string(), "a", None),
            ("datetime_value_for_date_column", [dt.date(2024, 1, 2)], pa.date32(), dt.datetime(2024, 1, 1), None),
            (
                "naive_value_for_aware_column",
                [dt.datetime(2024, 1, 2, tzinfo=_UTC)],
                pa.timestamp("us", tz="UTC"),
                dt.datetime(2024, 1, 1),
                None,
            ),
            (
                "aware_value_for_naive_column",
                [dt.datetime(2024, 1, 2)],
                pa.timestamp("us"),
                dt.datetime(2024, 1, 1, tzinfo=_UTC),
                None,
            ),
            ("epoch_value_for_timestamp_column", [dt.datetime(2024, 1, 2)], pa.timestamp("us"), 1_704_067_200, None),
            ("a_row_at_the_value", [10, 11], pa.int64(), 10, None),
            ("a_row_below_the_value", [9, 11], pa.int64(), 10, None),
            ("a_null_cursor", [None, 11], pa.int64(), 10, None),
            ("no_rows", [], pa.int64(), 10, None),
            ("no_value", [11], pa.int64(), None, None),
        ]
    )
    def test_only_a_batch_whose_cursor_compares_the_same_everywhere_qualifies(
        self, _name: str, values: list[Any], arrow_type: pa.DataType, value: Any, expected: ResumeRange | None
    ) -> None:
        assert resume_range_for_batch("n", value, _table(values, arrow_type)) == expected

    def test_a_batch_without_the_cursor_column_keeps_the_merge(self) -> None:
        assert resume_range_for_batch("n", 10, pa.table({"id": [1]})) is None


class TestResumeRangeRoundTrip:
    @parameterized.expand(
        [
            (
                "integer",
                {"column": "n", "kind": "integer", "value": 10},
                ResumeRange(column="n", kind="integer", value=10),
            ),
            (
                "date",
                {"column": "n", "kind": "date", "value": "2024-01-01"},
                ResumeRange(column="n", kind="date", value="2024-01-01"),
            ),
            ("bool_integer", {"column": "n", "kind": "integer", "value": True}, None),
            ("text_integer", {"column": "n", "kind": "integer", "value": "10"}, None),
            ("numeric_date", {"column": "n", "kind": "date", "value": 10}, None),
            ("unknown_kind", {"column": "n", "kind": "numeric", "value": 1}, None),
            ("no_column", {"column": "", "kind": "integer", "value": 1}, None),
            ("not_a_dict", ["n", "integer", 1], None),
        ]
    )
    def test_from_dict_reads_only_a_well_formed_range(self, _name: str, raw: Any, expected: ResumeRange | None) -> None:
        assert ResumeRange.from_dict(raw) == expected
        if expected is not None:
            assert ResumeRange.from_dict(expected.to_dict()) == expected


class TestRowsAbove:
    @parameterized.expand(
        [
            (
                "integer",
                ResumeRange(column="n", kind="integer", value=10),
                [9, 10, 11, None],
                pa.int64(),
                [9, 10, None],
            ),
            (
                "aware_timestamp",
                ResumeRange(column="n", kind="timestamp", value="2024-01-01T11:00:00+00:00"),
                [dt.datetime(2024, 1, 1, h, tzinfo=_UTC) for h in (10, 11, 12)],
                pa.timestamp("us", tz="Europe/Berlin"),
                [dt.datetime(2024, 1, 1, h, tzinfo=_UTC) for h in (10, 11)],
            ),
            (
                "date",
                ResumeRange(column="n", kind="date", value="2024-01-02"),
                [dt.date(2024, 1, d) for d in (1, 2, 3)],
                pa.date32(),
                [dt.date(2024, 1, d) for d in (1, 2)],
            ),
        ]
    )
    def test_drop_rows_above_keeps_the_rows_at_or_below_the_value_and_nulls(
        self, _name: str, resume_range: ResumeRange, values: list[Any], arrow_type: pa.DataType, kept: list[Any]
    ) -> None:
        assert resume_range.drop_rows_above(_table(values, arrow_type)).column("n").to_pylist() == kept

    @parameterized.expand(
        [
            ("all_above", [11, 12], None),
            ("one_at_the_value", [10, 12], ResumeRangeViolationError),
            ("a_null", [None, 12], ResumeRangeViolationError),
        ]
    )
    def test_check_batch_refuses_a_row_that_is_not_above_the_value(
        self, _name: str, values: list[Any], error: type[Exception] | None
    ) -> None:
        resume_range = ResumeRange(column="n", kind="integer", value=10)
        table = _table(values, pa.int64())
        if error is None:
            resume_range.check_batch(table)
        else:
            with pytest.raises(error):
                resume_range.check_batch(table)

    def test_check_batch_refuses_a_batch_without_the_cursor_column(self) -> None:
        with pytest.raises(ResumeRangeViolationError):
            ResumeRange(column="n", kind="integer", value=10).check_batch(pa.table({"id": [1]}))


_INTEGERS = (pa.int64(), [1, 2, 3, 4, 5])
_DATES = (pa.date32(), [dt.date(2024, 1, d) for d in range(1, 6)])
_AWARE = (pa.timestamp("us", tz="UTC"), [dt.datetime(2024, 1, 1, h, tzinfo=_UTC) for h in range(1, 6)])
_NAIVE = (pa.timestamp("us"), [dt.datetime(2024, 1, 1, h) for h in range(1, 6)])


class TestPredicateAgainstDelta:
    # Rows 1..5 hold the values in ascending order. The resumed attempt reads above row `after`,
    # and a later attempt, when there is one, above row `later`.
    @parameterized.expand(
        [
            ("integer", *_INTEGERS, 2, None),
            ("integer_bounded_by_a_later_attempt", *_INTEGERS, 2, 4),
            ("date", *_DATES, 2, None),
            ("aware_timestamp", *_AWARE, 2, 4),
            ("naive_timestamp", *_NAIVE, 2, 4),
        ]
    )
    def test_the_overwrite_replaces_exactly_the_rows_of_the_range(
        self, _name: str, arrow_type: pa.DataType, values: list[Any], after: int, later: int | None
    ) -> None:
        table = pa.table({"id": [1, 2, 3, 4, 5], "n": pa.array(values, arrow_type), "v": ["old"] * 5})
        resume_range = resume_range_for_batch("n", values[after - 1], table.slice(after))
        upper = None if later is None else resume_range_for_batch("n", values[later - 1], table.slice(later))
        assert resume_range is not None and (later is None or upper is not None)
        rows = table.slice(after)
        if upper is not None:
            rows = upper.drop_rows_above(rows)
        rows = rows.set_column(2, "v", pa.array(["new"] * rows.num_rows))

        with tempfile.TemporaryDirectory() as tmp:
            write_deltalake(tmp, table)
            write_deltalake(DeltaTable(tmp), rows, mode="overwrite", predicate=resume_range.predicate(upper=upper))
            loaded = DeltaTable(tmp).to_pyarrow_table().sort_by("id").to_pydict()

        replaced = list(range(after + 1, (later if later is not None else 5) + 1))
        assert loaded["id"] == [1, 2, 3, 4, 5]
        assert [row_id for row_id, v in zip(loaded["id"], loaded["v"]) if v == "new"] == replaced

    def test_a_bound_of_another_cursor_is_refused(self) -> None:
        with pytest.raises(ValueError):
            ResumeRange(column="n", kind="integer", value=1).predicate(
                upper=ResumeRange(column="m", kind="integer", value=2)
            )

    def test_a_quoted_column_name_stays_one_identifier(self) -> None:
        assert ResumeRange(column='we"ird', kind="integer", value=1).predicate() == '"we""ird" > 1'


class TestResumeRangeRuns:
    @parameterized.expand(
        [
            ("no_ranges", {}, "wf-a1", None),
            ("a_later_attempt", {"wf-a2": 10}, "wf-a1", 10),
            ("the_lowest_of_several_later_attempts", {"wf-a2": 10, "wf-a3": 7, "wf-a4": 20}, "wf-a1", 7),
            ("only_later_attempts_count", {"wf-a2": 10, "wf-a3": 20}, "wf-a2", 20),
            ("an_earlier_attempt_does_not_count", {"wf-a1": 10}, "wf-a2", None),
            ("its_own_range_does_not_count", {"wf-a2": 10}, "wf-a2", None),
            ("another_workflow_run_does_not_count", {"other-a2": 10}, "wf-a1", None),
            ("a_run_id_without_an_attempt", {"wf-a2": 10}, "not-an-attempt", None),
            ("double_digit_attempts_order_by_number", {"wf-a10": 5, "wf-a9": 8}, "wf-a9", 5),
        ]
    )
    def test_floor_for_is_the_lowest_range_of_a_later_attempt_of_the_same_run(
        self, _name: str, ranges: dict[str, int], run_uuid: str, expected: int | None
    ) -> None:
        config = {
            RESUME_RANGE_RUNS_KEY: {
                run: ResumeRange(column="n", kind="integer", value=value).to_dict() for run, value in ranges.items()
            }
        }

        floor = ResumeRangeRuns(config).floor_for(run_uuid)

        assert (floor.value if floor is not None else None) == expected

    def test_floor_for_refuses_ranges_of_different_cursors(self) -> None:
        config = {
            RESUME_RANGE_RUNS_KEY: {
                "wf-a2": ResumeRange(column="n", kind="integer", value=1).to_dict(),
                "wf-a3": ResumeRange(column="m", kind="integer", value=2).to_dict(),
            }
        }
        with pytest.raises(ValueError):
            ResumeRangeRuns(config).floor_for("wf-a1")

    def test_record_keeps_the_ranges_of_its_run_and_forgets_the_others(self) -> None:
        schema = ExternalDataSchema(
            name="orders",
            team_id=1,
            sync_type_config={
                RESUME_RANGE_RUNS_KEY: {
                    "old-a2": ResumeRange(column="n", kind="integer", value=1).to_dict(),
                    "wf-a2": ResumeRange(column="n", kind="integer", value=5).to_dict(),
                },
                "other": "kept",
            },
        )
        stored = dict(schema.sync_type_config)

        def update_config(_schema_id: Any, _team_id: Any, *, mutate: Any, **_kwargs: Any) -> dict[str, Any]:
            mutate(stored)
            return stored

        with patch(f"{_RESUME_RANGE}.update_sync_type_config_keys", side_effect=update_config):
            ResumeRangeRuns.record(schema, "wf-a3", ResumeRange(column="n", kind="integer", value=9))

        expected = {
            "wf-a2": {"column": "n", "kind": "integer", "value": 5},
            "wf-a3": ResumeRange(column="n", kind="integer", value=9).to_dict(),
        }
        assert stored[RESUME_RANGE_RUNS_KEY] == expected
        assert stored["other"] == "kept"
        assert schema.sync_type_config[RESUME_RANGE_RUNS_KEY] == expected
