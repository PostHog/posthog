from django.db import migrations, models

# Guarded with to_regclass so the migration no-ops on DBs without the sourcebatch table,
# following 0006 and 0010. A nullable ADD COLUMN with no default changes only the catalog:
# no partition is rewritten or scanned. It still takes a brief ACCESS EXCLUSIVE lock on the
# parent and every child, so lock_timeout keeps a blocked attempt from queueing every batch
# write behind a long claim query (bin/migrate retries). Names are not schema-qualified, as
# in 0015, so a test can apply this in a scratch schema.
_ADD_COLUMN_SQL = """
DO $$
BEGIN
    IF to_regclass('sourcebatch') IS NOT NULL THEN
        SET LOCAL lock_timeout = '5s';
        ALTER TABLE sourcebatch ADD COLUMN IF NOT EXISTS source_type varchar(64) NULL;
    END IF;
END
$$;
"""

_DROP_COLUMN_SQL = """
DO $$
BEGIN
    IF to_regclass('sourcebatch') IS NOT NULL THEN
        SET LOCAL lock_timeout = '5s';
        ALTER TABLE sourcebatch DROP COLUMN IF EXISTS source_type;
    END IF;
END
$$;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse_sources_queue", "0015_sourcebatchstatus_created_at_brin_idx"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="sourcebatch",
                    name="source_type",
                    field=models.CharField(
                        blank=True,
                        help_text="ExternalDataSource.source_type of the batch's source. NULL for rows written before this column.",
                        max_length=64,
                        null=True,
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(sql=_ADD_COLUMN_SQL, reverse_sql=_DROP_COLUMN_SQL),
            ],
        ),
    ]
