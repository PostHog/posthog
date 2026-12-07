from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.client.migration_tools import run_sql_with_exceptions
from posthog.models.bot_definition.sql import (
    DROP_BOT_DEFINITION_DICTIONARY_SQL,
    DROP_BOT_DEFINITION_TABLE_SQL,
    DROP_SHARDED_BOT_DEFINITION_TABLE_SQL,
)

# Nothing reads the bot definition dictionary or the tables behind it: bot classification is an inline expression
# built from BOT_DEFINITIONS (posthog/hogql/functions/traffic_type.py). Only 0275 seeds the storage table, so on a
# cluster that ran it before a change to BOT_DEFINITIONS the rows differ from the classification that queries use.
#
# ClickHouse refuses to drop a table that a dictionary depends on, and the Distributed table reads the storage
# table, so the order is dictionary, Distributed table, storage table.
operations = [
    run_sql_with_exceptions(DROP_BOT_DEFINITION_DICTIONARY_SQL, node_roles=[NodeRole.DATA, NodeRole.AUX]),
    run_sql_with_exceptions(DROP_BOT_DEFINITION_TABLE_SQL, node_roles=[NodeRole.DATA, NodeRole.AUX]),
    run_sql_with_exceptions(DROP_SHARDED_BOT_DEFINITION_TABLE_SQL, node_roles=[NodeRole.AUX]),
]
