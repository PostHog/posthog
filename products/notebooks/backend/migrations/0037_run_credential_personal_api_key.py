from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notebooks", "0036_run_credential_denied_scopes"),
    ]

    operations = [
        migrations.AddField(
            model_name="notebookrun",
            name="credential_personal_api_key_id",
            field=models.CharField(blank=True, max_length=50, null=True),
        ),
        migrations.AddField(
            model_name="notebooknoderun",
            name="credential_personal_api_key_id",
            field=models.CharField(blank=True, max_length=50, null=True),
        ),
    ]
