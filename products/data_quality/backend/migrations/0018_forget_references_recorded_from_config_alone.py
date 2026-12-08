from django.db import migrations
from django.db.models import Q

BATCH_SIZE = 1_000
WAREHOUSE_TABLE = "table"
CHECK_TYPES_THAT_READ_OTHER_SUBJECTS = ("relationships", "custom_sql")
JOINED_COLUMN = "."


def forget_references_recorded_from_config_alone(apps, schema_editor):
    DataQualityCheckRun = apps.get_model("data_quality", "DataQualityCheckRun")
    stayed_inside_its_subject = (
        Q(subject_type=WAREHOUSE_TABLE)
        & ~Q(check_type__in=CHECK_TYPES_THAT_READ_OTHER_SUBJECTS)
        & ~Q(column_name__contains=JOINED_COLUMN)
    )
    could_read_past_its_subject = Q(referenced_subjects__isnull=False) & ~stayed_inside_its_subject
    runs = DataQualityCheckRun.objects.order_by("id")
    last_id = None
    while True:
        page = runs if last_id is None else runs.filter(id__gt=last_id)
        ids = list(page.values_list("id", flat=True)[:BATCH_SIZE])
        if not ids:
            return
        DataQualityCheckRun.objects.filter(could_read_past_its_subject, id__in=ids).update(referenced_subjects=None)
        last_id = ids[-1]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("data_quality", "0017_squash_2026_11_02_schema_addons"),
    ]

    operations = [
        migrations.RunPython(forget_references_recorded_from_config_alone, migrations.RunPython.noop, elidable=True),
    ]
