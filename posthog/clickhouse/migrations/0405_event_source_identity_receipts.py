from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.event.source_receipts_sql import (
    EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL,
    EVENT_SOURCE_RECEIPTS_TABLE_SQL,
)
from posthog.run_mode import RunMode, run_mode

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
        run_sql_with_exceptions(
            _add_source_identity_columns("events_json"),
            node_roles=[NodeRole.DATA],
            sharded=False,
            is_alter_on_replicated_table=False,
        ),
        run_sql_with_exceptions(
            _add_source_identity_columns("writable_events_json"),
            node_roles=[NodeRole.DATA, NodeRole.INGESTION_EVENTS],
            sharded=False,
            is_alter_on_replicated_table=False,
        ),
    ]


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
    run_sql_with_exceptions(
        _add_source_identity_columns("events"),
        node_roles=[NodeRole.DATA],
        sharded=False,
        is_alter_on_replicated_table=False,
    ),
    run_sql_with_exceptions(
        _add_source_identity_columns("events"),
        node_roles=[NodeRole.AUX],
        sharded=False,
        is_alter_on_replicated_table=False,
    ),
    *(
        [
            run_sql_with_exceptions(
                _add_source_identity_columns("events"),
                node_roles=[NodeRole.SESSIONS],
                sharded=False,
                is_alter_on_replicated_table=False,
            )
        ]
        if run_mode().is_deployed_cloud
        else []
    ),
    *(
        [
            run_sql_with_exceptions(
                _add_source_identity_columns("writable_events"),
                node_roles=[NodeRole.DATA],
                sharded=False,
                is_alter_on_replicated_table=False,
            )
        ]
        if run_mode() != RunMode.CLOUD_US
        else []
    ),
    *(
        [
            run_sql_with_exceptions(
                _add_source_identity_columns("writable_events"),
                node_roles=[NodeRole.INGESTION_EVENTS],
                sharded=False,
                is_alter_on_replicated_table=False,
            )
        ]
        if run_mode().is_deployed_cloud
        else []
    ),
    *([] if run_mode().is_deployed_cloud else _local_operations()),
]
