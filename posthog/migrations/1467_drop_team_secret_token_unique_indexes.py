from django.db import migrations

from posthog.migration_helpers import DropIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("posthog", "1466_team_untrack_secret_api_token")]

    # Migration 0727 built both indexes with raw SQL, so they were never in Django state.
    # Nothing queries the columns since their readers were removed (#63111); until the columns
    # drop, the unique rules only tax writes to posthog_team.
    operations = [
        DropIndexConcurrently(
            index_name="team_secret_api_token_unique_idx",
            table_name="posthog_team",
            columns="(secret_api_token)",
            unique=True,
        ),
        DropIndexConcurrently(
            index_name="team_secret_api_token_backup_unique_idx",
            table_name="posthog_team",
            columns="(secret_api_token_backup)",
            unique=True,
        ),
    ]
