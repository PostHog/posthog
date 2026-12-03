from django.db import migrations
from django.db.models import F


def backfill_version_changed_at(apps, schema_editor):
    ReplayScanner = apps.get_model("replay_vision", "ReplayScanner")
    # An edited scanner's version last changed at or before its last save, and the exact time was never recorded, so the last save is the closest bound that needs no read of its observations.
    ReplayScanner.objects.using(schema_editor.connection.alias).filter(
        version_changed_at__isnull=True, scanner_version__gt=1
    ).update(version_changed_at=F("updated_at"))


class Migration(migrations.Migration):
    dependencies = [("replay_vision", "0166_replayvisionadmissionbudget")]

    operations = [migrations.RunPython(backfill_version_changed_at, migrations.RunPython.noop, elidable=True)]
