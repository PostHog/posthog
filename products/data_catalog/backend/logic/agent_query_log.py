"""Read the SQL that agents ran over MCP from the team's own query log.

The query log is regional, so this source works in every region and needs no telemetry project.

The read keeps each finished query with SQL text that a person ran through the MCP server. It selects on the
`source` tag, because the request middleware tags `source` before authentication, so every request that the MCP
server proxies carries plain `mcp`. The product tag cannot select these rows, because a product fallback tags
most MCP SQL over `events` as product analytics.

The read leaves out a query with no person, a query in an impersonated session, a scout run, a scout experiment
run and a query text above the length limit. A scout run carries the name of the Signals OAuth application that
minted its token. A scout experiment run suppresses its analytics, so the MCP telemetry never held it either. A
metadata search stays in, because the measure folder drops it.

One MCP session id counts as one agent session. A client that sends no session id groups its session by its
conversation id, as in the request middleware. A client that sends neither gets one session for each query,
because no other key in the query log groups the queries of one agent session.
"""

import re
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.errors import InternalCHQueryError
from posthog.event_usage import MAX_HEADER_VALUE_LENGTH, EventSource, sanitize_header_value
from posthog.models import Team, User
from posthog.models.oauth import OAuthApplication
from posthog.temporal.oauth import SIGNALS_OAUTH_APP_CLIENT_IDS

from .usage_adjusted import AgentQuery
from .usage_proposed_metrics import query_log_team_ids

AGENT_QUERY_FILTER = """
    team_id IN %(team_ids)s
    AND event_time >= %(window_start)s
    AND event_time < %(window_end)s
    AND type = 'QueryFinish'
    AND lc_query__query != ''
    AND length(lc_query__query) <= %(max_sql_bytes)s
    AND lc_user_id != 0
    AND JSONExtractString(log_comment, 'source') = %(mcp_source)s
    AND NOT lc_is_impersonated
    AND NOT has(%(scout_client_names)s, JSONExtractString(log_comment, 'mcp_oauth_client_name'))
    AND NOT JSONExtractBool(log_comment, 'is_scout_experiment')
"""

_AGENT_SQL = f"""
SELECT
    multiIf(
        JSONExtractString(log_comment, 'mcp_session_id') != '',
        JSONExtractString(log_comment, 'mcp_session_id'),
        JSONExtractString(log_comment, 'mcp_conversation_id') != '',
        JSONExtractString(log_comment, 'mcp_conversation_id'),
        concat('query-', query_id)
    ) AS session_key,
    lc_user_id,
    lc_query__query,
    min(event_time) AS first_run,
    count() AS runs
FROM query_log_archive
WHERE {AGENT_QUERY_FILTER}
GROUP BY session_key, lc_user_id, lc_query__query
LIMIT %(row_limit)s
"""

# One row is one SQL text in one session, so this cap bounds the rows of the read, not the runs.
MAX_AGENT_ROWS = 200_000
# A longer text is almost always generated SQL, such as a long list of literals, and its measures lose those runs.
_MAX_SQL_BYTES = 64 * 1024
# Each row holds a whole query text, so the row cap alone allows a result of many gigabytes.
_MAX_RESULT_BYTES = 256 * 1024 * 1024
# The GROUP BY keys hold whole query texts, so the aggregation needs its own memory cap. It spills to disk at half.
_READ_MEMORY_BYTES = 4 * 1024 * 1024 * 1024
# The archive keeps `log_comment`, which holds the `source` tag, for one month (`_V3_TTL_1_MONTH` in
# posthog/clickhouse/query_log_archive.py), and the shortest month has 28 days. Past that, the filter drops every agent
# row, while the human read keeps its rows, because the `lc_*` columns stay longer.
MAX_AGENT_WINDOW = timedelta(days=28)
# The team activity fails after 30 minutes with no heartbeat and sends none during this read. So the server stops
# the query first, and the socket timeout ends a read from a server that stopped answering.
_READ_SECONDS = 15 * 60
_SOCKET_SECONDS = _READ_SECONDS + 60


class AgentQueriesTruncated(Exception):
    """The window holds more agent rows or bytes than the cap, so a partial read would undercount measures without a
    sign."""


