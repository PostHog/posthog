import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("workflows", "0053_advent_calendar_door_open"),
    ]

    operations = [
        migrations.AlterField(
            model_name="hogflowbatchjob",
            name="hog_flow",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="workflows.hogflow"),
        ),
    ]
