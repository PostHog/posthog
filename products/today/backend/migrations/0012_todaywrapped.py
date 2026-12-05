import django.utils.timezone
import django.db.models.manager
from django.db import migrations, models

import posthog.uuidt


class Migration(migrations.Migration):
    dependencies = [
        ("today", "0011_todayplaces"),
    ]

    operations = [
        migrations.CreateModel(
            name="TodayWrapped",
            fields=[
                ("team_id", models.BigIntegerField(db_index=True)),
                (
                    "id",
                    models.UUIDField(
                        default=posthog.uuidt.uuid7,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("year", models.PositiveSmallIntegerField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("not_started", "Not started"),
                            ("computing", "Computing"),
                            ("ready", "Ready"),
                            ("failed", "Failed"),
                        ],
                        default="computing",
                        max_length=16,
                    ),
                ),
                ("script", models.JSONField(default=dict)),
                ("stats", models.JSONField(default=dict)),
                ("requested_by_user_id", models.BigIntegerField(blank=True, null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("ready_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "abstract": False,
                "default_manager_name": "all_teams",
                "constraints": [models.UniqueConstraint(fields=("team_id", "year"), name="today_wrapped_unique_year")],
            },
            managers=[
                ("all_teams", django.db.models.manager.Manager()),
            ],
        ),
    ]
