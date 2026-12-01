from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("alerts_platform", "0029_platform_alert_thread_expiry"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="platformalertthread",
            index=models.Index(
                condition=models.Q(expires_at__isnull=False),
                fields=["expires_at", "id"],
                name="platform_alert_thread_exp_idx",
            ),
        ),
    ]
