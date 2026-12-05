import django.db.models.deletion
from django.db import migrations, models

import posthog.uuidt


class Migration(migrations.Migration):
    dependencies = [
        ("context_layer", "0004_wiki_page_proposal"),
    ]

    operations = [
        migrations.CreateModel(
            name="DreamDraftPage",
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
                ("task_id", models.UUIDField()),
                ("path", models.CharField(max_length=512)),
                ("content", models.TextField(null=True)),
                ("base_head", models.CharField(max_length=64)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "organization",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="posthog.organization",
                    ),
                ),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("task_id", "path"), name="dream_draft_page_task_path")],
            },
        ),
    ]
