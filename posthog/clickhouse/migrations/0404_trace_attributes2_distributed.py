from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.clickhouse.traces import TRACE_ATTRIBUTES2_DISTRIBUTED_TABLE_SQL

# A Distributed read table over trace_attributes2, the aggregating attribute index that the
# *_attributes2 materialized views already fill. Nothing reads it yet; the tracing reader moves to it
# in a separate change, so this migration only adds an empty table.
operations = [
    run_sql_with_exceptions(TRACE_ATTRIBUTES2_DISTRIBUTED_TABLE_SQL(), node_roles=[NodeRole.LOGS]),
]
