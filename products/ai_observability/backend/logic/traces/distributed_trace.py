import re
from collections.abc import (
    Sequence,
    Set as AbstractSet,
)

from posthog.clickhouse.traces.trace_ids import otel_trace_id
from posthog.dataclasses import frozen

from products.ai_observability.backend.facade.contracts import MAX_DISTRIBUTED_TRACE_CANDIDATES
from products.ai_observability.backend.logic.traces.trace_queries import DistributedIdRow

_TRACE_EVENT = "$ai_trace"
_SPAN_ID = re.compile(r"[0-9a-f]{16}")


@frozen
class TraceLink:
    trace_id: str


@frozen
class StepLink:
    node_id: str
    trace_id: str
    span_id: str | None


@frozen
class DistributedTraceLinks:
    trace: TraceLink | None
    steps: tuple[StepLink, ...]


def _by_time(rows: Sequence[DistributedIdRow]) -> list[DistributedIdRow]:
    return sorted(rows, key=lambda row: (row.timestamp, row.uuid))


def _span_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    span_id = raw.lower()
    return span_id if _SPAN_ID.fullmatch(span_id) and span_id != "0" * 16 else None


def distributed_trace_candidates(trace_id: str, rows: Sequence[DistributedIdRow]) -> tuple[str, ...]:
    trace_events = [row for row in rows if row.event == _TRACE_EVENT]
    other_events = [row for row in rows if row.event != _TRACE_EVENT]
    # The AI trace's own id goes first because OTel-ingested and LLM gateway AI traces share their id with the
    # distributed trace.
    raw_ids = [trace_id, *(row.otel_trace_id for row in (*_by_time(trace_events), *_by_time(other_events)))]
    normalized = (otel_trace_id(raw) for raw in raw_ids if raw is not None)
    return tuple(dict.fromkeys(id_ for id_ in normalized if id_ is not None))[:MAX_DISTRIBUTED_TRACE_CANDIDATES]


def distributed_trace_links(
    rows: Sequence[DistributedIdRow], candidates: Sequence[str], stored: AbstractSet[str]
) -> DistributedTraceLinks:
    linkable = frozenset(candidates) & stored
    header = next((candidate for candidate in candidates if candidate in linkable), None)
    steps: list[StepLink] = []
    for row in _by_time(rows):
        if row.event == _TRACE_EVENT or row.otel_trace_id is None:
            continue
        trace_id = otel_trace_id(row.otel_trace_id)
        if trace_id is not None and trace_id in linkable:
            steps.append(StepLink(node_id=row.uuid, trace_id=trace_id, span_id=_span_id(row.otel_span_id)))
    return DistributedTraceLinks(trace=TraceLink(trace_id=header) if header else None, steps=tuple(steps))
