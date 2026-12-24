from django.db import migrations
from django.db.models import F

_BATCH_SIZE = 500


def backfill_version_changed_at(apps, schema_editor):
    ReplayScanner = apps.get_model("replay_vision", "ReplayScanner")
    scanners = ReplayScanner.objects.using(schema_editor.connection.alias)
    last_pk = None
    while True:
        # Paged by primary key, so rows are locked in the order every other multi-row scanner writer takes them.
        page = scanners.order_by("pk")
        if last_pk is not None:
            page = page.filter(pk__gt=last_pk)
        ids = list(page.values_list("pk", flat=True)[:_BATCH_SIZE])
        if not ids:
            return
        last_pk = ids[-1]
        # An edited scanner's version last changed at or before its last save, and the exact time was never recorded, so the last save is the closest bound that needs no read of its observations.
        scanners.filter(pk__in=ids, version_changed_at__isnull=True, scanner_version__gt=1).update(
            version_changed_at=F("updated_at")
        )


class Migration(migrations.Migration):
    dependencies = [("replay_vision", "0166_replayvisionadmissionbudget")]

    operations = [migrations.RunPython(backfill_version_changed_at, migrations.RunPython.noop, elidable=True)]
