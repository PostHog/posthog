from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

BATCH_SIZE = 10_000


def backfill_deleted(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Experiment = apps.get_model("experiments", "Experiment")

    # A NULL `deleted` reads as not deleted, so it becomes false. Each batch walks the primary key and the update
    # applies the NULL filter, so the scan reads each row once however many rows match.
    last_id = 0
    while True:
        ids = list(Experiment.objects.filter(id__gt=last_id).order_by("id").values_list("id", flat=True)[:BATCH_SIZE])
        if not ids:
            break
        Experiment.objects.filter(id__in=ids, deleted__isnull=True).update(deleted=False)
        last_id = ids[-1]


class Migration(migrations.Migration):
    dependencies = [
        ("experiments", "0052_squash_2026_11_02_finalize_fks"),
    ]

    operations = [
        migrations.RunPython(backfill_deleted, migrations.RunPython.noop),
    ]
