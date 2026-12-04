from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("data_catalog", "0018_metricsuggestion_renewed_at"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="metricsuggestion",
            index=models.Index(
                fields=["renewed_at"],
                name="dc_metric_sugg_expiry_idx",
            ),
        ),
    ]
