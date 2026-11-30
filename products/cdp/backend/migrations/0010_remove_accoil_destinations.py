from collections import defaultdict

from django.db import migrations, transaction

import structlog

logger = structlog.get_logger(__name__)

ACCOIL_TEMPLATE_IDS = ["template-accoil", "segment-actions-accoil-analytics"]


def remove_accoil_destinations(apps, schema_editor):
    """Retire the Accoil destinations: the vendor decommissioned its platform, so every send to it fails."""
    HogFunction = apps.get_model("cdp", "HogFunction")
    HogFunctionTemplate = apps.get_model("cdp", "HogFunctionTemplate")
    FileSystem = apps.get_model("posthog", "FileSystem")
    FileSystemShortcut = apps.get_model("posthog", "FileSystemShortcut")
    db_alias = schema_editor.connection.alias

    accoil = HogFunction.objects.using(db_alias).filter(template_id__in=ACCOIL_TEMPLATE_IDS)
    retired_rows = accoil.exclude(deleted=True, enabled=False).update(deleted=True, enabled=False)
    accoil_rows = list(accoil.filter(deleted=True, enabled=False).values_list("pk", "team_id", "type"))
    accoil_by_team: dict[int, list[str]] = defaultdict(list)
    for pk, team_id, _ in accoil_rows:
        accoil_by_team[team_id].append(str(pk))

    HogFunctionTemplate.objects.using(db_alias).filter(template_id__in=ACCOIL_TEMPLATE_IDS).update(status="deprecated")

    if accoil_rows:
        entries = {
            "team_id__in": set(accoil_by_team),
            "type__in": {f"hog_function/{function_type}" for _, _, function_type in accoil_rows},
            "ref__in": [str(pk) for pk, _, _ in accoil_rows],
        }
        FileSystem.objects.using(db_alias).filter(**entries).delete()
        FileSystemShortcut.objects.using(db_alias).filter(**entries).delete()

    logger.info(
        "removed_accoil_destinations",
        retired_rows=retired_rows,
        teams=len(accoil_by_team),
    )

    if not retired_rows:
        return
    from posthog.plugins.plugin_server_api import reload_hog_functions_on_workers  # noqa: PLC0415

    def reload_retired() -> None:
        for team_id, hog_function_ids in accoil_by_team.items():
            try:
                reload_hog_functions_on_workers(team_id=team_id, hog_function_ids=hog_function_ids)
            except Exception:
                logger.exception("accoil_destination_reload_failed", team_id=team_id)

    transaction.on_commit(reload_retired, using=db_alias)


class Migration(migrations.Migration):
    dependencies = [
        ("cdp", "0009_disable_signals_report_ready_destinations"),
    ]

    operations = [
        migrations.RunPython(remove_accoil_destinations, migrations.RunPython.noop, elidable=True),
    ]
