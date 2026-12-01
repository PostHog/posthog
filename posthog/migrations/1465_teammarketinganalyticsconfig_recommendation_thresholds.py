from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("posthog", "1464_drop_organizationintegration_sensitive_config"),
    ]

    operations = [
        migrations.AddField(
            model_name="teammarketinganalyticsconfig",
            name="recommendation_min_campaign_conversions",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Conversions a campaign needs before recommendations judge its cost per conversion",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="teammarketinganalyticsconfig",
            name="recommendation_min_clicks",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Clicks a search term or ad group needs before recommendations judge how it performs",
                null=True,
            ),
        ),
    ]
