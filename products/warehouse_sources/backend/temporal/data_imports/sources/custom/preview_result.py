from typing import Any, NamedTuple


class PreviewResult(NamedTuple):
    """Outcome of a single-resource preview read. ``error`` is set only for a
    live fetch failure — structural problems raise instead."""

    rows: list[dict[str, Any]]
    row_count: int
    columns: list[dict[str, str]]
    error: str | None
