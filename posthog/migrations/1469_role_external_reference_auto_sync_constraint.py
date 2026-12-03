from django.db import migrations, models

from posthog.migration_helpers import CreateIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("posthog", "1468_role_external_reference_sync_state")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddConstraint(
                    model_name="roleexternalreference",
                    constraint=models.UniqueConstraint(
                        fields=["role"], condition=models.Q(sync_mode="auto"), name="unique_auto_sync_per_role"
                    ),
                )
            ],
            database_operations=[
                CreateIndexConcurrently(
                    index_name="unique_auto_sync_per_role",
                    table_name="posthog_roleexternalreference",
                    columns="(role_id)",
                    unique=True,
                    where="WHERE sync_mode = 'auto'",
                )
            ],
        )
    ]
