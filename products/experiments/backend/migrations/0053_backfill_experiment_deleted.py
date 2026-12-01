from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def backfill_deleted(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Experiment = apps.get_model("experiments", "Experiment")

    # A NULL `deleted` reads as not deleted, so it becomes false. The migration runs in one transaction, which keeps
    # every row lock until it commits, so batches would release no lock earlier than this one statement does.
    Experiment.objects.filter(deleted__isnull=True).update(deleted=False)


class Migration(migrations.Migration):
    dependencies = [
        ("experiments", "0052_squash_2026_11_02_finalize_fks"),
    ]

    operations = [
        migrations.RunPython(backfill_deleted, migrations.RunPython.noop),
    ]
