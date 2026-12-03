from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.raw_sessions.sessions_v2 import RAW_SESSION_TABLE_UPDATE_SQL
from posthog.run_mode import run_mode

# Cloud has no raw_sessions_mv. A separate view on the ingestion nodes writes raw_sessions there, and the
# ClickHouse team applies the same change to that view. Running this ALTER in cloud would fail on the missing view.
operations = (
    []
    if run_mode().is_deployed_cloud
    else [
        run_sql_with_exceptions(
            RAW_SESSION_TABLE_UPDATE_SQL(),
            node_roles=[NodeRole.DATA],
            sharded=False,
            is_alter_on_replicated_table=False,
        ),
    ]
)
