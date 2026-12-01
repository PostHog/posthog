from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("today", "0007_seasonalcampaign_seasonalcampaignitem"),
    ]

    operations = [
        migrations.AddField(
            model_name="seasonalcampaignitem",
            name="rule",
            field=models.CharField(
                choices=[
                    ("always", "Everyone"),
                    ("error_alerts", "Uses error tracking; done when new issues alert"),
                    ("metric_alert", "Viewed a trends insight; done when the user has an insight alert"),
                    ("scout", "Can set up the Inbox with AI on; done when the Inbox is watching"),
                    ("flags_rollout", "Has a partly rolled out flag; done when each one has a scheduled change"),
                    ("running_experiments", "Has a running experiment of their own"),
                    ("chat_connector", "Everyone; done when the Claude or ChatGPT app is connected"),
                ],
                default="always",
                help_text="Who sees the item and when it counts as done. The rules live in code.",
                max_length=32,
            ),
        ),
    ]
