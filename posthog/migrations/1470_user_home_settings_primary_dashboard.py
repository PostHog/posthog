import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("dashboards", "0032_dashboards_v2_board_version"),
        ("posthog", "1469_move_session_recording_models"),
    ]

    operations = [
        migrations.AddField(
            model_name="userhomesettings",
            name="primary_dashboard",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="dashboards.dashboard",
            ),
        ),
        migrations.AddField(
            model_name="userhomesettings",
            name="primary_dashboard_is_personal",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
