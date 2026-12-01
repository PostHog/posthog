from django.db import migrations

from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    dependencies = [
        ("today", "0007_seasonalcampaign_seasonalcampaignitem"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="SeasonalCampaignItem"),
                migrations.DeleteModel(name="SeasonalCampaign"),
            ],
            database_operations=[DropForeignKey("today_seasonalcampaignitem", column="campaign_id")],
        ),
    ]
