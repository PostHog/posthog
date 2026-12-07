"""Backend OAuth views for the Slack user-identity link flow.

Two endpoints, both pure-backend (no SPA route). Mirrors the GitHub user-link
convention documented in ``posthog/api/github_callback/README.md``: per-user
OAuth callbacks live under ``/complete/<kind>-link/`` so the
``/integrations/<kind>/callback`` namespace stays reserved for the workspace
install routes the SPA owns.

* ``GET /complete/slack-link/start/``
  Entry point the user lands on from the Slack DM button or settings page.
  Login-gated, so an unauthenticated visitor is bounced through PostHog
  login and returns here with the invite token still in the URL. Validates
  the invite, then redirects to Slack to start the OAuth dance.

* ``GET /complete/slack-link/``
  Slack redirects here after the user authorizes. We exchange the code for a
  user token, call ``openid.connect.userInfo`` to learn the Slack user id
  + team, and upsert a ``UserIntegration(kind="slack")`` row pinning the
  Slack identity
  to the currently-logged-in PostHog user. On success we DM the user back in
  the original Slack thread (if we have channel + thread context) and bounce
  the browser tab back to Personal integrations with a success query param —
  matching how the GitHub link flow finishes.

The whole feature requires the workspace install to hold the identity scopes;
without them both views redirect to the settings page with
``?slack_link_error=flag_off`` so the user sees a clear toast instead of a 404.
"""

from typing import Any, cast
from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.http import require_GET

import structlog
import posthoganalytics

from posthog.api.github_callback.redirects import PERSONAL_INTEGRATIONS_SETTINGS_PATH
from posthog.event_usage import report_user_action
from posthog.models.integration import SlackIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration, user_slack_integration_from_identity
from posthog.views import login_required

from products.mcp_store.backend.facade.api import connect_slack_mcp_from_slack_link, slack_mcp_user_scopes
from products.slack_app.backend.analytics import alias_slack_user, capture_slack_event
from products.slack_app.backend.feature_flags import is_slack_app_oauth_enabled
from products.slack_app.backend.logic.onboarding.dispatch import request_onboarding
from products.slack_app.backend.logic.onboarding.invite_request import post_org_mismatch_message
from products.slack_app.backend.logic.onboarding.step import OnboardingContext
from products.slack_app.backend.logic.onboarding.work_focus import start_work_focus
from products.slack_app.backend.services.slack_user_oauth import (
    CallbackState,
    InviteToken,
    SignedStateFailure,
    SlackUserOAuthError,
    build_authorize_url,
    exchange_code,
)
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    get_team_workspace_integration,
)

logger = structlog.get_logger(__name__)

# pinned: analytics event names, renaming breaks dashboards
LINK_FAILED_EVENT = "slack app user link failed"
# The person got through the PostHog login or sign-up and goes on to the Slack consent screen. A click with no
# such event stopped at the login. One with it and no link or failure after stopped at the consent screen.
LINK_SIGNED_IN_EVENT = "slack app user link signed in"

# `PERSONAL_INTEGRATIONS_SETTINGS_PATH` is imported from the github_callback
# module so a future rename of the settings URL updates both providers'
# redirect targets in one move; the query-param convention
# (`<kind>_link_success=1` / `<kind>_link_error=<reason>`) is shared too.


def _callback_redirect_uri() -> str:
    base = settings.SITE_URL.rstrip("/")
    return f"{base}/complete/slack-link/"


def _settings_redirect(*, error: str | None = None) -> HttpResponseRedirect:
    """Bounce back to Personal integrations with a result query param.

    Success and error paths share the same destination; the difference is
    only the query param the frontend's ``afterMount`` reads to fire the
    success or error toast.
    """
    param = {"slack_link_error": error} if error else {"slack_link_success": "1"}
    return redirect(f"{PERSONAL_INTEGRATIONS_SETTINGS_PATH}?{urlencode(param)}")


def _link_failed(
    integration: WorkspaceIntegration,
    reason: str,
    *,
    slack_user_id: str | None = None,
    posthog_user: User | None = None,
    **props: object,
) -> HttpResponseRedirect:
    """Report a link attempt that got far enough to name a workspace, then bounce to settings.

    ``posthog_user`` keys the failure to the same distinct id a later success would use, so
    one person's linking funnel doesn't split across ids; pass it only once the state's
    session check has proven the requester initiated the flow, because before that
    ``request.user`` may be a victim of a forwarded callback URL.
    """
    capture_slack_event(
        integration, LINK_FAILED_EVENT, slack_user_id=slack_user_id, posthog_user=posthog_user, reason=reason, **props
    )
    return _settings_redirect(error=reason)


