"""What the flag rollback scout reads and writes on the suspicious observation windows of its team.

The scout lists the suspicious windows, oldest first, and records a verdict on each one as soon as it is ready, so a run
that stops halfway keeps the verdicts it made. A verdict closes the window also in dry run, so a window never stays
suspicious, and the dry run review compares the verdicts with the backtest.
"""

import uuid
from datetime import datetime
from typing import Any

from django.db import transaction
from django.db.models import QuerySet

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.feature_flags.backend.facade.flag_windows import (
    FlagWindow,
    FlagWindowNotFound,
    FlagWindowNotSuspicious,
    FlagWindowVerdictInput,
)
from products.feature_flags.backend.flag_windows.window import CloseReason
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.observation_window import FlagObservationWindow, FlagWindowState

# A scout run has about 15 minutes, so it judges a few windows and leaves the rest for the next run.
MAX_WINDOWS_PER_RUN = 5


def suspicious_windows(team_id: int, viewer: Subject | None) -> list[FlagWindow]:
    rows = (
        _visible_windows(team_id, viewer)
        .filter(state=FlagWindowState.SUSPICIOUS)
        .select_related("feature_flag")
        .order_by("suspicious_at", "edited_at")[:MAX_WINDOWS_PER_RUN]
    )
    return [_window(row) for row in rows]


def record_verdict(
    team_id: int,
    viewer: Subject | None,
    window_id: uuid.UUID,
    verdict: FlagWindowVerdictInput,
    now: datetime,
) -> FlagWindow:
    """Closes the suspicious window with the verdict. Raises `FlagWindowNotFound` for a window of another team or of a
    flag the caller may not read, and `FlagWindowNotSuspicious` for a window that is not waiting for a verdict."""
    with transaction.atomic():
        row = (
            _visible_windows(team_id, viewer)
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


def _visible_windows(team_id: int, viewer: Subject | None) -> QuerySet[FlagObservationWindow]:
    """The windows of the flags that `viewer` may read. A window holds the targeting config of its flag, so a viewer
    that object-level access control denies a flag must not see its windows. None skips the check, for the service
    credentials that the access rules cannot evaluate."""
    rows = FlagObservationWindow.objects.for_team(team_id)
    if viewer is None:
        return rows
    flags = filter_queryset(
        FeatureFlag.objects_including_soft_deleted.filter(team_id=team_id),
        resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id),
        subject=viewer,
        include_all_if_admin=True,
    )
    return rows.filter(feature_flag_id__in=flags.values("id"))


def _window(row: FlagObservationWindow) -> FlagWindow:
    return FlagWindow(
        id=row.id,
        flag_id=row.feature_flag_id,
        flag_key=row.feature_flag.key,
        activity_log_id=row.activity_log_id,
        edited_at=row.edited_at,
        suspicious_at=row.suspicious_at,
        score=row.score,
        config_before=_without_payloads(row.config_before),
        config_after=_without_payloads(row.config_after),
    )


def _without_payloads(config: dict[str, Any]) -> dict[str, Any]:
    # The stored config copies the flag filters whole, so it holds the payloads, and the payloads of a flag with
    # encrypted payloads as ciphertext. The flags API redacts them, and the scout needs no payload to judge an edit.
    filters = config.get("filters")
    if not isinstance(filters, dict):
        return config
    return {**config, "filters": {key: value for key, value in filters.items() if key != "payloads"}}
