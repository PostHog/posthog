from django.db import migrations, transaction

BATCH_SIZE = 1000


def stop_insight_resolve_messages(apps, schema_editor):
    # Insight alerts have never sent a message when a firing ends, so their copies keep that.
    PlatformAlertConfiguration = apps.get_model("alerts_platform", "PlatformAlertConfiguration")
    sending = PlatformAlertConfiguration.objects.filter(source_kind="insight", send_resolved=True).order_by("id")
    # Walks the primary key once. No index leads with the filtered columns, so restarting the scan
    # each batch would read every row it already passed again.
    last_id = None
    while True:
        page = sending if last_id is None else sending.filter(id__gt=last_id)
        ids = list(page.values_list("id", flat=True)[:BATCH_SIZE])
        if not ids:
            return
        # A batch per transaction, so a check's row lock waits on one batch rather than on the whole table.
        with transaction.atomic():
            PlatformAlertConfiguration.objects.filter(id__in=ids).update(send_resolved=False)
        last_id = ids[-1]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("alerts_platform", "0030_configuration_send_resolved"),
    ]

    operations = [migrations.RunPython(stop_insight_resolve_messages, migrations.RunPython.noop, elidable=True)]