def _decode_failed(
    failure: SignedStateFailure, *, reason: str, expired_reason: str, posthog_user: User | None
) -> HttpResponseRedirect:
    """Report an invite token or callback state that did not decode, then bounce to settings.

    ``posthog_user`` follows the same rule as in ``_link_failed``. An expired token still names its
    workspace, so it gets the workspace properties too. A failure with neither a workspace nor a
    proven user is captured without a person.
    """
    if failure.cause == "expired":
        reason = expired_reason
    integration = (
        _load_workspace_integration(failure.posthog_team_id, failure.slack_team_id)
        if failure.posthog_team_id is not None and failure.slack_team_id is not None
        else None
    )
    properties = {"reason": reason, "cause": failure.cause}
    if integration is not None:
        return _link_failed(integration, reason, posthog_user=posthog_user, cause=failure.cause)
    if posthog_user is not None:
        report_user_action(posthog_user, LINK_FAILED_EVENT, properties)
    else:
        posthoganalytics.capture(
            distinct_id="slack_app_user_link",
            event=LINK_FAILED_EVENT,
            properties={**properties, "$process_person_profile": False},
        )
    return _settings_redirect(error=reason)


def _requester_if_initiator(request: HttpRequest, initiator_id: int | None) -> User | None:
    requester = cast(User, request.user)
    return requester if initiator_id == requester.id else None


def _load_workspace_integration(posthog_team_id: int, slack_team_id: str) -> WorkspaceIntegration | None:
    return get_team_workspace_integration(posthog_team_id, slack_team_id)


@require_GET
@login_required
def slack_user_link_authorize(request: HttpRequest) -> HttpResponse:
    """Validate the invite, then redirect to Slack OAuth.

    The user is necessarily authenticated by the time this runs (the
    ``login_required`` decorator handles the bounce). Bad / expired invites
    bounce back to the settings page with an error param instead of
    rendering a dead-end HTML page — the toast handler in
    ``personalIntegrationsLogic`` explains what went wrong in context.
    """
    invite = InviteToken.decode(request.GET.get("state", ""))
    if isinstance(invite, SignedStateFailure):
        # Opening an invite is what starts the flow as `request.user`, so the failure keys to them.
        return _decode_failed(
            invite, reason="invalid_invite", expired_reason="invite_expired", posthog_user=cast(User, request.user)
        )

    workspace_integration = _load_workspace_integration(invite.posthog_team_id, invite.slack_team_id)
    if workspace_integration is None:
        return _settings_redirect(error="workspace_not_found")

    if not is_slack_app_oauth_enabled(workspace_integration):
        return _settings_redirect(error="flag_off")

    posthog_user = cast(User, request.user)
    callback_state = CallbackState(
        slack_team_id=invite.slack_team_id,
        posthog_team_id=invite.posthog_team_id,
        posthog_user_id=posthog_user.id,
        slack_user_id=invite.slack_user_id,
        channel=invite.channel,
        thread_ts=invite.thread_ts,
        search_scopes=True,
    ).encode()

    try:
        authorize_url = build_authorize_url(
            redirect_uri=_callback_redirect_uri(),
            state=callback_state,
            slack_team_id=invite.slack_team_id,
            search_scopes=True,
            # The same token then connects the person's Slack MCP, so they see one consent screen.
            mcp_user_scopes=slack_mcp_user_scopes(invite.posthog_team_id, posthog_user.id),
        )
    except SlackUserOAuthError:
        logger.exception("slack_app_user_link_authorize_misconfigured")
        return _settings_redirect(error="not_configured")

    _report_signed_in(workspace_integration, invite.slack_user_id, posthog_user)
    return HttpResponseRedirect(authorize_url)


