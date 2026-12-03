from django.db import migrations, models

# Same shape as 0010: guarded with to_regclass so the migration no-ops on DBs without the
# sourcebatch table. ADD COLUMN with a constant DEFAULT is metadata-only on PG11+, so existing
# rows read 'PostHogWarehouse' without a rewrite or a backfill. The brief ACCESS EXCLUSIVE lock
# on the parent and every partition is bounded by lock_timeout, so a blocked attempt does not
# queue behind long claim queries (bin/migrate retries).
_ADD_COLUMN_SQL = """
DO $$
BEGIN
    IF to_regclass('public.sourcebatch') IS NOT NULL THEN
        SET LOCAL lock_timeout = '5s';
        ALTER TABLE sourcebatch
            ADD COLUMN IF NOT EXISTS destination varchar(32) NOT NULL DEFAULT 'PostHogWarehouse';
    END IF;
END
$$;
"""

_DROP_COLUMN_SQL = """
DO $$
BEGIN
    IF to_regclass('public.sourcebatch') IS NOT NULL THEN
        SET LOCAL lock_timeout = '5s';
        ALTER TABLE sourcebatch DROP COLUMN IF EXISTS destination;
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
                    name="destination",
                    field=models.CharField(
                        choices=[
                            ("PostHogWarehouse", "PostHogWarehouse"),
                            ("Redshift", "Redshift"),
                            ("Snowflake", "Snowflake"),
                            ("BigQuery", "BigQuery"),
                            ("Postgres", "Postgres"),
                            ("Databricks", "Databricks"),
                            ("AzureBlob", "AzureBlob"),
                            ("S3", "S3"),
                            ("AwsS3", "AwsS3"),
                            ("S3Compatible", "S3Compatible"),
                            ("Workflows", "Workflows"),
                            ("HTTP", "HTTP"),
                            ("NoOp", "NoOp"),
                            ("FileDownload", "FileDownload"),
                        ],
                        db_default="PostHogWarehouse",
                        default="PostHogWarehouse",
                        help_text="Destination type this row is loaded into.",
                        max_length=32,
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(sql=_ADD_COLUMN_SQL, reverse_sql=_DROP_COLUMN_SQL),
            ],
        ),
    ]
