from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from posthog.oauth_provenance import get_oauth_access_token

from ..facade.contracts import RunCaller
from ..facade.run_scope_hooks import run_installation_allowlist


def request_run_installation_allowlist(request: Request) -> list[str] | None:
    """The allowlist for the sandbox token a request authenticated with. None for any other caller."""
    access_token = get_oauth_access_token(request)
    sandbox_task_id = getattr(access_token, "sandbox_task_id", None)
    token_id = getattr(access_token, "id", None)
    if sandbox_task_id is None or token_id is None:
        return None
    return run_installation_allowlist(sandbox_task_id, str(token_id))


def request_run_caller(request: Request, team_id: int) -> RunCaller | None:
    """The run behind the sandbox token a request authenticated with. None for any other caller."""
    sandbox_task_id = getattr(get_oauth_access_token(request), "sandbox_task_id", None)
    user_id = getattr(request.user, "id", None)
    if sandbox_task_id is None or not isinstance(user_id, int):
        return None
    return RunCaller(team_id=team_id, user_id=user_id, sandbox_task_id=str(sandbox_task_id))


class DenyRunWithConnectionSelection(BasePermission):
    """For a view that lists the person's connections beyond the ones a run selected."""

    message = "This run can only use the connections it selected."

    def has_permission(self, request: Request, view: object) -> bool:
        return request_run_installation_allowlist(request) is None