@require_GET
@login_required
def slack_user_link_callback(request: HttpRequest) -> HttpResponse:
    """Receive Slack's redirect, exchange the code, persist the link, and
    bounce back to Personal integrations.

    Re-checks login + feature flag at this end so a stale tab can't bypass
    either guard. The session-mismatch check below binds the callback to the
    PostHog user who started the flow (``state.posthog_user_id``) — without
    it, a leaked invite URL + Slack ``code`` (15-min lifetime) opened in a
    different user's browser would write the attacker's Slack identity to
    the victim's PostHog account.
    """
    slack_error = request.GET.get("error")
    if slack_error:
        return _slack_refused(request, slack_error)

    state = CallbackState.decode(request.GET.get("state", ""))
    if isinstance(state, SignedStateFailure):
        return _decode_failed(
            state,
            reason="invalid_state",
            expired_reason="state_expired",
            posthog_user=_requester_if_initiator(request, state.posthog_user_id),
        )

    workspace_integration = _load_workspace_integration(state.posthog_team_id, state.slack_team_id)
    if workspace_integration is None:
        return _settings_redirect(error="workspace_not_found")
    if not is_slack_app_oauth_enabled(workspace_integration):
        return _link_failed(workspace_integration, "flag_off", slack_user_id=state.slack_user_id)

    code = request.GET.get("code", "")
    if not code:
        return _link_failed(workspace_integration, "missing_code", slack_user_id=state.slack_user_id)

    try:
        identity = exchange_code(code=code, redirect_uri=_callback_redirect_uri(), search_scopes=state.search_scopes)
    except SlackUserOAuthError as exc:
        logger.warning("slack_app_user_link_callback_exchange_failed", error=str(exc))
        return _link_failed(workspace_integration, "exchange_failed", slack_user_id=state.slack_user_id)

    # Hard-bind to the workspace from the original invite: if the user
    # authorized in a different Slack workspace tab, refuse rather than
    # silently linking them to the wrong workspace.
    if identity.slack_team_id != state.slack_team_id:
        logger.warning(
            "slack_app_user_link_callback_team_mismatch",
            expected=state.slack_team_id,
            actual=identity.slack_team_id,
        )
        return _link_failed(workspace_integration, "team_mismatch", slack_user_id=identity.slack_user_id)

    # `state.slack_user_id` is informational — if the user clicks an invite
    # meant for a different person but authorizes as themselves, that's fine
    # (they're linking their own identity). We log the divergence so support
    # can spot a forwarded-button case.
    if state.slack_user_id is not None and identity.slack_user_id != state.slack_user_id:
        logger.info(
            "slack_app_user_link_callback_user_diverged_from_invite",
            invite_user=state.slack_user_id,
            authed_user=identity.slack_user_id,
        )

    # `request.user` is `User | AnonymousUser` to mypy even though
    # `@login_required` rules out the anonymous case at runtime; cast so the
    # factory's `user: User` signature is satisfied without an `assert`.
    posthog_user = cast(User, request.user)

    # CSRF guard: bind the link write to the same PostHog user who initiated
    # the flow. Without this, an attacker who completes their own OAuth dance
    # could send the resulting `?code=…&state=…` URL to a victim and have the
    # victim's browser write the *attacker's* Slack identity into the *victim's*
    # PostHog account — every subsequent @mention from the attacker would then
    # resolve as the victim. `org_mismatch` below catches cross-org cases but
    # not the same-org colleague case, so this check is the actual boundary.
    if state.posthog_user_id != posthog_user.id:
        logger.warning(
            "slack_app_user_link_callback_session_mismatch",
            state_posthog_user_id=state.posthog_user_id,
            request_posthog_user_id=posthog_user.id,
        )
        return _link_failed(workspace_integration, "session_mismatch", slack_user_id=identity.slack_user_id)

    # Refuse to write a link row for a PostHog user who isn't a member of
    # the workspace's org. The org-scope filter in `find_linked_posthog_user`
    # would already skip such rows at resolve time, but writing them anyway
    # would let anyone who got hold of a signed invite URL (forwarded DM,
    # screenshot, etc.) seed orphan rows on the workspace.
    if not _is_org_member(posthog_user, workspace_integration):
        logger.warning(
            "slack_app_user_link_callback_org_mismatch",
            posthog_user_id=posthog_user.id,
            posthog_team_id=workspace_integration.team_id,
            organization_id=workspace_integration.team.organization_id,
        )
        post_org_mismatch_message(workspace_integration, identity.slack_user_id, posthog_user)
        return _link_failed(
            workspace_integration, "org_mismatch", slack_user_id=identity.slack_user_id, posthog_user=posthog_user
        )

    link = user_slack_integration_from_identity(
        posthog_user,
        slack_user_id=identity.slack_user_id,
        slack_team_id=identity.slack_team_id,
        slack_team_name=identity.slack_team_name,
        slack_email_at_link=identity.slack_email,
        user_access_token=identity.user_access_token,
        user_refresh_token=identity.user_refresh_token,
        user_scopes=identity.user_scopes,
    )

    capture_slack_event(
        workspace_integration,
        "slack app user linked",
        slack_user_id=identity.slack_user_id,
        posthog_user=posthog_user,
    )
    alias_slack_user(workspace_integration, identity.slack_user_id, posthog_user)

    _post_link_success_followup(
        workspace_integration=workspace_integration,
        slack_user_id=identity.slack_user_id,
        channel=state.channel,
        thread_ts=state.thread_ts,
    )
    request_onboarding(workspace_integration, identity.slack_user_id, may_start=False)
    # A link started before every link asked for the search scopes has a token the Slack MCP cannot use.
    if state.search_scopes:
        _connect_slack_mcp(workspace_integration, posthog_user, link, identity.slack_user_id)
    # start_work_focus starts nothing without a working Slack MCP, because the agent reads Slack through it. So it
    # runs after the link connected one, and it also covers a Slack MCP that the person connected before.
    start_work_focus(workspace_integration, identity.slack_user_id)

    return _settings_redirect()


