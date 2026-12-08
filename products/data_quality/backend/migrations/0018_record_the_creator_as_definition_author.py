from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models import F, Q

BATCH_SIZE = 1000
DEFINITION_FIELDS = ("check_type", "column_name", "config", "fingerprint")


def record_the_creator_as_definition_author(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    DataQualityCheck = apps.get_model("data_quality", "DataQualityCheck")
    ActivityLog = apps.get_model("posthog", "ActivityLog")
    DataQualityCheckRun = apps.get_model("data_quality", "DataQualityCheckRun")
    db_alias = schema_editor.connection.alias
    checks = DataQualityCheck.objects.using(db_alias).order_by("id")
    last_id = None
    while True:
        page = checks.filter(id__gt=last_id) if last_id is not None else checks
        unauthored = list(page.values_list("id", "team_id", "definition_author_id", "created_by_id")[:BATCH_SIZE])
        if not unauthored:
            return
        last_id = unauthored[-1][0]
        candidates = {
            str(check_id): team_id
            for check_id, team_id, author_id, creator_id in unauthored
            if author_id is None and creator_id is not None
        }
        if not candidates:
            continue
        edited = set(
            ActivityLog.objects.using(db_alias)
            .filter(
                team_id__in=set(candidates.values()),
                scope="DataQualityCheck",
                item_id__in=list(candidates),
            )
            .filter(_changes_any_of(DEFINITION_FIELDS))
            .values_list("item_id", flat=True)
        )
        ran_under_another_definition = {
            str(check_id)
            for check_id in DataQualityCheckRun.objects.using(db_alias)
            .filter(quality_check_id__in=list(candidates))
            .exclude(check_fingerprint=F("quality_check__fingerprint"))
            .values_list("quality_check_id", flat=True)
            .distinct()
        }
        unedited = [
            check_id
            for check_id in candidates
            if check_id not in edited and check_id not in ran_under_another_definition
        ]
        DataQualityCheck.objects.using(db_alias).filter(id__in=unedited, definition_author__isnull=True).update(
            definition_author_id=F("created_by_id")
        )


def _changes_any_of(fields: tuple[str, ...]) -> Q:
    condition = Q()
    for field in fields:
        condition |= Q(detail__changes__contains=[{"field": field}])
    return condition


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("data_quality", "0017_squash_2026_11_02_schema_addons"),
    ]

    operations = [
        migrations.RunPython(record_the_creator_as_definition_author, migrations.RunPython.noop, elidable=True),
    ]
