from django.db import migrations

from posthog.migration_helpers import DropForeignKey, untrack_field


class Migration(migrations.Migration):
    dependencies = [
        ("pulse", "0003_alter_resourcelink_subscription"),
    ]

    # The column stays so pods on the previous release keep querying the table. The constraint goes
    # now, so deleting legacy alert rows and later dropping their table don't trip over it.
    operations = [
        untrack_field(
            "resourcelink",
            "alert",
            database_operations=[DropForeignKey("pulse_resourcelink", column="alert_id")],
        ),
    ]
