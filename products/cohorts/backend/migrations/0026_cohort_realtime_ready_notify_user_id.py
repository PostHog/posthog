from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cohorts", "0025_turn_off_realtime_for_daily_cohorts"),
    ]

    operations = [
        migrations.AddField(
            model_name="cohort",
            name="realtime_ready_notify_user_id",
            field=models.BigIntegerField(blank=True, null=True),
        ),
    ]
