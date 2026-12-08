from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("slack_app", "0032_slackchannelsettings_task_instructions"),
    ]

    operations = [
        migrations.AddField(
            model_name="slackuserprofilecache",
            name="is_email_confirmed",
            field=models.BooleanField(blank=True, null=True),
        ),
    ]
