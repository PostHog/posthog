from django.db import migrations

from posthog.migration_helpers import SafeDropTable


class Migration(migrations.Migration):
    """Drop the advent calendar tables left behind by 0055.

    0055 removed AdventCalendarAnswer and AdventCalendarDoorOpen from Django state while keeping
    their tables so pods on the previous release stayed unaffected through a rolling deploy.
    Neither table has foreign key constraints, and nothing reads or writes them.
    """

    dependencies = [
        ("workflows", "0055_remove_advent_calendar_models"),
    ]

    operations = [
        SafeDropTable(["workflows_adventcalendaranswer", "workflows_adventcalendardooropen"]),
    ]
