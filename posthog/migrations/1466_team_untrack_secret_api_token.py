from django.db import migrations

from posthog.migration_helpers import untrack_field


class Migration(migrations.Migration):
    dependencies = [("posthog", "1465_remove_async_migration_models")]

    operations = [
        # Phase 2 of retiring Team.secret_api_token (#66179): the fields leave model state while
        # their columns keep the data. A null-out step and the DROP COLUMN follow in later deploys.
        untrack_field("team", "secret_api_token", "secret_api_token_backup"),
    ]
