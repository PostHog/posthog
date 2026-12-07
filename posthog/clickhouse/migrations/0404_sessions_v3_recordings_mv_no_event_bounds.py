from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.raw_sessions.sessions_v3 import RAW_SESSION_TABLE_MV_RECORDINGS_UPDATE_SQL_V3
from posthog.run_mode import run_mode

# Replay rows stop moving a session's start and end. The recordings view wrote each replay batch's first timestamp
# into min_timestamp and max_timestamp, so a session's duration included the time the recorder kept running after
# the last event. The view now writes the two values that lose to every event under min() and max().
#
# Only rows written after this runs change. A replay row that is already stored keeps its timestamps.
#
# The view is not replicated, so the statement runs on every data node. The target and the column names do not
# change, so MODIFY QUERY is sufficient and the view keeps processing inserts. ClickHouse derives the view's own
# column types again from the new SELECT: min_timestamp and max_timestamp change from
# SimpleAggregateFunction(min, DateTime64(6, 'UTC')), the type of the replay column they copied, to
# DateTime64(6, 'UTC'). The target table stores both as before.
#
# Cloud is applied by hand by the ClickHouse team, as in 0364: the view is not part of the declared cloud schema
# and it does not exist in every environment, and ALTER fails on a view that does not exist.
operations = (
    []
    if run_mode().is_deployed_cloud
    else [
        run_sql_with_exceptions(
            RAW_SESSION_TABLE_MV_RECORDINGS_UPDATE_SQL_V3(),
            node_roles=[NodeRole.DATA],
            sharded=False,
            is_alter_on_replicated_table=False,
        ),
    ]
)
