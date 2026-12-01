from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("alerts_platform", "0028_drop_destinations_owner"),
    ]

    operations = [
        migrations.AddField(
            model_name="platformalertthread",
            name="expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="platformalertthread",
            name="root_evaluation_key",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
