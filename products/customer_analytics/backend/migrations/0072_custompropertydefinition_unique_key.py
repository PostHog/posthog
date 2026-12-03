from django.db import migrations, models

from posthog.migration_helpers import CreateIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("customer_analytics", "0071_backfill_custompropertydefinition_key"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddConstraint(
                    model_name="custompropertydefinition",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(("key__isnull", False)),
                        fields=("team", "key"),
                        name="unique_custom_property_key_per_team",
                    ),
                ),
            ],
            database_operations=[
                CreateIndexConcurrently(
                    index_name="unique_custom_property_key_per_team",
                    table_name="customer_analytics_custompropertydefinition",
                    columns="(team_id, key)",
                    unique=True,
                    where="WHERE key IS NOT NULL",
                ),
            ],
        ),
    ]
