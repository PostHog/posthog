from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0162_agent_egress_git_grant")]

    operations = [
        migrations.AddField(
            model_name="task",
            name="stored_ownership_version",
            field=models.TextField(blank=True, db_column="ownership_version", null=True),
        ),
        migrations.AddField(
            model_name="taskrun",
            name="stored_ownership_version",
            field=models.TextField(blank=True, db_column="ownership_version", null=True),
        ),
    ]
