from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("workflows", "0057_messaging_failure_notices"),
    ]

    operations = [
        migrations.AddField(
            model_name="hogflow",
            name="archived_as_sent",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
