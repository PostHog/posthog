from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("posthog", "1466_teammarketinganalyticsconfig_brand_names")]

    operations = [
        migrations.AddField(
            model_name="teammarketinganalyticsconfig",
            name="target_cpa_by_account",
            field=models.JSONField(
                blank=True,
                help_text="Target CPA per Google Ads customer id, with the currency and conversions it was saved for",
                null=True,
            ),
        ),
    ]
