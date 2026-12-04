from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("workflows", "0056_email_inbox")]

    operations = [
        SafeAddIndexConcurrently(
            model_name="receivedemail",
            index=models.Index(fields=["inbox", "id"], name="received_email_inbox_id_idx"),
        ),
    ]
