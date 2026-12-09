from django.db import migrations

from posthog.migration_helpers import SafeDropTable


class Migration(migrations.Migration):
    # 0159 removed the model from state, and neither of its foreign keys ever had a database constraint.
    dependencies = [
        ("replay_vision", "0162_untrack_replayscanner_sweep_columns"),
    ]

    operations = [
        SafeDropTable("replay_vision_replayobservationanchorsimilarity"),
    ]
