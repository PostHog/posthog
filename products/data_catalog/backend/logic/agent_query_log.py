"""Read the SQL that agents ran over MCP from the team's own query log.

The query log is regional, so this source works in every region and needs no telemetry project. One MCP
session id, or one MCP conversation id when the client sends no session id, counts as one agent session.
"""

import re
from collections.abc import Iterable, Sequence
from datetime import datetime

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.event_usage import MAX_HEADER_VALUE_LENGTH, EventSource, sanitize_header_value
from posthog.models import Team, User
from posthog.models.oauth import OAuthApplication
from posthog.temporal.oauth import SIGNALS_OAUTH_APP_CLIENT_IDS

from .usage_adjusted import AgentQuery
from .usage_proposed_metrics import query_log_team_ids

# The request middleware tags `source` before DRF authentication, so every request that the MCP server
# proxies carries plain `mcp`, scouts included. The product tag is not a match for this: a product fallback
# runs first and tags most MCP SQL over `events` as product analytics.
#
# These rows stay out:
# - A failed query, because it has no QueryFinish row.
# - A query with no person, and a query in an impersonated session.
# - A scout run. The MCP server sends the name of the OAuth application that minted the token, and every
#   scout token comes from the Signals application, so its names mark scout traffic.
# - A scout experiment run, which suppresses its analytics, so the MCP telemetry never held it either.
# - A query text longer than the length limit below.
# A metadata search stays in, because the measure folder drops it.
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

# The session id comes first, as in the request middleware. A newer MCP client sends no session id, so its
# conversation id groups the session. A client that sends neither gets one session for each query, because
# no other key in the query log groups the queries of one agent session.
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
# A query text longer than this is almost always generated SQL, such as a long list of literals. It stays out of
# the read, so the measures that it computes lose those agent runs. The limit counts bytes, as ClickHouse does.
_MAX_SQL_BYTES = 64 * 1024
# The row cap alone allows a result of many gigabytes, because each row holds a whole query text. ClickHouse
# stops a larger result and the read fails, as it does at the row cap, so this bounds the worker's memory.
_MAX_RESULT_BYTES = 256 * 1024 * 1024
# The team activity of the proposed metrics flow fails after 30 minutes without a heartbeat, and it sends no
# heartbeat during this read. So the server stops the query first, and the socket timeout stops a read from a
# server that stopped answering. Both stay well below that heartbeat timeout.
_READ_SECONDS = 15 * 60
_SOCKET_SECONDS = _READ_SECONDS + 60


class AgentQueriesTruncated(Exception):
    """The window holds more agent rows than the cap, so a partial read would undercount measures without a sign."""


@frozen
class AgentRun:
    """One SQL text that an agent ran in one session, and how many times it ran there."""

    query: AgentQuery
    runs: int


# A query log row keeps the application name of the moment it ran, and the query tags hold no client id. So after
# a rename of a Signals application, the rows in the window still carry its earlier name. Add each earlier name
# here when an application is renamed, and keep it until the scan window has passed the rename.
EARLIER_SCOUT_CLIENT_NAMES: frozenset[str] = frozenset()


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

    The present names come from the database at run time. The database keeps only the present name, and the query
    tags hold no client id, so the earlier names come from ``EARLIER_SCOUT_CLIENT_NAMES``.
    """
    names = OAuthApplication.objects.filter(client_id__in=SIGNALS_OAUTH_APP_CLIENT_IDS).values_list("name", flat=True)
    return frozenset(logged for name in (*names, *EARLIER_SCOUT_CLIENT_NAMES) if (logged := _logged_client_name(name)))


def fetch_agent_runs(
    *,
    team: Team,
    window_start: datetime,
    window_end: datetime,
    excluded_client_names: Iterable[str],
    team_ids: Sequence[int] | None = None,
) -> list[AgentRun]:
    """The agent runs of the window. ``team_ids`` defaults to the team, and a project passes its environments too."""
    scoped_team_ids = query_log_team_ids(team, team_ids)
    with tags_context(product=Product.DATA_CATALOG, feature=Feature.ENRICHMENT, team_id=team.id):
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
            },
            team_id=team.id,
            workload=Workload.OFFLINE,
            send_receive_timeout=_SOCKET_SECONDS,
        )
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
