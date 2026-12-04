from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0172_drop_replayscanner_admission_columns"),
    ]

    operations = [
        # State only: pods still on the previous release read and write this table until they roll, and a later migration drops it.
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.DeleteModel(name="ReplayVisionOrgAdmissionBudget")],
            database_operations=[],
        ),
    ]
