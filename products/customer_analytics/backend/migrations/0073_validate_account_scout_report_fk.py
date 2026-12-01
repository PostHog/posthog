from django.db import migrations

from posthog.migration_helpers import ValidateForeignKey


class Migration(migrations.Migration):
    dependencies = [("customer_analytics", "0072_account_scout_report_fk")]

    operations = [
        ValidateForeignKey(model_name="accountscoutreportlink", name="ca_scout_report_id_fk"),
    ]
