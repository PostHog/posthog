import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("posthog", "1466_file_system_agent_view_log"),
    ]

    operations = [
        migrations.AddField(
            model_name="filesystemagentviewlog",
            name="view_days",
            field=django.contrib.postgres.fields.ArrayField(base_field=models.DateField(), blank=True, null=True),
        ),
    ]
