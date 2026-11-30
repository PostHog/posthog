"""What the flag rollback scout reads and writes on the suspicious observation windows of its team.

The scout lists the suspicious windows, oldest first, and records a verdict on each one as soon as it is ready, so a run
that stops halfway keeps the verdicts it made. A verdict closes the window also in dry run, so a window never stays
suspicious, and the dry run review compares the verdicts with the backtest.
"""

import uuid
from datetime import datetime

from django.db import transaction

from products.feature_flags.backend.facade.flag_windows import (
    FlagWindow,
    FlagWindowNotFound,
    FlagWindowNotSuspicious,
    FlagWindowVerdictInput,
)
from products.feature_flags.backend.flag_windows.window import CloseReason
from products.feature_flags.backend.models.observation_window import FlagObservationWindow, FlagWindowState

# A scout run has about 15 minutes, so it judges a few windows and leaves the rest for the next run.
MAX_WINDOWS_PER_RUN = 5


def suspicious_windows(team_id: int, limit: int = MAX_WINDOWS_PER_RUN) -> list[FlagWindow]:
    rows = (
        FlagObservationWindow.objects.for_team(team_id)
        .filter(state=FlagWindowState.SUSPICIOUS)
        .select_related("feature_flag")
        .order_by("suspicious_at", "edited_at")[:limit]
    )
    return [_window(row) for row in rows]


def record_verdict(team_id: int, window_id: uuid.UUID, verdict: FlagWindowVerdictInput, now: datetime) -> FlagWindow:
    """Closes the suspicious window with the verdict. Raises `FlagWindowNotFound` for a window of another team, and
    `FlagWindowNotSuspicious` for a window that is not waiting for a verdict."""
    with transaction.atomic():
        row = (
            FlagObservationWindow.objects.for_team(team_id)
            .select_for_update(of=("self",))
            .select_related("feature_flag")
            .filter(id=window_id)
            .first()
        )
        if row is None:
            raise FlagWindowNotFound(f"No window {window_id} in the project")
        if row.state != FlagWindowState.SUSPICIOUS:
            raise FlagWindowNotSuspicious(f"The window is {row.state}, so it takes no verdict")
        row.verdict = verdict.verdict
        row.verdict_reason = verdict.reason
        row.reversibility = verdict.reversibility
        row.reversibility_reason = verdict.reversibility_reason
        row.analyzed_commit = verdict.analyzed_commit
        row.verdict_at = now
        row.state = FlagWindowState.CLOSED
        row.close_reason = CloseReason.JUDGED
        row.closed_at = now
        row.save()
    return _window(row)


def _window(row: FlagObservationWindow) -> FlagWindow:
    return FlagWindow(
        id=row.id,
        flag_id=row.feature_flag_id,
        flag_key=row.feature_flag.key,
        activity_log_id=row.activity_log_id,
        edited_at=row.edited_at,
        suspicious_at=row.suspicious_at,
        score=row.score,
        config_before=row.config_before,
        config_after=row.config_after,
    )
