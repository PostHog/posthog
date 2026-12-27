from typing import Any

from products.warehouse_sources.sources.sdk import format_datetime, from_epoch

_NANOSECONDS_PER_MILLISECOND = 1_000_000


def with_ci_event_timestamp(row: dict[str, Any]) -> dict[str, Any]:
    """Add a `timestamp` column to a flattened CI Visibility event row.

    CI events have no top-level timestamp. The event time is `attributes.start`, in epoch nanoseconds,
    and it is the time that `filter[from]` and the `timestamp` sort use. Every row gets the column,
    empty when `start` is missing, so the incremental cursor and the partition key always exist.
    """
    nested = row.get("attributes")
    start = nested.get("start") if isinstance(nested, dict) else None
    if isinstance(start, int | float) and not isinstance(start, bool):
        milliseconds = int(start) // _NANOSECONDS_PER_MILLISECOND
        row["timestamp"] = format_datetime(from_epoch(milliseconds, "ms"), "iso_z_millis")
    else:
        row["timestamp"] = None
    return row
