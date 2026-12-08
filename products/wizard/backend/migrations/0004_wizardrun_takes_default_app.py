from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("wizard", "0003_wizard_run_app_selection"),
    ]

    operations = [
        migrations.AddField(
            model_name="wizardrun",
            name="takes_default_app",
            field=models.BooleanField(blank=True, null=True),
        ),
    ]
