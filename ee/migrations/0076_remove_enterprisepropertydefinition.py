from django.db import migrations

from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    dependencies = [
        ("ee", "0075_remove_enterpriseeventdefinition"),
    ]

    operations = [
        # As in 0075, for the property definitions. Each drop of foreign keys stays alone in its
        # migration, so it locks one set of parent tables at a time.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="EnterprisePropertyDefinition"),
            ],
            database_operations=[
                DropForeignKey(
                    "ee_enterprisepropertydefinition",
                    column=["propertydefinition_ptr_id", "updated_by_id", "verified_by_id"],
                ),
            ],
        ),
    ]
