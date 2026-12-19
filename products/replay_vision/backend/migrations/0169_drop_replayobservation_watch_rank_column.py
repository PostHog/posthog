from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0168_untrack_replayobservation_watch_rank"),
    ]

    operations = [
        migrations.RunSQL(
            sql="ALTER TABLE replay_vision_replayobservation DROP COLUMN IF EXISTS watch_rank",
            # The values are gone, so the reverse brings the column back empty and nullable.
            reverse_sql="ALTER TABLE replay_vision_replayobservation ADD COLUMN IF NOT EXISTS watch_rank jsonb NULL",
        ),
    ]
