import time

from django.db import OperationalError, migrations, transaction

_BATCH_SIZE = 1000
_DEADLOCK_ATTEMPTS = 5
_DEADLOCK_DETECTED = "40P01"

# Copied rather than imported: the migration must keep naming the columns as they were when it was written.
_FIELDS = (
    "last_swept_at",
    "last_seen_session_id",
    "deep_swept_through",
    "deep_seen_session_id",
    "deep_attempted_at",
    "primed_at",
    "sweep_read_bytes_by_hour",
    "fast_read_bytes_by_hour",
    "deep_read_bytes_by_hour",
    "sweep_throttle_factor",
    "last_found_candidates_at",
    "sweep_paused_until",
    "sweep_pause_reason",
    "estimated_monthly_observations",
    "estimated_at",
    "estimate_attempted_at",
    "filter_error",
    "filter_error_at",
    "limit_notified_period_start",
)

# The share lock makes a batch wait for a scanner write in flight and read what it committed, so the copy cannot overwrite a newer value with an older one.
# Locked in primary-key order, the order a copied scanner update locks in, so the two cannot deadlock.
_COPY_BATCH = """
    INSERT INTO replay_vision_replayscannersweepstate (scanner_id, team_id, {columns})
    SELECT scanner.id, COALESCE(team.parent_team_id, team.id), {scanner_columns}
    FROM replay_vision_replayscanner AS scanner
    JOIN posthog_team AS team ON team.id = scanner.team_id
    WHERE scanner.id = ANY(%s)
    ORDER BY scanner.id
    FOR SHARE OF scanner
    ON CONFLICT (scanner_id) DO UPDATE SET team_id = EXCLUDED.team_id, {assignments}
""".format(
    columns=", ".join(_FIELDS),
    scanner_columns=", ".join(f"scanner.{field}" for field in _FIELDS),
    assignments=", ".join(f"{field} = EXCLUDED.{field}" for field in _FIELDS),
)


def backfill_sweep_state(apps, schema_editor):
    """Give every scanner a sweep-state row holding what its own columns hold now."""
    ReplayScanner = apps.get_model("replay_vision", "ReplayScanner")
    alias = schema_editor.connection.alias
    last_pk = None
    while True:
        # Walks the primary key, so each scanner is read once however many there are.
        page = ReplayScanner.objects.using(alias).order_by("pk")
        if last_pk is not None:
            page = page.filter(pk__gt=last_pk)
        ids = list(page.values_list("pk", flat=True)[:_BATCH_SIZE])
        if not ids:
            return
        last_pk = ids[-1]
        _copy_batch(schema_editor, alias, ids)


def _copy_batch(schema_editor, alias, ids):
    for attempt in range(_DEADLOCK_ATTEMPTS):
        try:
            # Each batch commits alone, so the row locks it takes are held for one batch only.
            with transaction.atomic(using=alias), schema_editor.connection.cursor() as cursor:
                cursor.execute(_COPY_BATCH, [ids])
            return
        except OperationalError as error:
            # A writer that holds locks across several statements can still deadlock with a batch; the batch is safe to run again.
            deadlocked = getattr(error.__cause__, "sqlstate", None) == _DEADLOCK_DETECTED
            if not deadlocked or attempt == _DEADLOCK_ATTEMPTS - 1:
                raise
            time.sleep(1 + attempt)


class Migration(migrations.Migration):
    # Batches commit independently, and a re-run copies every scanner's current values again.
    atomic = False

    dependencies = [("replay_vision", "0160_replayscannersweepstate")]

    operations = [migrations.RunPython(backfill_sweep_state, migrations.RunPython.noop, elidable=False)]
