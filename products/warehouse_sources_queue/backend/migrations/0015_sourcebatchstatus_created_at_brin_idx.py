from django.contrib.postgres.indexes import BrinIndex
from django.db import migrations

import structlog

logger = structlog.get_logger(__name__)

# Lets a reader tail new status rows: `WHERE created_at > <cursor> ORDER BY created_at`.
# Rows arrive in created_at order, so each block range holds a narrow time span.
INDEX_NAME = "sbs_created_at_brin_idx"
TABLE = "sourcebatchstatus"
# Without autosummarize, block ranges written after the last vacuum stay unsummarized, and
# a BRIN scan reads all of them. Insert-only autovacuum waits for 20% growth of the partition,
# so without it a tail poll can read up to a fifth of the day's partition.
_INDEX_DEFINITION = "USING brin (created_at) WITH (autosummarize = on)"
# ATTACH holds ACCESS EXCLUSIVE on the partition's new index, and the reverse DROP of the parent
# index holds it on every partition. Both are metadata-only, but a lock request that waits behind a
# long transaction queues every later status write behind it. A timeout fails the migration instead,
# and the bin/migrate retry continues from the state the failed run left.
_METADATA_LOCK_TIMEOUT = "5s"

# Same build as 0013: an invalid ON ONLY parent, then one CONCURRENTLY index per partition,
# attached one by one, so status writes are never locked out for the length of a build.
# Partitions created after the parent index exists get a matching index from Postgres.
# Names are not schema-qualified, as in 0001, so a test can apply this in a scratch schema.
_PARENT_INDEX_SQL = f"""
DO $$
BEGIN
    IF to_regclass('{TABLE}') IS NOT NULL THEN
        SET LOCAL lock_timeout = '5s';
        CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON ONLY {TABLE} {_INDEX_DEFINITION};
    END IF;
END
$$;
"""

_PARTITIONS_SQL = f"""
    SELECT c.relname
    FROM pg_inherits i
    JOIN pg_class c ON c.oid = i.inhrelid
    WHERE i.inhparent = '{TABLE}'::regclass
    ORDER BY c.relname
"""

# Matched by OID, not by name: a partition created after the parent index exists gets a
# child index under a name Postgres generates, and a second ATTACH would fail.
_PARTITION_ATTACHED_SQL = f"""
    SELECT EXISTS (
        SELECT 1
        FROM pg_inherits pi
        JOIN pg_index ci ON ci.indexrelid = pi.inhrelid
        WHERE pi.inhparent = '{INDEX_NAME}'::regclass
          AND ci.indrelid = %s::regclass
    )
"""

_INDEX_VALID_SQL = """
    SELECT i.indisvalid
    FROM pg_index i
    WHERE i.indexrelid = to_regclass(%s)
"""


def _table_exists(schema_editor) -> bool:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"SELECT to_regclass('{TABLE}') IS NOT NULL")
        row = cursor.fetchone()
    return bool(row and row[0])


def _partitions(schema_editor) -> list[str]:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(_PARTITIONS_SQL)
        return [row[0] for row in cursor.fetchall()]


def _partition_attached(schema_editor, partition: str) -> bool:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(_PARTITION_ATTACHED_SQL, [f'"{partition}"'])
        row = cursor.fetchone()
    return bool(row and row[0])


def _index_valid(schema_editor, index_name: str) -> bool:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(_INDEX_VALID_SQL, [f'"{index_name}"'])
        row = cursor.fetchone()
    return bool(row and row[0])


def _disable_timeouts(schema_editor) -> None:
    # A cancelled CONCURRENTLY build leaves an invalid index that IF NOT EXISTS
    # would skip past on every retry, so these builds must not be interruptible.
    schema_editor.execute("SET lock_timeout = 0")
    schema_editor.execute("SET statement_timeout = 0")


def _restore_timeouts(schema_editor) -> None:
    # The migrate command applies later migrations on the same connection.
    schema_editor.execute("RESET lock_timeout")
    schema_editor.execute("RESET statement_timeout")


def _execute_metadata_ddl(schema_editor, sql: str) -> None:
    schema_editor.execute(f"SET lock_timeout = '{_METADATA_LOCK_TIMEOUT}'")
    try:
        schema_editor.execute(sql)
    finally:
        schema_editor.execute("SET lock_timeout = 0")


def _forward(apps, schema_editor):
    schema_editor.execute(_PARENT_INDEX_SQL)
    if not _table_exists(schema_editor):
        return

    _disable_timeouts(schema_editor)
    try:
        _build_and_attach_partition_indexes(schema_editor)
    finally:
        _restore_timeouts(schema_editor)


def _build_and_attach_partition_indexes(schema_editor) -> None:
    for partition in _partitions(schema_editor):
        if _partition_attached(schema_editor, partition):
            continue
        index_name = f"{partition}_{INDEX_NAME}"
        if not _index_valid(schema_editor, index_name):
            # Either absent, or an invalid leftover from an interrupted build.
            schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"')
            logger.info("sourcebatchstatus_partition_index_build", partition=partition, index_name=index_name)
            schema_editor.execute(
                f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{index_name}" ON "{partition}" {_INDEX_DEFINITION}'
            )
        # Attaching the last partition is what flips the parent index to valid.
        _execute_metadata_ddl(schema_editor, f'ALTER INDEX {INDEX_NAME} ATTACH PARTITION "{index_name}"')


def _reverse(apps, schema_editor):
    if not _table_exists(schema_editor):
        return
    _disable_timeouts(schema_editor)
    try:
        # Dropping the parent takes every attached child with it; the loop then
        # clears children a partial forward run created but never attached.
        _execute_metadata_ddl(schema_editor, f"DROP INDEX IF EXISTS {INDEX_NAME}")
        for partition in _partitions(schema_editor):
            schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{partition}_{INDEX_NAME}"')
    finally:
        _restore_timeouts(schema_editor)


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
    atomic = False

    dependencies = [
        ("warehouse_sources_queue", "0014_drop_latest_status_view"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="sourcebatchstatus",
                    index=BrinIndex(fields=["created_at"], name=INDEX_NAME, autosummarize=True),
                ),
            ],
            database_operations=[
                migrations.RunPython(_forward, _reverse),
            ],
        ),
    ]
