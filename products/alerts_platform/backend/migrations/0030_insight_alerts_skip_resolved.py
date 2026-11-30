from django.db import migrations, transaction

BATCH_SIZE = 1000


def stop_insight_resolve_messages(apps, schema_editor):
    # Insight alerts have never sent a message when a firing ends, so their copies keep that.
    PlatformAlertConfiguration = apps.get_model("alerts_platform", "PlatformAlertConfiguration")
    sending = PlatformAlertConfiguration.objects.filter(source_kind="insight", send_resolved=True)
    while ids := list(sending.order_by("id").values_list("id", flat=True)[:BATCH_SIZE]):
        # A batch per transaction, so a check's row lock waits on one batch rather than on the whole table.
        with transaction.atomic():
            PlatformAlertConfiguration.objects.filter(id__in=ids).update(send_resolved=False)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("alerts_platform", "0029_configuration_send_resolved"),
    ]

    operations = [migrations.RunPython(stop_insight_resolve_messages, migrations.RunPython.noop, elidable=True)]
