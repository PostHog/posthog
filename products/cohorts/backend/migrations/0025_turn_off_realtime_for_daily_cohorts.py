from django.db import migrations

import structlog

logger = structlog.get_logger(__name__)

# A copy of `COHORT_REALTIME_SWITCH_FIELDS`, so a later change to the model cannot change what this migration did.
SWITCH_FIELDS = (
    "realtime_enabled_at",
    "last_backfill_events_at",
    "last_backfill_person_properties_at",
    "last_realtime_cohort_calculation_at",
)


def turn_off_realtime_for_daily_cohorts(apps, schema_editor):
    """Turn realtime off for cohorts that a save took out of realtime while realtime was on for them.

    Such a cohort has no button that turns realtime off, and an edit that makes its criteria fit realtime again
    brings it back as ready on stamps that nothing kept current. A save that takes a cohort out of realtime writes
    a null `cohort_type`, so only that type is matched. Deleted and static cohorts are matched too, because an undelete
    or a switch back to dynamic keeps the switch and so brings the same state back. The flags service reads the stamps
    only of a `realtime` or `behavioral` cohort, so `behavioral` cohorts keep theirs and the flags caches need no
    refresh.
    """
    Cohort = apps.get_model("cohorts", "Cohort")
    turned_off = (
        Cohort.objects.using(schema_editor.connection.alias)
        .filter(realtime_enabled_at__isnull=False, cohort_type__isnull=True)
        .update(**dict.fromkeys(SWITCH_FIELDS))
    )
    logger.info("cohort_daily_realtime_turned_off", turned_off=turned_off)


class Migration(migrations.Migration):
    dependencies = [
        ("cohorts", "0024_backfill_cohort_condition_type"),
    ]

    operations = [
        migrations.RunPython(turn_off_realtime_for_daily_cohorts, migrations.RunPython.noop, elidable=True),
    ]
