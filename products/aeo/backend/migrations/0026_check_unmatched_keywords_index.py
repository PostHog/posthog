from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("aeo", "0025_check_keywords"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="aeocitationcheck",
            index=models.Index(
                condition=models.Q(keywords_matched_at__isnull=True),
                fields=["team_id"],
                name="aeo_check_kw_unmatched_idx",
            ),
        ),
    ]
