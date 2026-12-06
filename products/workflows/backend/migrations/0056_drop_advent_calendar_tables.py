from django.db import migrations

from posthog.migration_helpers import SafeDropTable


class Migration(migrations.Migration):
    dependencies = [
        ("workflows", "0055_remove_advent_calendar_models"),
    ]

    operations = [
        SafeDropTable(["workflows_adventcalendaranswer", "workflows_adventcalendardooropen"]),
    ]
