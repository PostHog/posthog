import base64
from collections.abc import Collection

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.traces.trace_ids import otel_trace_id
from posthog.models import Team


def find_stored_trace_id(team: Team, trace_id: str) -> str | None:
    """The hex id of the trace when the team stores a span of it, in any time range."""
    hex_id = otel_trace_id(trace_id)
    if hex_id is None:
        return None
    # The same shape as the subquery in `TraceSpansQueryRunner._unbounded_trace_filter`: it reads only what
    # `projection_index_team_trace_id` holds, so no date bound is needed.
    query = parse_select(
        "SELECT _part, _part_offset FROM posthog.trace_spans WHERE trace_id = {trace_id} LIMIT 1",
        placeholders={"trace_id": ast.Constant(value=base64.b64encode(bytes.fromhex(hex_id)).decode())},
    )
    response = execute_hogql_query(
        query_type="TracingStoredTraceIdQuery", query=query, team=team, workload=Workload.LOGS
    )
    return hex_id if response.results else None


def find_stored_trace_ids(team: Team, trace_ids: Collection[str]) -> frozenset[str]:
    """The hex ids, among the given trace ids, of the traces the team stores a span of, in any time range."""
    hex_ids = {hex_id for hex_id in map(otel_trace_id, trace_ids) if hex_id is not None}
    if not hex_ids:
        return frozenset()
    # Selecting only `trace_id`, with no date bound, lets ClickHouse answer from `projection_index_team_trace_id`.
    # A column the projection does not hold, a timestamp bound included, makes it fall back to a bloom filter
    # scan of every part. HogQL applies a default row cap to a query without a LIMIT, so the explicit LIMIT, equal
    # to the number of ids, keeps a batch of any size from being truncated.
    query = parse_select(
        "SELECT DISTINCT trace_id FROM posthog.trace_spans WHERE trace_id IN {trace_ids} LIMIT {limit}",
        placeholders={
            "trace_ids": ast.Tuple(
                exprs=[ast.Constant(value=base64.b64encode(bytes.fromhex(hex_id)).decode()) for hex_id in hex_ids]
            ),
            "limit": ast.Constant(value=len(hex_ids)),
        },
    )
    response = execute_hogql_query(
        query_type="TracingStoredTraceIdsQuery", query=query, team=team, workload=Workload.LOGS
    )
    return frozenset(base64.b64decode(stored_id).hex() for (stored_id,) in response.results)
