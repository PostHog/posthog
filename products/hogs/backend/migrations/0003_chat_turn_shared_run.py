from django.db import migrations, models

from posthog.migration_helpers import CreateIndexConcurrently, DropColumnConstraints


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("meep", "0002_child_wait")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(model_name="chatturn", name="run_id", field=models.UUIDField(db_index=True)),
            ],
            database_operations=[
                CreateIndexConcurrently(
                    index_name="meep_chatturn_run_id_5b330a39",
                    table_name="meep_chatturn",
                    columns="(run_id)",
                ),
                DropColumnConstraints("meep_chatturn", columns=["run_id"]),
            ],
        ),
    ]
