from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("posthog", "1464_drop_organizationintegration_sensitive_config")]

    operations = [
        migrations.AddField(
            model_name="teammarketinganalyticsconfig",
            name="brand_names",
            field=models.JSONField(
                blank=True,
                help_text="Brand names that recommendations treat as brand searches, in place of the Search Console domain",
                null=True,
            ),
        ),
    ]
