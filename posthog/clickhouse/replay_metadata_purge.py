"""The worklist of deleted recordings whose ClickHouse metadata the nightly purge removes.

A deleted recording's marker row and its original rows sit on different shards, so no shard can
find the sessions to purge from its own rows. The purge groups the Distributed table once, stores
the result here, and every host reads it through a dictionary. Runs share the table and scope
their rows by `run_id`, so a nightly run creates no table DDL.
"""

from posthog.clickhouse.table_engines import ReplacingMergeTree

REPLAY_METADATA_PURGE_WORKLIST_TABLE = "replay_metadata_purge_worklist"

# A successful run drops its own partition, so the TTL only reaps the rows of failed runs.
REPLAY_METADATA_PURGE_WORKLIST_TTL_DAYS = 7


def REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL() -> str:
    # Partitioned by run id so that clearing a finished run is a metadata-only DROP PARTITION.
    return """
CREATE TABLE IF NOT EXISTS {table_name}
(
    run_id String,
    team_id Int64,
    session_id String,
    created_at DateTime64(6, 'UTC') DEFAULT now64()
) ENGINE = {engine}
PARTITION BY run_id
ORDER BY (run_id, team_id, session_id)
TTL created_at + INTERVAL {ttl_days} DAY
SETTINGS ttl_only_drop_parts = 1
""".format(
        table_name=REPLAY_METADATA_PURGE_WORKLIST_TABLE,
        engine=ReplacingMergeTree(REPLAY_METADATA_PURGE_WORKLIST_TABLE, ver="created_at"),
        ttl_days=REPLAY_METADATA_PURGE_WORKLIST_TTL_DAYS,
    )


def DROP_REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL() -> str:
    return f"DROP TABLE IF EXISTS {REPLAY_METADATA_PURGE_WORKLIST_TABLE}"


def TRUNCATE_REPLAY_METADATA_PURGE_WORKLIST_TABLE_SQL() -> str:
    return f"TRUNCATE TABLE IF EXISTS {REPLAY_METADATA_PURGE_WORKLIST_TABLE}"
