import time

from django.db import OperationalError, migrations, transaction

# Small enough that an uncontended batch holds its scanner locks for milliseconds.
_BATCH_SIZE = 100
_ATTEMPTS = 5
_BATCH_SECONDS = 1.5
_RETRYABLE = {"40P01", "55P03", "57014"}  # deadlock_detected, lock_not_available, query_canceled

# FOR SHARE is the weakest lock that blocks an admission's scanner UPDATE, so no admission can commit newer cache
# values between this read and the budget write; it still admits other share and key-share lockers, such as an
# observation insert's foreign-key check. Locked in primary-key order, the order every multi-row scanner writer uses.
# A never-refreshed cache has nothing the NOT NULL budget columns can take, and a missing row is a cold cache.
_LOCK_REFRESHED = """
    SELECT scanner.id
    FROM replay_vision_replayscanner AS scanner
    WHERE scanner.id = ANY(%s)
      AND scanner.admission_budget_used IS NOT NULL
      AND scanner.admission_budget_refreshed_at IS NOT NULL
      AND scanner.admission_budget_period_start IS NOT NULL
    ORDER BY scanner.id
    FOR SHARE OF scanner
"""

# Only rows that differ are written, so a re-run rewrites nothing that is already correct.
_CORRECT_EXISTING = """
    UPDATE replay_vision_replayvisionadmissionbudget AS budget
    SET organization_id = team.organization_id,
        credit_limit = scanner.credit_limit,
        period_start = scanner.admission_budget_period_start,
        credits_used = scanner.admission_budget_used,
        credits_since_refresh = scanner.admission_credits_since_refresh,
        refreshed_at = scanner.admission_budget_refreshed_at
    FROM replay_vision_replayscanner AS scanner
    JOIN posthog_team AS team ON team.id = scanner.team_id
    WHERE budget.scanner_id = scanner.id
      AND scanner.id = ANY(%s)
      AND (
          budget.organization_id, budget.credit_limit, budget.period_start,
          budget.credits_used, budget.credits_since_refresh, budget.refreshed_at
      ) IS DISTINCT FROM (
          team.organization_id, scanner.credit_limit, scanner.admission_budget_period_start,
          scanner.admission_budget_used, scanner.admission_credits_since_refresh, scanner.admission_budget_refreshed_at
      )
"""

# NOT EXISTS rather than ON CONFLICT, so a scanner that already has a row does not spend a sequence value. Every other
# writer that creates a row holds the scanner row lock, which this batch's share lock excludes, so no insert races it.
_INSERT_MISSING = """
    INSERT INTO replay_vision_replayvisionadmissionbudget
        (scanner_id, organization_id, credit_limit, period_start, credits_used, credits_since_refresh, refreshed_at)
    SELECT scanner.id, team.organization_id, scanner.credit_limit, scanner.admission_budget_period_start,
           scanner.admission_budget_used, scanner.admission_credits_since_refresh, scanner.admission_budget_refreshed_at
    FROM replay_vision_replayscanner AS scanner
    JOIN posthog_team AS team ON team.id = scanner.team_id
    WHERE scanner.id = ANY(%s)
      AND NOT EXISTS (
          SELECT 1 FROM replay_vision_replayvisionadmissionbudget AS budget WHERE budget.scanner_id = scanner.id
      )
"""


def backfill_admission_budget(apps, schema_editor):
    ReplayScanner = apps.get_model("replay_vision", "ReplayScanner")
    connection = schema_editor.connection
    last_pk = None
    while True:
        # Pages by primary key over every scanner, because a page filtered on the cache columns would shift under live refreshes.
        page = ReplayScanner.objects.using(connection.alias).order_by("pk")
        if last_pk is not None:
            page = page.filter(pk__gt=last_pk)
        ids = list(page.values_list("pk", flat=True)[:_BATCH_SIZE])
        if not ids:
            return
        last_pk = ids[-1]
        _copy_batch(connection, ids)


class _BatchOutOfTime(Exception):
    pass


def _execute_before(cursor, deadline, sql, params):
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    if remaining_ms <= 0:
        raise _BatchOutOfTime
    # Each statement gets only what is left, because Postgres restarts statement_timeout for every statement.
    cursor.execute("SELECT set_config('statement_timeout', %s, true)", [f"{remaining_ms}ms"])
    cursor.execute(sql, params)


def _copy_batch(connection, ids):
    for attempt in range(_ATTEMPTS):
        try:
            # Each batch commits alone, so its scanner locks are released before the next batch takes any.
            with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
                # One deadline covers the lock statement and both writes, so the batch releases its scanner locks before an admission's 2s lock_timeout runs out.
                deadline = time.monotonic() + _BATCH_SECONDS
                cursor.execute("SET LOCAL lock_timeout = '1s'")
                _execute_before(cursor, deadline, _LOCK_REFRESHED, [ids])
                locked = [row[0] for row in cursor.fetchall()]
                if locked:
                    # Writes only the locked scanners, because a scanner first refreshed after the lock statement is
                    # unlocked, so a later admission could commit newer values than the ones this batch would copy.
                    _execute_before(cursor, deadline, _CORRECT_EXISTING, [locked])
                    _execute_before(cursor, deadline, _INSERT_MISSING, [locked])
            return
        except (OperationalError, _BatchOutOfTime) as error:
            # A failed batch rolls back whole, and every write is derived from the locked scanner row, so it is safe to run again.
            retryable = isinstance(error, _BatchOutOfTime) or getattr(error.__cause__, "sqlstate", None) in _RETRYABLE
            if not retryable or attempt == _ATTEMPTS - 1:
                raise
            time.sleep(1 + attempt)


class Migration(migrations.Migration):
    # Batches commit independently so scanner locks are held briefly; a re-run after a partial failure copies again.
    atomic = False

    dependencies = [("replay_vision", "0167_backfill_replayscanner_version_changed_at")]

    operations = [migrations.RunPython(backfill_admission_budget, migrations.RunPython.noop, elidable=False)]
