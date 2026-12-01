from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("customer_analytics", "0070_account_scout_report_link")]

    operations = [
        SafeAddIndexConcurrently(
            model_name="accountscoutreportlink",
            index=models.Index(fields=["report_id"], name="ca_scout_report_id_idx"),
        ),
    ]
