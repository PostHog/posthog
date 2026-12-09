from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("posthog", "1471_seal_replay_reverse_accessors"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="workloadtrustpolicy",
            index=models.Index(
                condition=models.Q(("enabled", True), ("provider", "custom_oidc")),
                fields=["issuer", "team", "created_by"],
                name="posthog_wtp_custom_issuer_idx",
            ),
        ),
    ]
