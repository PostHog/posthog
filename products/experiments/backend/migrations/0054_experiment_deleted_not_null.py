from django.db import migrations, models


class Migration(migrations.Migration):
    """Make `deleted` NOT NULL with a database default of false. 0053 backfilled every NULL to false.

    The database default covers a writer outside Django that leaves the column out of its INSERT. A plain `AlterField`
    runs its own `UPDATE ... WHERE deleted IS NULL` before the `SET NOT NULL`, which puts a data change in this schema
    migration. So the database side is one `ALTER TABLE` for the default and the constraint, and the update stays in
    0053.
    """

    dependencies = [
        ("experiments", "0053_backfill_experiment_deleted"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="experiment",
                    name="deleted",
                    field=models.BooleanField(db_default=False, default=False),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql='ALTER TABLE "posthog_experiment" ALTER COLUMN "deleted" SET DEFAULT false, ALTER COLUMN "deleted" SET NOT NULL',
                    reverse_sql='ALTER TABLE "posthog_experiment" ALTER COLUMN "deleted" DROP NOT NULL, ALTER COLUMN "deleted" DROP DEFAULT',
                ),
            ],
        ),
    ]
