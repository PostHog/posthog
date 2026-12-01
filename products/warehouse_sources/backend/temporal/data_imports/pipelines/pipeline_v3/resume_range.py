"""Load a resumed attempt of a table-rebuild run by replacing a cursor range, not by merging.

A rebuild attempt reads an incremental table from the start, overwrites the table with its first
batch and appends the others (see `TableRebuildRun`). When that attempt stops, the next attempt of
the same workflow run resumes strictly above a value `v` (see `IncrementalHandoffCheckpoint`). The
earlier attempts queued every row up to `v`, and they can also have queued rows above `v`: the rows
that hold the newest value they saw. Those rows are the only overlap between the attempts.

Without this module, every batch of the resumed attempt is a merge on the primary key, which reads
the key column of each file in every partition the batch touches. With this module:

- The first batch of the resumed attempt writes with `overwrite` and the predicate `column > v`.
  One commit deletes the rows above `v` that earlier attempts loaded and adds the batch, and it
  carries the batch tag, so a redelivery after the commit skips it as it skips any loaded batch.
- The other batches of the attempt append.
- A batch of an earlier attempt that loads after the resumed attempt started drops its rows above
  `v` before it writes, because the resumed attempt brings them again.

The result is the same as the merge, as long as the cursor of a key does not change during the
run. The rebuild attempt itself already appends on that same condition.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Any, Literal

import pyarrow as pa
import pyarrow.compute as pc

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    attempt_of,
    update_sync_type_config_keys,
)

RESUME_RANGE_FLAG = "warehouse-resume-range-replace"
RESUME_RANGE_RUNS_KEY = "resume_range_runs"

CursorKind = Literal["integer", "date", "timestamp"]


class ResumeRangeViolationError(ValueError):
    """A batch of a resumed attempt holds a row that is not above the value the attempt resumed after."""


@frozen
class ResumeRange:
    """The cursor column of a resumed attempt and the value that it reads strictly above.

    `value` is kept in its JSON form (an int, or an ISO string for a date or a timestamp), so the
    queue metadata and the schema config hold it exactly as the loader reads it.
    """

    column: str
    kind: CursorKind
    value: int | str

    def to_dict(self) -> dict[str, Any]:
        return {"column": self.column, "kind": self.kind, "value": self.value}

    @classmethod
    def from_dict(cls, raw: object) -> ResumeRange | None:
        if not isinstance(raw, dict):
            return None
        column, kind, value = raw.get("column"), raw.get("kind"), raw.get("value")
        if not isinstance(column, str) or not column:
            return None
        if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return cls(column=column, kind="integer", value=value)
        if kind in ("date", "timestamp") and isinstance(value, str):
            return cls(column=column, kind=kind, value=value)
        return None

    def typed_value(self) -> int | dt.date | dt.datetime:
        if self.kind == "integer":
            return int(self.value)
        if self.kind == "date":
            return dt.date.fromisoformat(str(self.value))
        return dt.datetime.fromisoformat(str(self.value))

    def predicate(self, upper: ResumeRange | None = None) -> str:
        """The delta-rs SQL predicate that matches the rows strictly above the value.

        With `upper`, it matches only up to and including the value of `upper`. A later attempt that
        resumed after `upper` brings the rows above it, and it may have loaded them already.
        """
        column = '"' + self.column.replace('"', '""') + '"'
        predicate = f"{column} > {self._literal()}"
        if upper is None:
            return predicate
        if (upper.column, upper.kind) != (self.column, self.kind):
            raise ValueError("The resumed attempts of one run use different cursors")
        return f"{predicate} AND {column} <= {upper._literal()}"

    def _literal(self) -> str:
        value = self.typed_value()
        if isinstance(value, int):
            return str(value)
        # `typed_value` parses the value, so the ISO text it gives back holds no quote.
        return f"'{value.isoformat()}'"

    def rows_above(self, table: pa.Table) -> pa.ChunkedArray | pa.Array:
        """A mask that is true for each row whose cursor is strictly above the value. Null is false."""
        column = table[self.column]
        mask = pc.greater(column, pa.scalar(self._comparable_value(column.type), type=column.type))
        return mask.fill_null(False)

    def _comparable_value(self, arrow_type: pa.DataType) -> int | dt.date | dt.datetime:
        value = self.typed_value()
        if isinstance(value, dt.datetime) and pa.types.is_timestamp(arrow_type):
            # A column and a value of the same kind (both with or both without a time zone) is a
            # condition of `resume_range_for_batch`. Convert an aware value to the column's zone.
            if value.tzinfo is not None and arrow_type.tz is not None:
                return value.astimezone(dt.UTC)
        return value

    def check_batch(self, table: pa.Table) -> None:
        """Raise unless every row of `table` is strictly above the value.

        The source reads strictly above the value, so this never fails for a correct source. When it
        does, the append would add a copy of a row that an earlier attempt loaded, so stop instead.
        """
        if table.num_rows == 0:
            return
        if self.column not in table.column_names:
            raise ResumeRangeViolationError(f"The batch has no cursor column {self.column!r}")
        not_above = table.num_rows - pc.sum(self.rows_above(table)).as_py()
        if not_above:
            raise ResumeRangeViolationError(
                f"{not_above} rows of the batch are not above the value the attempt resumed after "
                f"({self.column} > {self.value})"
            )

    def drop_rows_above(self, table: pa.Table) -> pa.Table:
        """The rows of `table` that are not above the value. A table without the column is kept."""
        if table.num_rows == 0 or self.column not in table.column_names:
            return table
        return table.filter(pc.invert(self.rows_above(table)))


def _cursor_kind(arrow_type: pa.DataType, value: Any) -> CursorKind | None:
    """The kind of a cursor whose column has `arrow_type` and whose resume value is `value`.

    Only a column and a value whose comparison means the same in the source, in Arrow and in the
    delta-rs predicate qualify. Anything else keeps the merge.
    """
    if pa.types.is_integer(arrow_type):
        return "integer" if isinstance(value, int) and not isinstance(value, bool) else None
    if pa.types.is_date(arrow_type):
        return "date" if isinstance(value, dt.date) and not isinstance(value, dt.datetime) else None
    if pa.types.is_timestamp(arrow_type) and isinstance(value, dt.datetime):
        column_is_aware = arrow_type.tz is not None
        value_is_aware = value.tzinfo is not None
        return "timestamp" if column_is_aware == value_is_aware else None
    return None


def resume_range_for_batch(column: str, value: Any, table: pa.Table) -> ResumeRange | None:
    """The range of a resumed attempt, judged on its first batch, or None to keep the merge.

    The first batch must hold the cursor column, no null in it, and only rows above the value.
    """
    if value is None or column not in table.column_names:
        return None
    arrow_type = table.schema.field(column).type
    kind = _cursor_kind(arrow_type, value)
    if kind is None:
        return None
    if kind == "integer":
        encoded: int | str = int(value)
    elif kind == "timestamp" and value.tzinfo is not None:
        encoded = value.astimezone(dt.UTC).isoformat()
    else:
        encoded = value.isoformat()
    resume_range = ResumeRange(column=column, kind=kind, value=encoded)
    if table.num_rows == 0 or table[column].null_count:
        return None
    try:
        resume_range.check_batch(table)
    except (ResumeRangeViolationError, pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError):
        return None
    return resume_range


class ResumeRangeRuns:
    """The ranges of the resumed attempts of the current workflow run, from the schema's config.

    The loader reads them to drop, from a batch of an earlier attempt, the rows that a later attempt
    brings again.
    """

    def __init__(self, config: dict[str, Any] | None) -> None:
        raw = (config or {}).get(RESUME_RANGE_RUNS_KEY)
        self._ranges: dict[str, ResumeRange] = {}
        if isinstance(raw, dict):
            for run_uuid, entry in raw.items():
                resume_range = ResumeRange.from_dict(entry)
                if isinstance(run_uuid, str) and resume_range is not None:
                    self._ranges[run_uuid] = resume_range

    def floor_for(self, run_uuid: str) -> ResumeRange | None:
        """The lowest range of the attempts of the same workflow run that started after `run_uuid`.

        Rows of `run_uuid` above that value are brought again by the attempt that recorded it.
        """
        own = attempt_of(run_uuid)
        if own is None:
            return None
        workflow_run_id, attempt = own
        later = [
            resume_range
            for other_run, resume_range in self._ranges.items()
            if (other := attempt_of(other_run)) is not None and other[0] == workflow_run_id and other[1] > attempt
        ]
        return _lowest(later)

    @staticmethod
    def record(schema: ExternalDataSchema, run_uuid: str, resume_range: ResumeRange) -> None:
        """Record the range of `run_uuid`, and forget the ranges of every other workflow run."""
        own = attempt_of(run_uuid)
        workflow_run_id = own[0] if own is not None else None

        def _mutate(config: dict[str, Any]) -> None:
            current = config.get(RESUME_RANGE_RUNS_KEY)
            kept = {
                other_run: entry
                for other_run, entry in (current.items() if isinstance(current, dict) else ())
                if (other := attempt_of(other_run)) is not None and other[0] == workflow_run_id
            }
            kept[run_uuid] = resume_range.to_dict()
            config[RESUME_RANGE_RUNS_KEY] = kept

        persisted = update_sync_type_config_keys(schema.id, schema.team_id, mutate=_mutate)
        # The run saves this copy of the config again later, and that save must keep the record.
        schema.sync_type_config[RESUME_RANGE_RUNS_KEY] = persisted.get(RESUME_RANGE_RUNS_KEY)


def _lowest(ranges: Iterable[ResumeRange]) -> ResumeRange | None:
    lowest: ResumeRange | None = None
    for resume_range in ranges:
        if lowest is None:
            lowest = resume_range
            continue
        if (resume_range.column, resume_range.kind) != (lowest.column, lowest.kind):
            # One workflow run never changes its cursor without a reset, which starts a new run.
            raise ValueError("The resumed attempts of one run use different cursors")
        if resume_range.typed_value() < lowest.typed_value():  # type: ignore[operator]
            lowest = resume_range
    return lowest