def _is_org_member(posthog_user: User, integration: WorkspaceIntegration) -> bool:
    return OrganizationMembership.objects.filter(
        user_id=posthog_user.id, organization_id=integration.team.organization_id
    ).exists()


def _capture_link_drop_off(integration: WorkspaceIntegration, event: str, slack_user_id: str | None, **props) -> None:
    """Report a step of an unfinished link under the Slack identity, never the PostHog user's.

    The Link account click records under the Slack identity, and ``alias_slack_user`` joins it to the PostHog
    user only after a successful link. A drop-off keyed to the PostHog user would split one person's funnel in
    two. The fresh context keeps the request's tags, such as the signed-in user's email, off the event, because
    nothing has verified yet that the browser user and the Slack user are the same person.
    """
    with posthoganalytics.new_context(fresh=True, capture_exceptions=False):
        capture_slack_event(integration, event, slack_user_id=slack_user_id, **props)


def _report_signed_in(integration: WorkspaceIntegration, slack_user_id: str | None, posthog_user: User) -> None:
    # Analytics only: a failed membership lookup must not block the redirect to Slack.
    try:
        in_workspace_org: bool | None = _is_org_member(posthog_user, integration)
    except Exception:
        logger.warning("slack_app_user_link_signed_in_membership_lookup_failed", exc_info=True)
        in_workspace_org = None
    _capture_link_drop_off(
        integration,
        LINK_SIGNED_IN_EVENT,
        slack_user_id,
        # False here means the callback refuses the link with org_mismatch after the consent screen.
        in_workspace_org=in_workspace_org,
        # A few minutes means the person signed up from the link, which makes a new organization for them.
        account_age_minutes=int((timezone.now() - posthog_user.date_joined).total_seconds() // 60),
    )


def _slack_refused(request: HttpRequest, slack_error: str) -> HttpResponseRedirect:
    """Slack redirects here with ``error`` when the person cancels the consent screen (``access_denied``).

    The error code goes to the settings page unchanged, because the frontend toast handler renders known codes
    with friendly copy and falls back to a generic message for anything else. The signature covers the state and
    not ``error``, so the failure is reported only when the requester started this flow, and an unknown code is
    reported as ``slack_oauth_error``.
    """
    redirect_response = _settings_redirect(error=slack_error)
    state = CallbackState.decode(request.GET.get("state", ""))
    if isinstance(state, SignedStateFailure) or _requester_if_initiator(request, state.posthog_user_id) is None:
        return redirect_response
    integration = _load_workspace_integration(state.posthog_team_id, state.slack_team_id)
    if integration is not None:
        reason = slack_error if slack_error == "access_denied" else "slack_oauth_error"
        _capture_link_drop_off(integration, LINK_FAILED_EVENT, state.slack_user_id, reason=reason)
    return redirect_response


def _connect_slack_mcp(
    integration: WorkspaceIntegration, posthog_user: User, link: UserIntegration, slack_user_id: str
) -> None:
    """Never raises, so the Slack MCP never fails the account link. The person can still connect it in PostHog."""
    # The link is an organization matter. The installation is a project write, so a member who cannot reach this
    # project gets the link and nothing in the project.
    if not OnboardingContext(integration=integration, slack_user_id=slack_user_id).has_project_access:
        return
    try:
        connected = connect_slack_mcp_from_slack_link(integration.team_id, posthog_user, slack_link_id=str(link.id))
    except Exception:
        logger.warning("slack_app_user_link_slack_mcp_connect_failed", exc_info=True)
        return
    if connected:
        # pinned: analytics event name, renaming breaks dashboards
        capture_slack_event(
            integration,
            "slack app slack mcp connected",
            slack_user_id=slack_user_id,
            posthog_user=posthog_user,
        )


def _post_link_success_followup(
    *,
    workspace_integration: WorkspaceIntegration,
    slack_user_id: str,
    channel: Any,
    thread_ts: Any,
) -> None:
    """Best-effort follow-up DM/thread message confirming the link. The user
    has already been bounced back to the settings page in their browser, so
    a Slack post failure is not surfaced — it's a nice-to-have for context,
    not a correctness requirement.
    """
    if not isinstance(channel, str) or not channel:
        return
    try:
        client = SlackIntegration(workspace_integration).client
        client.chat_postEphemeral(
            channel=channel,
            user=slack_user_id,
            thread_ts=thread_ts if isinstance(thread_ts, str) else None,
            text="✅ Your PostHog account is now linked. Mention me again and I'll route to you correctly.",
        )
    except Exception:
        logger.info(
            "slack_app_user_link_success_followup_failed",
            channel=channel,
            slack_user_id=slack_user_id,
            exc_info=True,
        )
