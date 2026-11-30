from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, cast

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone

import posthoganalytics
from rest_framework.request import Request

from posthog.exceptions_capture import capture_exception
from posthog.models.activity_logging.model_activity import is_impersonated_session
from posthog.models.activity_logging.utils import ACTIVITY_LOG_CLIENT_HEADER
from posthog.models.file_system.file_system_view_log import (
    FileSystemAgentViewLog,
    log_file_system_view,
    resolve_representation,
)
from posthog.models.user import User

CacheKey = tuple[int, str, str]
RequestLike = Request | HttpRequest
AGENT_RECENTS_FLAG = "today-agent-recents"


def agent_recents_variant(user: User, team_id: int) -> str | bool | None:
    try:
        return posthoganalytics.get_feature_flag(
            AGENT_RECENTS_FLAG,
            user.distinct_id,
            groups={"project": str(team_id)},
            send_feature_flag_events=False,
            only_evaluate_locally=True,
        )
    except Exception as error:
        capture_exception(error)
        return None


def _has_session_cookie(request: RequestLike) -> bool:
    try:
        cookies = request.COOKIES
    except AttributeError:
        return False

    return settings.SESSION_COOKIE_NAME in cookies and bool(cookies[settings.SESSION_COOKIE_NAME])


def log_api_file_system_view(
    request: RequestLike,
    obj: Any,
    *,
    viewed_at: Optional[datetime] = None,
    team_id: Optional[int] = None,
) -> None:
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return

    if (
        not _has_session_cookie(request)
        and request.headers.get(ACTIVITY_LOG_CLIENT_HEADER, "").strip().lower() != "mcp"
    ):
        return

    if is_impersonated_session(request):
        return

    resolved = resolve_representation(obj, team_id=team_id)
    if resolved is None:
        return

    resolved_team_id, representation = resolved

    if request.headers.get(ACTIVITY_LOG_CLIENT_HEADER, "").strip().lower() == "mcp":
        if representation.should_delete or agent_recents_variant(user, resolved_team_id) not in {"control", "test"}:
            return
        FileSystemAgentViewLog.objects.for_team(resolved_team_id).update_or_create(
            team_id=resolved_team_id,
            user_id=user.id,
            type=representation.type,
            ref=str(representation.ref),
            defaults={"viewed_at": viewed_at or timezone.now(), "surface": representation.surface},
        )
        return

    logged_views = cast(Optional[set[CacheKey]], getattr(request, "_file_system_logged_views", None))
    if logged_views is None:
        logged_views = cast(set[CacheKey], set())
        request._file_system_logged_views = logged_views  # type: ignore

    cache_key: CacheKey = (resolved_team_id, representation.type, str(representation.ref))
    if cache_key in logged_views:
        return

    logged_views.add(cache_key)

    log_file_system_view(
        user=user,
        obj=representation,
        team_id=resolved_team_id,
        viewed_at=viewed_at,
    )
