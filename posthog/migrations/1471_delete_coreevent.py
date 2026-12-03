from django.db import migrations

from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    # The table stays until a later SafeDropTable. The team key goes now: once Django cannot see
    # the model, a team delete would stop cascading into it and fail at COMMIT.
    dependencies = [
        ("marketing_analytics", "0004_delete_marketinganalyticsgoalmapping"),
        ("posthog", "1470_user_home_settings_primary_dashboard"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="CoreEvent"),
            ],
            database_operations=[
                DropForeignKey("posthog_coreevent", to_table="posthog_team"),
            ],
        ),
    ]
