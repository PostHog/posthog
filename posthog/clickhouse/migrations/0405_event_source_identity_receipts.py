from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.event.source_receipts_sql import (
    EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL,
    EVENT_SOURCE_RECEIPTS_TABLE_SQL,
)
from posthog.run_mode import run_mode

_SOURCE_IDENTITY_COLUMNS_SQL = "ADD COLUMN IF NOT EXISTS source_id String, ADD COLUMN IF NOT EXISTS copy_id String"


def _add_source_identity_columns(table: str) -> str:
    # Use the default replication wait; alter_sync = 2 fails the migration when a replica is inactive.
    return f"ALTER TABLE {table} {_SOURCE_IDENTITY_COLUMNS_SQL}"


def _local_operations():
    return [
        run_sql_with_exceptions(
            _add_source_identity_columns("sharded_events_json"),
            node_roles=[NodeRole.DATA],
            sharded=True,
            is_alter_on_replicated_table=True,
        ),
    ]


# Distributed proxy columns are deferred until storage replicas have applied these columns.
operations = [
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPTS_TABLE_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    run_sql_with_exceptions(
        _add_source_identity_columns("sharded_events"),
        node_roles=[NodeRole.DATA],
        sharded=True,
        is_alter_on_replicated_table=True,
    ),
    *([] if run_mode().is_deployed_cloud else _local_operations()),
]
