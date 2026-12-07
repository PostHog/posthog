from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("feature_flags", "0034_featureflagreplica"),
    ]

    operations = [
        SafeAddIndexConcurrently(
            model_name="featureflag",
            index=models.Index(
                condition=models.Q(replica_of__isnull=False),
                fields=["replica_of"],
                name="featureflag_replica_of_idx",
            ),
        ),
    ]
