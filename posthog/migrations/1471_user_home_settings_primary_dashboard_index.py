from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("posthog", "1470_user_home_settings_primary_dashboard"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="userhomesettings",
            index=models.Index(
                condition=models.Q(("primary_dashboard__isnull", False)),
                fields=["primary_dashboard"],
                name="posthog_uhs_primary_dash_idx",
            ),
        ),
    ]