class AgentWindowTooLong(ValueError):
    """The window is longer than the archive keeps the agent tags, so the read would count agents for part of it."""


@frozen
class AgentRun:
    """One SQL text that an agent ran in one session, and how many times it ran there."""

    query: AgentQuery
    runs: int


_NOT_LATIN_1 = re.compile(r"[\x00-\x1f\x7f]|[^\x00-\xff]")


def _logged_client_name(name: str) -> str | None:
    """The application name as the query log holds it, or None when the MCP server sends no name.

    The MCP server cleans the name before it sends the header (`sanitizeHeaderValue` in services/mcp/src/lib/utils.ts):
    it removes control characters and each character above U+00FF, trims, and cuts the value to the length limit.
    The request middleware then cleans the header again with `sanitize_header_value`.
    """
    # After the removal, the only characters that JavaScript's trim removes are the space and U+00A0.
    sent = _NOT_LATIN_1.sub("", name).strip(" \u00a0")[:MAX_HEADER_VALUE_LENGTH]
    return sanitize_header_value(sent)


def scout_client_names() -> frozenset[str]:
    """The names that the MCP server sends for the Signals OAuth applications of this region, in their logged form.

    The names come from the database at run time. The database keeps only the present name, and the query tags hold
    no client id. So after a rename of a Signals application, the read counts the earlier rows of that application
    as agent runs until the scan window passes the rename.
    """
    names = OAuthApplication.objects.filter(client_id__in=SIGNALS_OAUTH_APP_CLIENT_IDS).values_list("name", flat=True)
    return frozenset(logged for name in names if (logged := _logged_client_name(name)))


def fetch_agent_runs(
    *,
    team: Team,
    window_start: datetime,
    window_end: datetime,
    excluded_client_names: Iterable[str],
    team_ids: Sequence[int] | None = None,
) -> list[AgentRun]:
    """The agent runs of the window. ``team_ids`` defaults to the team, and a project passes its environments too."""
    if window_end - window_start > MAX_AGENT_WINDOW:
        raise AgentWindowTooLong(f"The agent read covers at most {MAX_AGENT_WINDOW.days} days.")
    scoped_team_ids = query_log_team_ids(team, team_ids)
    with tags_context(product=Product.DATA_CATALOG, feature=Feature.ENRICHMENT, team_id=team.id):
        try:
            rows = sync_execute(
                _AGENT_SQL,
                {
                    "team_ids": scoped_team_ids,
                    "window_start": window_start,
                    "window_end": window_end,
                    "mcp_source": EventSource.MCP.value,
                    "scout_client_names": sorted(excluded_client_names),
                    "row_limit": MAX_AGENT_ROWS + 1,
                    "max_sql_bytes": _MAX_SQL_BYTES,
                },
                settings={
                    "max_execution_time": _READ_SECONDS,
                    "max_result_bytes": _MAX_RESULT_BYTES,
                    "result_overflow_mode": "throw",
                    "max_memory_usage": _READ_MEMORY_BYTES,
                    "max_bytes_before_external_group_by": _READ_MEMORY_BYTES // 2,
                },
                team_id=team.id,
                workload=Workload.OFFLINE,
                send_receive_timeout=_SOCKET_SECONDS,
            )
        except InternalCHQueryError as error:
            if error.code_name != "too_many_rows_or_bytes":
                raise
            raise AgentQueriesTruncated(f"The agent queries fill more than {_MAX_RESULT_BYTES} bytes.") from error
    if len(rows) > MAX_AGENT_ROWS:
        raise AgentQueriesTruncated(f"The agent queries fill more than {MAX_AGENT_ROWS} rows.")
    # The human shapes name people by distinct id, so a person who also works through an agent counts once.
    distinct_ids = dict(
        User.objects.filter(id__in={user_id for _, user_id, *_ in rows}).values_list("id", "distinct_id")
    )
    return [
        AgentRun(
            query=AgentQuery(
                occurred_at=first_run,
                trace_id=session_key,
                distinct_id=distinct_ids[user_id],
                intent="",
                sql=sql,
                is_scout=False,
            ),
            runs=runs,
        )
        for session_key, user_id, sql, first_run, runs in rows
        if distinct_ids.get(user_id)
    ]
