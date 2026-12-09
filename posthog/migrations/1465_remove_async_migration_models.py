from django.db import migrations

from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    # The tables stay until a later SafeDropTable. The foreign key goes now: once Django cannot see
    # the models, a posthog_asyncmigration delete would stop cascading and fail at COMMIT.
    dependencies = [("posthog", "1464_drop_organizationintegration_sensitive_config")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="AsyncMigrationError"),
                migrations.DeleteModel(name="AsyncMigration"),
            ],
            database_operations=[
                DropForeignKey("posthog_asyncmigrationerror", column="async_migration_id"),
            ],
        ),
    ]
