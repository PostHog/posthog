from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("wizard", "0002_wizard_discovery"),
    ]

    operations = [
        migrations.AddField(
            model_name="wizardrun",
            name="project_selection",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
