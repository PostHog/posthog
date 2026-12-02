from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from django.db import DatabaseError
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

if TYPE_CHECKING:
    from posthog.models import Team, User


@frozen
class AgentFileAccess:
    type: str
    ref: str
    viewed_at: datetime
    view_days: tuple[date, ...]


@frozen
class AgentHistory:
    accesses: tuple[AgentFileAccess, ...] = ()
    checked_at: datetime | None = None


def get_agent_history(team: Team, user: User, *, surface: str = "web") -> AgentHistory:
    from posthog.models.file_system.file_system_view_log import VIEW_DAYS_KEPT, FileSystemAgentViewLog

    team_id = team.parent_team_id or team.id
    checked_at = timezone.now()
    rows = (
        FileSystemAgentViewLog.objects.for_team(team_id, canonical=True)
        .filter(
            team_id=team_id,
            user_id=user.id,
            surface=surface,
            viewed_at__gte=checked_at - timedelta(days=VIEW_DAYS_KEPT),
        )
        .order_by("-viewed_at", "type", "ref")
        .values_list("type", "ref", "viewed_at", "view_days")[:500]
    )
    try:
        accesses = tuple(
            AgentFileAccess(type=file_type, ref=ref, viewed_at=viewed_at, view_days=tuple(days or []))
            for file_type, ref, viewed_at, days in rows
        )
    except DatabaseError as error:
        capture_exception(error)
        return AgentHistory()
    return AgentHistory(accesses=accesses, checked_at=checked_at)
