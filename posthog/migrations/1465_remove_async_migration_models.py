from django.db import migrations


class Migration(migrations.Migration):
    # State only. The tables are dropped with SafeDropTable in a later release, once no pod reads them.
    dependencies = [("posthog", "1464_drop_organizationintegration_sensitive_config")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="AsyncMigrationError"),
                migrations.DeleteModel(name="AsyncMigration"),
            ],
            database_operations=[],
        ),
    ]
