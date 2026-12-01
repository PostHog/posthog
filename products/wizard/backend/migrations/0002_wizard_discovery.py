from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("wizard", "0001_squash_2026_11_02_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="wizarddetectedtool",
            name="projects",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="wizardscan",
            name="discovery",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
