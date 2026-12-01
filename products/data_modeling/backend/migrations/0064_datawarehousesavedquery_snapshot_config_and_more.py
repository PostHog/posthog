from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("data_modeling", "0063_node_subscription"),
    ]

    operations = [
        migrations.AddField(
            model_name="datawarehousesavedquery",
            name="snapshot_config",
            field=models.JSONField(
                blank=True,
                default=None,
                help_text="Snapshot materialization settings: strategy, unique_key. Null means the view keeps no history.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="datawarehousesavedquery",
            name="snapshot_state",
            field=models.JSONField(
                blank=True,
                default=None,
                help_text="Snapshot progress: run sequence, the run holding the lock, and where the history table lives. System-written, not user-editable.",
                null=True,
            ),
        ),
    ]
