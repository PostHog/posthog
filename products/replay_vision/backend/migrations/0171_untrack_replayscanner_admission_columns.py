from django.db import migrations

from posthog.migration_helpers.untrack_field import untrack_field


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0170_backfill_replayvisionadmissionbudget"),
    ]

    operations = [
        untrack_field(
            "replayscanner",
            "admission_budget_period_start",
            "admission_budget_refreshed_at",
            "admission_budget_used",
            "admission_credits_since_refresh",
            database_operations=[
                # The only one of these NOT NULL columns without a database default, so scanner INSERTs that no longer name it would fail.
                migrations.RunSQL(
                    sql="ALTER TABLE replay_vision_replayscanner ALTER COLUMN admission_credits_since_refresh SET DEFAULT 0",
                    reverse_sql="ALTER TABLE replay_vision_replayscanner ALTER COLUMN admission_credits_since_refresh DROP DEFAULT",
                ),
            ],
        ),
    ]
