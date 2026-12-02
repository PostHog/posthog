from django.db import migrations

from posthog.migration_helpers import SafeDropTable


class Migration(migrations.Migration):
    dependencies = [
        ("today", "0009_todayseasonalprogress"),
    ]

    operations = [
        SafeDropTable(["today_seasonalcampaignitem", "today_seasonalcampaign"]),
    ]
