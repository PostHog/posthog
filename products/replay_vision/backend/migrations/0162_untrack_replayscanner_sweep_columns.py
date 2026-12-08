from django.db import migrations

from posthog.migration_helpers.untrack_field import untrack_field


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0161_backfill_replayscannersweepstate"),
    ]

    operations = [
        untrack_field(
            "replayscanner",
            "deep_attempted_at",
            "deep_read_bytes_by_hour",
            "deep_seen_session_id",
            "deep_swept_through",
            "estimate_attempted_at",
            "estimated_at",
            "estimated_monthly_observations",
            "fast_read_bytes_by_hour",
            "filter_error",
            "filter_error_at",
            "last_found_candidates_at",
            "last_seen_session_id",
            "last_swept_at",
            "limit_notified_period_start",
            "primed_at",
            "sweep_pause_reason",
            "sweep_paused_until",
            "sweep_read_bytes_by_hour",
            "sweep_throttle_factor",
            database_operations=[
                # The only one of these NOT NULL columns without a database default, so scanner INSERTs that no longer name it would fail.
                migrations.RunSQL(
                    sql="ALTER TABLE replay_vision_replayscanner ALTER COLUMN last_swept_at SET DEFAULT now()",
                    reverse_sql="ALTER TABLE replay_vision_replayscanner ALTER COLUMN last_swept_at DROP DEFAULT",
                ),
            ],
        ),
    ]
