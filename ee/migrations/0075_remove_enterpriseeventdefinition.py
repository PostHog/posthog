from django.db import migrations

from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    dependencies = [
        ("ee", "0074_drop_featureflagroleaccess_table"),
    ]

    operations = [
        # The table stays in Postgres so pods on the previous release can still read it, and a later
        # migration drops it. Removing the model from state stops Django cascading into it, so its
        # foreign keys go in the same migration, or a definition or user delete fails at COMMIT.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="EnterpriseEventDefinition"),
            ],
            database_operations=[
                DropForeignKey(
                    "ee_enterpriseeventdefinition",
                    column=["eventdefinition_ptr_id", "owner_id", "updated_by_id", "verified_by_id"],
                ),
            ],
        ),
    ]
