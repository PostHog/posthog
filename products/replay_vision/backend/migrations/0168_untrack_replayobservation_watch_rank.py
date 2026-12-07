from django.db import migrations

from posthog.migration_helpers.untrack_field import untrack_field


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0167_backfill_replayscanner_version_changed_at"),
    ]

    operations = [
        untrack_field("replayobservation", "watch_rank"),
    ]
