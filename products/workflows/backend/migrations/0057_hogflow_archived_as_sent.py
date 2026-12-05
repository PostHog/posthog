from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("workflows", "0056_drop_advent_calendar_tables"),
    ]

    operations = [
        migrations.AddField(
            model_name="hogflow",
            name="archived_as_sent",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
