from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("posthog", "1468_tiktok_ads_ids_as_strings")]

    operations = [
        migrations.AddField(
            model_name="organization",
            name="allow_impersonation",
            field=models.BooleanField(
                db_default=True,
                default=True,
                help_text="When False, PostHog support staff cannot log in as any member of this organization, whatever the member's own setting.",
            ),
        ),
    ]
