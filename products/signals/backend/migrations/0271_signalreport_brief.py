from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("signals", "0270_combine_scout_messages"),
    ]

    operations = [
        migrations.AddField(
            model_name="signalreport",
            name="brief",
            field=models.TextField(blank=True, null=True),
        ),
    ]
