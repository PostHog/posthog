"""Read-only check that each scanner's admission budget row matches the scanner's cache columns, run by hand from a shell."""

from uuid import UUID

from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper

from posthog.dataclasses import frozen

_MISSING = """
    SELECT scanner.id, count(*) OVER ()
    FROM replay_vision_replayscanner AS scanner
    WHERE scanner.admission_budget_used IS NOT NULL
      AND scanner.admission_budget_refreshed_at IS NOT NULL
      AND scanner.admission_budget_period_start IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM replay_vision_replayvisionadmissionbudget AS budget WHERE budget.scanner_id = scanner.id
      )
    ORDER BY scanner.id
    LIMIT %s
"""

# Leaves out credit_limit, because the budget row takes the limit only at a refresh and lags an edit until the next one.
_DIFFERING = """
    SELECT scanner.id, count(*) OVER ()
    FROM replay_vision_replayscanner AS scanner
    JOIN replay_vision_replayvisionadmissionbudget AS budget ON budget.scanner_id = scanner.id
    WHERE (
        budget.period_start, budget.credits_used, budget.credits_since_refresh, budget.refreshed_at
    ) IS DISTINCT FROM (
        scanner.admission_budget_period_start, scanner.admission_budget_used,
        scanner.admission_credits_since_refresh, scanner.admission_budget_refreshed_at
    )
    ORDER BY scanner.id
    LIMIT %s
"""

# The scanner key has no database constraint, so a delete that skipped Django's cascade leaves its row behind.
_ORPHANED = """
    SELECT budget.scanner_id, count(*) OVER ()
    FROM replay_vision_replayvisionadmissionbudget AS budget
    WHERE budget.scanner_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM replay_vision_replayscanner AS scanner WHERE scanner.id = budget.scanner_id)
    ORDER BY budget.scanner_id
    LIMIT %s
"""


@frozen
class AdmissionBudgetDrift:
    missing: int
    differing: int
    orphaned: int
    missing_sample: tuple[UUID, ...]
    differing_sample: tuple[UUID, ...]
    orphaned_sample: tuple[UUID, ...]

    @property
    def in_parity(self) -> bool:
        return not (self.missing or self.differing or self.orphaned)


def admission_budget_drift(sample_size: int = 10) -> AdmissionBudgetDrift:
    """Count refreshed scanners with no budget row, rows whose four cache columns differ, and rows whose scanner is gone, each with up to `sample_size` scanner ids."""
    if sample_size < 1:
        # A LIMIT of zero returns no row to carry the windowed count, which would report drift as parity.
        raise ValueError("sample_size must be at least 1")
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        missing, missing_sample = _count_and_sample(cursor, _MISSING, sample_size)
        differing, differing_sample = _count_and_sample(cursor, _DIFFERING, sample_size)
        orphaned, orphaned_sample = _count_and_sample(cursor, _ORPHANED, sample_size)
    return AdmissionBudgetDrift(
        missing=missing,
        differing=differing,
        orphaned=orphaned,
        missing_sample=missing_sample,
        differing_sample=differing_sample,
        orphaned_sample=orphaned_sample,
    )


def _count_and_sample(cursor: CursorWrapper, query: str, sample_size: int) -> tuple[int, tuple[UUID, ...]]:
    cursor.execute(query, [sample_size])
    rows = cursor.fetchall()
    return (rows[0][1] if rows else 0), tuple(row[0] for row in rows)
