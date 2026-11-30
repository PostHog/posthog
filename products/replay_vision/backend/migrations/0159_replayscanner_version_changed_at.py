from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0158_backfill_replayscanner_scope"),
    ]

    operations = [
        migrations.AddField(
            model_name="replayscanner",
            name="version_changed_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When `scanner_version` last incremented. Null for a scanner not edited since this was recorded.",
                null=True,
            ),
        ),
    ]
