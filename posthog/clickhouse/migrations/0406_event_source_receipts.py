from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.event.source_receipts_sql import (
    EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL,
    EVENT_SOURCE_RECEIPTS_TABLE_SQL,
)

operations = [
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPTS_TABLE_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL(),
        node_roles=[NodeRole.DATA],
    ),
]
