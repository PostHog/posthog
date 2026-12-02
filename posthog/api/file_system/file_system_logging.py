from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Optional, cast

from django.conf import settings
from django.db.models import Q
from django.http import HttpRequest

import posthoganalytics
from rest_framework.request import Request

from posthog.exceptions_capture import capture_exception
from posthog.models.activity_logging.model_activity import is_impersonated_session
from posthog.models.file_system.file_system_view_log import log_file_system_view, resolve_representation
from posthog.models.user import User

CacheKey = tuple[int, str, str]
RequestLike = Request | HttpRequest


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
    """Log a FileSystem view if the request represents an authenticated session."""

    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return

    if not _has_session_cookie(request):
        return

    if is_impersonated_session(request):
        return

    resolved = resolve_representation(obj, team_id=team_id)
    if resolved is None:
        return

    resolved_team_id, representation = resolved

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


AGENT_RECENTS_FLAG = "today-agent-recents"


def agent_recents_variant(user: User, team_id: int, *, send_exposure: bool = True) -> str | bool | None:
    if not user.distinct_id:
        return None
    try:
        return posthoganalytics.get_feature_flag(
            AGENT_RECENTS_FLAG,
            user.distinct_id,
            groups={"project": str(team_id)},
            send_feature_flag_events=send_exposure,
            only_evaluate_locally=True,
        )
    except Exception as error:
        capture_exception(error)
        return None


def log_api_agent_file_system_response(request: Request, data: object, *, team_id: int, scope_object: str) -> None:
    from posthog.auth import is_mcp_request
    from posthog.models.file_system.file_system import FileSystem
    from posthog.models.file_system.file_system_view_log import log_agent_file_system_view

    user = request.user
    if not isinstance(user, User) or not is_mcp_request(request) or is_impersonated_session(request):
        return
    if agent_recents_variant(user, team_id, send_exposure=False) not in ("control", "test"):
        return
    if not isinstance(data, Mapping):
        return
    if "results" in data:
        field = {"feature_flag": "key", "insight": "short_id"}.get(scope_object)
        key = request.query_params.get(field) if field else None
        if not field or not key or not isinstance(data["results"], list):
            return
        matches = [row for row in data["results"] if isinstance(row, Mapping) and row.get(field) == key]
        if len(matches) != 1:
            return
        data = matches[0]
    ref = data.get("short_id") or data.get("id")
    if isinstance(ref, bool) or not isinstance(ref, (str, int)):
        return
    entry = (
        FileSystem.objects.filter(team_id=team_id, ref=str(ref))
        .exclude(shortcut=True)
        .filter(Q(type=scope_object) | Q(type__startswith=f"{scope_object}/"))
        .only("type", "ref", "surface")
        .first()
    )
    if entry is not None:
        log_agent_file_system_view(
            user_id=user.id, team_id=team_id, file_type=entry.type, ref=str(entry.ref), surface=entry.surface or "web"
        )
