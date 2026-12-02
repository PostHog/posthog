import django.utils.timezone
import django.db.models.deletion
import django.contrib.postgres.fields
from django.conf import settings
from django.db import migrations, models

import posthog.uuidt


class Migration(migrations.Migration):
    dependencies = [
        ("posthog", "1465_remove_async_migration_models"),
    ]

    operations = [
        migrations.CreateModel(
            name="FileSystemAgentViewLog",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=posthog.uuidt.uuid7,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("type", models.CharField(max_length=150)),
                ("ref", models.CharField(max_length=200)),
                ("viewed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("surface", models.CharField(default="web", max_length=100)),
                (
                    "view_days",
                    django.contrib.postgres.fields.ArrayField(base_field=models.DateField(), default=list),
                ),
                (
                    "team",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="posthog.team",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["team", "user", "-viewed_at"],
                        name="posthog_fsavl_recent_views",
                    ),
                    models.Index(fields=["team", "type", "ref"], name="posthog_fsavl_item_views"),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("team", "user", "type", "ref"),
                        name="posthog_fsavl_unique_user_item",
                    )
                ],
            },
        ),
    ]
