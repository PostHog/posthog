from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notebooks", "0036_run_credential_denied_scopes"),
    ]

    operations = [
        migrations.AddField(
            model_name="kernelruntime",
            name="restricted_scopes",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
    ]
