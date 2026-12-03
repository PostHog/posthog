from typing import cast
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.crypto import get_random_string

from rest_framework.exceptions import (
    PermissionDenied as DRFPermissionDenied,
    ValidationError as DRFValidationError,
)

from posthog.api.github_callback import state as github_callback_state
from posthog.api.github_callback.types import FlowKind, GitHubAuthorizeState, github_oauth_authorize_url
from posthog.ip_restrictions import enforce_ip_restrictions
from posthog.models.user import User

_CONNECT_REDIRECT_ALLOWED_KINDS = {"github", "slack", "linear"}
# Surfaces allowed to start a connect flow and be returned to afterwards (see
# posthog/api/github_callback/types.py APP_CONNECT_FROM_VALUES, plus Slack). `mcp` is the
# link the PostHog MCP hands to a person chatting with an assistant.
_CONNECT_REDIRECT_ALLOWED_SURFACES = {"posthog_code", "posthog_mobile", "slack", "mcp", "oauth_setup_step"}


def integration_connect_redirect(request: HttpRequest, kind: str) -> HttpResponse:
    """Login-gated entry point for starting an integration OAuth connect from an external surface
    (a Slack message, the desktop app, etc.). Wrapped in ``login_required`` so unauthenticated users
    are bounced to login and resume here, then redirected into the existing ``integrations/authorize``
    flow with a ``connect_from``-tagged return page. ``next`` is constructed internally (never taken
    from the query) so this can't be used as an open redirect."""
    if kind not in _CONNECT_REDIRECT_ALLOWED_KINDS:
        return HttpResponse("Unsupported integration kind", status=400)
    connect_from = request.GET.get("connect_from", "")
    if connect_from not in _CONNECT_REDIRECT_ALLOWED_SURFACES:
        return HttpResponse("Unsupported connect_from", status=400)
    project_id = request.GET.get("project_id") or getattr(request.user, "current_team_id", None)
    if not project_id or not str(project_id).isdigit():
        return HttpResponse("Missing or invalid project_id", status=400)

    next_path = "/account-connected/{}-integration?{}".format(
        kind, urlencode({"provider": kind, "project_id": project_id, "connect_from": connect_from})
    )
    if request.GET.get("discover") == "1":
        return _github_discover_redirect(request, kind, int(project_id), connect_from, next_path)
    authorize_url = "/api/projects/{}/integrations/authorize/?{}".format(
        project_id, urlencode({"kind": kind, "next": next_path})
    )
    return HttpResponseRedirect(authorize_url)


def _github_discover_redirect(
    request: HttpRequest, kind: str, project_id: int, connect_from: str, next_path: str
) -> HttpResponse:
    if kind != "github":
        return HttpResponse("Finding an existing installation is only supported for GitHub", status=400)
    user = cast(User, request.user)
    team = user.teams.filter(id=project_id).first()
    if team is None:
        return HttpResponse("Project not found", status=404)
    try:
        enforce_ip_restrictions(request, user, organization_id=str(team.organization_id))
    except DRFPermissionDenied as error:
        raise PermissionDenied(str(error.detail)) from error

    token = get_random_string(48)
    github_callback_state.store_unified_authorize_state(
        GitHubAuthorizeState(
            token=token,
            flow=FlowKind.OAUTH_DISCOVER,
            user_id=user.id,
            originating_organization_id=team.organization_id,
            connect_from=connect_from,
            next_url=next_path,
        ),
    )
    try:
        oauth_url = github_oauth_authorize_url(urlencode({"token": token, "source": "user_integration"}))
    except DRFValidationError:
        return HttpResponse("GitHub is not configured on this instance", status=400)
    return HttpResponseRedirect(oauth_url)
