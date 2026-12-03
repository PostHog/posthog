from django.db import migrations

# The types the columns had, so a reverse past 0169 gives the historical models columns they can write.
COLUMN_TYPES = {
    "admission_budget_period_start": "timestamp with time zone",
    "admission_budget_refreshed_at": "timestamp with time zone",
    "admission_budget_used": "integer",
    "admission_credits_since_refresh": "integer",
}


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0169_untrack_replayscanner_admission_columns"),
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
