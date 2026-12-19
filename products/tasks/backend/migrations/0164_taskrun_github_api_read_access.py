from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0163_agent_egress_github_api_grant"),
    ]

    operations = [
        migrations.AddField(
            model_name="taskrun",
            name="github_api_read_access",
            field=models.JSONField(editable=False, null=True),
        ),
    ]
