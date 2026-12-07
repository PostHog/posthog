from typing import Literal, cast
from uuid import uuid4

from django.http import HttpRequest, HttpResponseRedirect
from django.views.decorators.http import require_http_methods

from rest_framework.exceptions import ValidationError

from posthog.api.github_callback import personal_finish, redirects, state, team_services
from posthog.api.github_callback.types import CallbackContext, FinishResult, FlowKind, is_personal_github_setup_state
from posthog.auth import session_auth_required
from posthog.models import User
from posthog.models.integration.github_audit import GitHubAudit
from posthog.models.user_integration import UserIntegration
from posthog.views import login_required


def _parse_callback(request: HttpRequest, entry: Literal["setup_url", "oauth_redirect"]) -> CallbackContext:
    state_raw = request.GET.get("state")
    ctx = CallbackContext(
        entry=entry,
        resume_path=request.get_full_path(),
        installation_id=request.GET.get("installation_id"),
        setup_action=request.GET.get("setup_action") or None,
        code=request.GET.get("code") or None,
        state_raw=state_raw,
        github_error=request.GET.get("error"),
        github_error_description=request.GET.get("error_description"),
    )

    user = cast(User, request.user)
    ctx.authorize_state = state.callback_authorize_state(user.id, state_raw)
    if ctx.authorize_state is not None:
        ctx.flow = ctx.authorize_state.flow
        return ctx

    if entry == "setup_url" and is_personal_github_setup_state(state_raw):
        ctx.flow = FlowKind.PERSONAL_INSTALL
    elif entry == "setup_url" and ctx.setup_action == "update":
        if state.has_pending_personal_setup_update(user, ctx.installation_id):
            ctx.flow = FlowKind.PERSONAL_UPDATE

    return ctx


def _is_personal_github_setup_update(user: User, ctx: CallbackContext) -> bool:
    # When state was present and loaded, trust the flow it encodes. Only the explicit
    # personal-update flow should route here — any team-side flow (install, update,
    # oauth recovery) must fall through to finish_team_setup. The UserIntegration
    # fallback below only applies when state is missing (e.g. user opened GitHub
    # directly without going through PostHog UI).
    if ctx.flow is not None:
        return ctx.flow == FlowKind.PERSONAL_UPDATE
    if not ctx.installation_id:
        return False
    return UserIntegration.objects.filter(
        user=user,
        kind=UserIntegration.IntegrationKind.GITHUB,
        integration_id=str(ctx.installation_id),
    ).exists()


def _finish(http_request: HttpRequest, ctx: CallbackContext) -> FinishResult:
    user = http_request.user
    assert user.is_authenticated

    if ctx.github_error:
        error_code = "access_denied" if ctx.github_error == "access_denied" else "github_oauth_error"
        # Team-flow failures should land on the project page, not the personal page —
        # the user was trying to set up a team integration. State is still in cache at this point
        # (load_authorize_state is read-only), so we have the team_id and next_url to redirect with.
        if (
            ctx.flow in (FlowKind.TEAM_OAUTH, FlowKind.TEAM_INSTALL, FlowKind.TEAM_UPDATE)
            and ctx.authorize_state is not None
        ):
            return FinishResult(
                redirect_kind="team_setup",
                next_url=ctx.authorize_state.next_url,
                team_id=ctx.authorize_state.team_id,
                error=error_code,
            )
        # Trust the server-side cached flow over the mutable callback query string.
        if (
            (ctx.flow is not None and ctx.flow.is_personal)
            or ctx.entry == "oauth_redirect"
            or is_personal_github_setup_state(ctx.state_raw)
        ):
            return FinishResult(
                redirect_kind="personal_finish",
                connect_from=ctx.authorize_state.connect_from if ctx.authorize_state else None,
                next_url=ctx.authorize_state.personal_finish_next_url if ctx.authorize_state else None,
                error=error_code,
            )
        team_id, next_url = state.resolve_github_setup_callback_context(user, ctx.state_raw)
        return FinishResult(
            redirect_kind="team_setup",
            next_url=next_url,
            team_id=team_id,
            error=error_code,
        )

    # Trust the server-side cached flow over the mutable callback query string: a personal
    # state with `source=user_integration` stripped must never fall through to team setup.
    if ctx.flow is not None and ctx.flow.is_personal:
        if ctx.flow == FlowKind.PERSONAL_UPDATE:
            return personal_finish.finish_personal_setup_update(http_request)
        return personal_finish.finish_personal(http_request)

    # Team install/update flows complete via finish_team_setup even when GitHub returns
    # them to the OAuth callback URL — which it does when the App is already installed
    # (setup_action=update) or when "request user authorization during installation" is on.
    # Without this, the oauth_redirect branch below would hand the team flow to
    # finish_personal, which links the installation personally and never creates the team
    # Integration. (TEAM_OAUTH is intentionally completed by finish_personal.)
    if ctx.flow in (FlowKind.TEAM_INSTALL, FlowKind.TEAM_UPDATE):
        return team_services.finish_team_setup(http_request)

    if ctx.entry == "oauth_redirect" or is_personal_github_setup_state(ctx.state_raw):
        return personal_finish.finish_personal(http_request)

    if ctx.setup_action == "update" and ctx.installation_id and _is_personal_github_setup_update(user, ctx):
        return personal_finish.finish_personal_setup_update(http_request)

    return team_services.finish_team_setup(http_request)


def _audit_finish_failure(request: HttpRequest, ctx: CallbackContext, result: FinishResult) -> None:
    if not result.error:
        return
    origin = ctx.authorize_state
    GitHubAudit(
        organization_id=origin.originating_organization_id if origin else None, user=cast(User, request.user)
    ).record(
        "setup_failed",
        flow_id=str(origin.flow_id if origin else uuid4()),
        callback_type=ctx.entry,
        failure_category=result.error,
    )


def _finish_with_audit(request: HttpRequest, ctx: CallbackContext) -> FinishResult:
    try:
        result = _finish(request, ctx)
    except ValidationError as exc:
        origin = ctx.authorize_state
        GitHubAudit(
            organization_id=origin.originating_organization_id if origin else None, user=cast(User, request.user)
        ).record(
            "setup_failed",
            flow_id=str(origin.flow_id if origin else uuid4()),
            callback_type=ctx.entry,
            failure_category=exc.get_codes(),
        )
        raise
    _audit_finish_failure(request, ctx, result)
    return result


@require_http_methods(["GET"])
@login_required
def github_setup_callback(request: HttpRequest) -> HttpResponseRedirect:
    """GitHub App Setup URL — team finish or personal install."""
    ctx = _parse_callback(request, "setup_url")
    result = _finish_with_audit(request, ctx)
    return redirects.redirect_from_finish_result(result)


@require_http_methods(["GET"])
@session_auth_required
def github_oauth_callback(request: HttpRequest) -> HttpResponseRedirect:
    """GitHub User OAuth redirect_uri — personal and team-oauth recovery flows."""
    ctx = _parse_callback(request, "oauth_redirect")
    result = _finish_with_audit(request, ctx)
    return redirects.redirect_from_finish_result(result)
