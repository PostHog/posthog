from posthog.clickhouse.client.migration_tools import NodeRole, run_sql_with_exceptions

from products.session_replay.backend.sql.replay_metadata_purge import REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL

operations = [
    run_sql_with_exceptions(REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL(), node_roles=[NodeRole.DATA]),
]
