"""Server-side analytics for report actions.

`SignalReportAction` keeps one row per (report, user, action type) so the scout inactivity
sweep has a cheap consumption fact. That upsert overwrites the earlier `last_at`, so it cannot
show engagement history: weekly active readers, repeat opens over time, or actions from API,
MCP and Slack callers that never fire the client `Inbox report opened` event. Capture one
event per recorded action after the row commits, with the acting person on it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django.db import transaction

import structlog
import posthoganalytics

from posthog.event_usage import groups
from posthog.models.team.team import Team
from posthog.models.user import User

logger = structlog.get_logger(__name__)

REPORT_ACTION_RECORDED_EVENT = "signals_report_action_recorded"


def _capture_report_action_recorded(
    *,
    team_id: int,
    report_ids: Sequence[str],
    user_id: int,
    action_type: str,
    surface: str | None,
) -> None:
    """Best-effort capture; a failed lookup or capture never fails the request that recorded the action."""
    report_ids = list(dict.fromkeys(report_ids))
    if not report_ids:
        return
    try:
        team = Team.objects.filter(pk=team_id).select_related("organization").first()
        user = User.objects.filter(pk=user_id).only("id", "uuid", "distinct_id").first()
        if team is None or user is None:
            logger.info(
                "signals.report_action_event_skipped",
                reason="team_or_user_missing",
                team_id=team_id,
                user_id=user_id,
                action_type=action_type,
            )
            return

        base_properties: dict[str, Any] = {
            "team_id": team_id,
            "action_type": action_type,
            "user_uuid": str(user.uuid),
            "user_distinct_id": user.distinct_id,
        }
        if surface is not None:
            base_properties["surface"] = surface
        distinct_id = user.distinct_id or str(user.uuid)
        for report_id in report_ids:
            posthoganalytics.capture(
                event=REPORT_ACTION_RECORDED_EVENT,
                distinct_id=distinct_id,
                properties={**base_properties, "report_id": report_id},
                groups=groups(team.organization, team),
            )
    except Exception:
        logger.warning(
            "signals.report_action_event_failed",
            team_id=team_id,
            user_id=user_id,
            action_type=action_type,
            report_count=len(report_ids),
            exc_info=True,
        )


def schedule_report_action_recorded(
    *,
    team_id: int,
    report_ids: Sequence[str],
    user_id: int,
    action_type: str,
    surface: str | None = None,
) -> None:
    """Capture the action event after the surrounding transaction commits, if any."""
    report_ids = [str(report_id) for report_id in report_ids]
    if not report_ids:
        return
    transaction.on_commit(
        lambda: _capture_report_action_recorded(
            team_id=team_id,
            report_ids=report_ids,
            user_id=user_id,
            action_type=str(action_type),
            surface=str(surface) if surface is not None else None,
        )
    )
