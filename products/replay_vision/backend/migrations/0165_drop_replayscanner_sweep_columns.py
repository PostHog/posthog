from django.db import migrations

# The types the columns had, so the reverse gives the migration tests that step back past 0162 columns their historical models can write.
COLUMN_TYPES = {
    "deep_attempted_at": "timestamp with time zone",
    "deep_read_bytes_by_hour": "jsonb",
    "deep_seen_session_id": "varchar(200)",
    "deep_swept_through": "timestamp with time zone",
    "estimate_attempted_at": "timestamp with time zone",
    "estimated_at": "timestamp with time zone",
    "estimated_monthly_observations": "integer",
    "fast_read_bytes_by_hour": "jsonb",
    "filter_error": "text",
    "filter_error_at": "timestamp with time zone",
    "last_found_candidates_at": "timestamp with time zone",
    "last_seen_session_id": "varchar(200)",
    "last_swept_at": "timestamp with time zone",
    "limit_notified_period_start": "timestamp with time zone",
    "primed_at": "timestamp with time zone",
    "sweep_pause_reason": "varchar(32)",
    "sweep_paused_until": "timestamp with time zone",
    "sweep_read_bytes_by_hour": "jsonb",
    "sweep_throttle_factor": "smallint",
}


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0163_drop_replayobservationanchorsimilarity_table"),
    ]

    operations = [
        # One statement takes the ACCESS EXCLUSIVE lock once for every column, and each column's default and single-column check go with it.
        migrations.RunSQL(
            sql="ALTER TABLE replay_vision_replayscanner "
            + ", ".join(f"DROP COLUMN IF EXISTS {name}" for name in COLUMN_TYPES),
            # The values are gone, so the reverse brings the columns back empty and nullable.
            reverse_sql="ALTER TABLE replay_vision_replayscanner "
            + ", ".join(
                f"ADD COLUMN IF NOT EXISTS {name} {column_type} NULL" for name, column_type in COLUMN_TYPES.items()
            ),
        ),
    ]
