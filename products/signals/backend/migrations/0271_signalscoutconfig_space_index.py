from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("signals", "0270_signal_spaces")]

    operations = [
        SafeAddIndexConcurrently(
            model_name="signalscoutconfig",
            index=models.Index(
                condition=models.Q(("space__isnull", False)),
                fields=["space"],
                name="scout_config_space_idx",
            ),
        ),
    ]
