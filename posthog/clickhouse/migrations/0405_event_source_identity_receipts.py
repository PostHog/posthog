from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.event.source_receipts_sql import (
    EVENT_SOURCE_RECEIPT_GUARDS_DISTRIBUTED_TABLE_SQL,
    EVENT_SOURCE_RECEIPT_GUARDS_MV_SQL,
    EVENT_SOURCE_RECEIPT_GUARDS_TABLE_SQL,
    EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL,
    EVENT_SOURCE_RECEIPTS_MV_SQL,
    EVENT_SOURCE_RECEIPTS_TABLE_SQL,
    EVENTS_JSON_SOURCE_RECEIPTS_MV_SQL,
)
from posthog.models.event.sql import (
    EVENTS_JSON_TABLE_MV_SQL,
    EVENTS_TABLE_JSON_MV_SQL,
    KAFKA_EVENTS_NATIVE_JSON_TABLE_SQL,
    KAFKA_EVENTS_TABLE_JSON_SQL,
)
from posthog.run_mode import RunMode, run_mode

_SOURCE_IDENTITY_COLUMNS_SQL = "ADD COLUMN IF NOT EXISTS source_id String, ADD COLUMN IF NOT EXISTS copy_id String"


def _add_source_identity_columns(table: str, *, wait_for_replicas: bool = False) -> str:
    sql = f"ALTER TABLE {table} {_SOURCE_IDENTITY_COLUMNS_SQL}"
    if wait_for_replicas:
        sql += " SETTINGS alter_sync = 2"
    return sql


def _local_operations():
    # Kafka engine columns are fixed at creation, so recreate the Kafka tables with their MVs.
    return [
        run_sql_with_exceptions("DROP TABLE IF EXISTS events_json_mv", node_roles=[NodeRole.DATA]),
        run_sql_with_exceptions("DROP TABLE IF EXISTS kafka_events_json", node_roles=[NodeRole.DATA]),
        run_sql_with_exceptions(KAFKA_EVENTS_TABLE_JSON_SQL(on_cluster=False), node_roles=[NodeRole.DATA]),
        run_sql_with_exceptions(EVENTS_TABLE_JSON_MV_SQL(on_cluster=False), node_roles=[NodeRole.DATA]),
        run_sql_with_exceptions(
            _add_source_identity_columns("sharded_events_json", wait_for_replicas=True),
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
        run_sql_with_exceptions("DROP TABLE IF EXISTS events_json_table_mv", node_roles=[NodeRole.INGESTION_EVENTS]),
        run_sql_with_exceptions(
            "DROP TABLE IF EXISTS kafka_events_json_native_json",
            node_roles=[NodeRole.INGESTION_EVENTS],
        ),
        run_sql_with_exceptions(
            KAFKA_EVENTS_NATIVE_JSON_TABLE_SQL(on_cluster=False),
            node_roles=[NodeRole.INGESTION_EVENTS],
        ),
        run_sql_with_exceptions(
            EVENTS_JSON_TABLE_MV_SQL(on_cluster=False),
            node_roles=[NodeRole.INGESTION_EVENTS],
        ),
        run_sql_with_exceptions(
            EVENTS_JSON_SOURCE_RECEIPTS_MV_SQL(),
            node_roles=[NodeRole.DATA],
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
        EVENT_SOURCE_RECEIPT_GUARDS_TABLE_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPT_GUARDS_DISTRIBUTED_TABLE_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPT_GUARDS_MV_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    run_sql_with_exceptions(
        _add_source_identity_columns("sharded_events", wait_for_replicas=True),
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
    run_sql_with_exceptions(
        EVENT_SOURCE_RECEIPTS_MV_SQL(),
        node_roles=[NodeRole.DATA],
    ),
    *([] if run_mode().is_deployed_cloud else _local_operations()),
]
