from django.db import migrations

from posthog.migration_helpers import SafeDropTable


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0173_untrack_replayvisionorgadmissionbudget"),
    ]

    operations = [
        SafeDropTable("replay_vision_replayvisionorgadmissionbudget"),
    ]
