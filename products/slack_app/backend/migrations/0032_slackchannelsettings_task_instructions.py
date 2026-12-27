from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("slack_app", "0031_untrack_slacksettings_chatgpt_apps_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="slackchannelsettings",
            name="task_instructions",
            field=models.TextField(
                blank=True,
                help_text="Instructions that the agent gets with every task started in this channel.",
                null=True,
            ),
        ),
    ]
