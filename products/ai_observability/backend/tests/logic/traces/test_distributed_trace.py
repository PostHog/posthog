from datetime import datetime, timedelta

from parameterized import parameterized

from products.ai_observability.backend.facade.contracts import MAX_DISTRIBUTED_TRACE_CANDIDATES
from products.ai_observability.backend.logic.traces.distributed_trace import (
    DistributedTraceLinks,
    StepLink,
    TraceLink,
    distributed_trace_candidates,
    distributed_trace_links,
)
from products.ai_observability.backend.logic.traces.trace_queries import DistributedIdRow

from .rows import T0

AI_HEX = "4bf92f3577b34da6a3ce929d0e0e4736"
AI_UUID = "4bf92f35-77b3-4da6-a3ce-929d0e0e4736"
R = "11111111111111111111111111111111"
S1 = "22222222222222222222222222222222"
S2 = "33333333333333333333333333333333"
S3 = "44444444444444444444444444444444"
SPAN = "00f067aa0ba902b7"


def _row(
    uuid: str,
    trace_id: str | None,
    span_id: str | None = None,
    event: str = "$ai_span",
    timestamp: datetime = T0,
) -> DistributedIdRow:
    return DistributedIdRow(uuid=uuid, event=event, timestamp=timestamp, otel_trace_id=trace_id, otel_span_id=span_id)


def test_candidates_put_the_ai_trace_id_first_then_the_trace_event_then_steps_by_time():
    rows = [
        _row("s2", S2, timestamp=T0 + timedelta(seconds=2)),
        _row("s1", S1, timestamp=T0 + timedelta(seconds=1)),
        _row("s1-again", S1, timestamp=T0 + timedelta(seconds=3)),
        _row("trace", R, event="$ai_trace"),
    ]

    assert distributed_trace_candidates(AI_UUID, rows) == (AI_HEX, R, S1, S2)


@parameterized.expand(
    [
        ("all zeros", "0" * 32),
        ("not hex", "z" * 32),
        ("too short", "a" * 16),
        ("missing", None),
    ]
)
def test_candidates_drop_ids_that_are_not_otel_trace_ids(_name, trace_id):
    assert distributed_trace_candidates("trace-1", [_row("s1", trace_id)]) == ()


def test_candidates_stop_at_the_cap():
    rows = [
        _row(f"s{i}", f"{i:032x}", timestamp=T0 + timedelta(seconds=i))
        for i in range(1, MAX_DISTRIBUTED_TRACE_CANDIDATES + 2)
    ]

    assert len(distributed_trace_candidates("trace-1", rows)) == MAX_DISTRIBUTED_TRACE_CANDIDATES


def _links(rows: list[DistributedIdRow], stored: frozenset[str]) -> DistributedTraceLinks:
    return distributed_trace_links(rows, distributed_trace_candidates("trace-1", rows), stored)


def test_the_header_links_the_first_stored_candidate():
    rows = [_row("s1", S1, timestamp=T0 + timedelta(seconds=1)), _row("s2", S2, timestamp=T0 + timedelta(seconds=2))]

    assert _links(rows, frozenset({S2})).trace == TraceLink(trace_id=S2)


def test_steps_follow_time_order_not_candidate_order():
    rows = [
        _row("trace", R, event="$ai_trace"),
        _row("s2", R, timestamp=T0 + timedelta(seconds=2)),
        _row("s1", S1, timestamp=T0 + timedelta(seconds=1)),
    ]

    assert [step.node_id for step in _links(rows, frozenset({R, S1})).steps] == ["s1", "s2"]


def test_a_step_past_the_cap_gets_no_link_even_when_stored():
    past_the_cap = MAX_DISTRIBUTED_TRACE_CANDIDATES + 1
    rows = [_row(f"s{i}", f"{i:032x}", timestamp=T0 + timedelta(seconds=i)) for i in range(1, past_the_cap + 1)]

    links = _links(rows, frozenset({f"{past_the_cap:032x}"}))

    assert links == DistributedTraceLinks(trace=None, steps=())


def test_steps_link_only_to_stored_traces_with_valid_span_ids():
    rows = [
        _row("s1", S1, "00F067AA0BA902B7"),
        _row("s2", S2, "0" * 16),
        _row("s3", S3, SPAN),
    ]

    assert _links(rows, frozenset({S1, S2})).steps == (
        StepLink(node_id="s1", trace_id=S1, span_id=SPAN),
        StepLink(node_id="s2", trace_id=S2, span_id=None),
    )


@parameterized.expand([("too short", "abc"), ("not hex", "g" * 16)])
def test_steps_drop_malformed_span_ids(_name, span_id):
    links = _links([_row("s1", S1, span_id)], frozenset({S1}))

    assert links.steps == (StepLink(node_id="s1", trace_id=S1, span_id=None),)


def test_trace_events_never_become_steps():
    links = _links([_row("trace", R, event="$ai_trace")], frozenset({R}))

    assert links == DistributedTraceLinks(trace=TraceLink(trace_id=R), steps=())


def test_no_links_without_stored_traces():
    assert _links([_row("s1", S1)], frozenset()) == DistributedTraceLinks(trace=None, steps=())
