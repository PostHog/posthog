from django.db import migrations

from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    # The table stays until a later SafeDropTable. The team key goes now: once Django cannot see
    # the model, a team delete would stop cascading into it and fail at COMMIT.
    dependencies = [
        ("marketing_analytics", "0003_recommendation_resolution"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="MarketingAnalyticsGoalMapping"),
            ],
            database_operations=[
                DropForeignKey("posthog_marketinganalyticsgoalmapping", to_table="posthog_team"),
            ],
        ),
    ]
