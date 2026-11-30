from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Optional, cast
from uuid import UUID

from django.conf import settings
from django.db.models import Q
from django.http import HttpRequest
from django.utils import timezone

import posthoganalytics
from rest_framework.request import Request

from posthog.exceptions_capture import capture_exception
from posthog.models.activity_logging.model_activity import is_impersonated_session
from posthog.models.activity_logging.utils import ACTIVITY_LOG_CLIENT_HEADER
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_view_log import (
    FileSystemAgentViewLog,
    log_file_system_view,
    resolve_representation,
)
from posthog.models.user import User

CacheKey = tuple[int, str, str]
RequestLike = Request | HttpRequest
AGENT_RECENTS_FLAG = "today-agent-recents"
AGENT_RECENTS_RECORDING_FLAG = "today-agent-recents-recording"


def _agent_recents_flag(user: User, team_id: int, key: str) -> str | bool | None:
    if not user.distinct_id:
        return None
    try:
        return posthoganalytics.get_feature_flag(
            key,
            user.distinct_id,
            groups={"project": str(team_id)},
            send_feature_flag_events=False,
            only_evaluate_locally=True,
        )
    except Exception as error:
        capture_exception(error)
        return None


def agent_recents_variant(user: User, team_id: int) -> str | bool | None:
    return _agent_recents_flag(user, team_id, AGENT_RECENTS_FLAG)


def _record_agent_access(
    user: User, team_id: int, file_type: str, ref: str, surface: str, viewed_at: datetime | None = None
) -> None:
    FileSystemAgentViewLog.objects.for_team(team_id).update_or_create(
        team_id=team_id,
        user_id=user.id,
        type=file_type,
        ref=ref,
        defaults={"viewed_at": viewed_at or timezone.now(), "surface": surface},
    )


def log_api_agent_file_system_response(
    request: RequestLike,
    data: object,
    *,
    team_id: int,
    scope_object: str | None,
    object_ref: object = None,
) -> None:
    user = getattr(request, "user", None)
    if (
        not scope_object
        or not isinstance(user, User)
        or not user.is_authenticated
        or request.headers.get(ACTIVITY_LOG_CLIENT_HEADER, "").strip().lower() != "mcp"
        or is_impersonated_session(request)
    ):
        return
    if _agent_recents_flag(user, team_id, AGENT_RECENTS_RECORDING_FLAG) is not True:
        return
    if scope_object == "feature_flag" and isinstance(data, Mapping) and isinstance(data.get("results"), list):
        key = request.GET.get("key", "")
        matches = [
            row
            for row in data["results"]
            if isinstance(row, Mapping) and isinstance(row.get("key"), str) and row["key"].casefold() == key.casefold()
        ]
        exact = [row for row in matches if row["key"] == key]
        matches = exact or matches
        if not key or len(matches) != 1:
            return
        data = matches[0]
    ref = object_ref
    if ref is None and isinstance(data, Mapping):
        ref = data.get("short_id") or data.get("id")
    if not isinstance(ref, (str, int, UUID)):
        return
    entry = (
        FileSystem.objects.filter(team_id=team_id, ref=str(ref), shortcut=False)
        .filter(Q(type=scope_object) | Q(type__startswith=f"{scope_object}/"))
        .only("type", "ref", "surface")
        .first()
    )
    if entry is not None:
        _record_agent_access(user, team_id, entry.type, str(entry.ref), entry.surface or "web")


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
    if not isinstance(user, User) or not user.is_authenticated:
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
        if (
            representation.should_delete
            or _agent_recents_flag(user, resolved_team_id, AGENT_RECENTS_RECORDING_FLAG) is not True
        ):
            return
        _record_agent_access(
            user, resolved_team_id, representation.type, str(representation.ref), representation.surface, viewed_at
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
