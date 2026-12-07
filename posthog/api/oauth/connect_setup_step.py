from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from urllib.parse import urlparse
from uuid import UUID

from django.utils import timezone

from posthog.api.oauth.mcp_resource_scopes import is_trusted_posthog_mcp_resource
from posthog.exceptions_capture import capture_exception
from posthog.helpers.oauth_pending_connection import PendingOAuthConnection
from posthog.models.oauth import OAuthRefreshToken, proxy_callbacks_on_host_of
from posthog.models.team.team import Team
from posthog.models.user import OnboardingSkippedReason, User
from posthog.ph_client import get_feature_flag_or_none
from posthog.utils import FlagIdentity, flag_identity

OAUTH_CONNECT_SETUP_STEP_FLAG = "oauth-connect-setup-step"
OAUTH_CONNECT_SETUP_TAB_FLAG = "oauth-connect-setup-tab"

# An older connector signup who starts another connection also carries the pending connection cookie.
NEW_SIGNUP_WINDOW = timedelta(hours=24)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_WEB_SCHEMES = frozenset({"http", "https"})
# These pages pass the authorization code on to the editor's own URL scheme.
_APP_SCHEME_FORWARDERS = frozenset({"https://vscode.dev/redirect", "https://insiders.vscode.dev/redirect"})


# pinned: the consent page reads these values from `oauth_connect_setup_tab`
class SetupTabPlacement(StrEnum):
    NEW_TAB = "new_tab"
    SAME_TAB = "same_tab"


def redirects_to_web(redirect_uri: str | None) -> bool:
    # A command line client waits on its loopback redirect for a few minutes from the start of the login, so the step
    # could make it time out. An app with a custom URL scheme has no known wait, so it is left out too.
    if not redirect_uri:
        return False
    parsed = urlparse(redirect_uri)
    return parsed.scheme == "https" and (parsed.hostname or "") not in _LOOPBACK_HOSTS


def is_setup_step_candidate(
    *,
    connects_posthog_mcp: bool,
    redirects_to_web: bool,
    impersonated: bool,
    client_id: str,
    pending_connection_client_id: str | None,
    onboarding_skipped_reason: str | None,
    signup_organization_id: UUID | None,
    current_organization_id: UUID | None,
    date_joined: datetime,
    now: datetime,
) -> bool:
    return (
        connects_posthog_mcp
        and redirects_to_web
        and not impersonated
        # The browser can set the pending connection cookie, so it may only narrow who sees this optional step.
        and pending_connection_client_id == client_id
        and onboarding_skipped_reason == OnboardingSkippedReason.CONNECTOR
        and signup_organization_id is not None
        and signup_organization_id == current_organization_id
        and now - date_joined <= NEW_SIGNUP_WINDOW
    )


def _organization_completed_a_connection(organization_id: UUID) -> bool:
    # Only a grant or a partner provisioning issues a refresh token. PostHog also mints bare access tokens for its own
    # server-side use, so an access token does not show that an application connected. First-party applications are
    # PostHog's own surfaces.
    return OAuthRefreshToken.objects.filter(
        user__organization_membership__organization_id=organization_id,
        application__is_first_party=False,
    ).exists()


def setup_tab_placement(redirect_uri: str, registered_redirect_uris: Sequence[str]) -> SetupTabPlacement:
    # A browser shows its "Open <app>?" prompt only while that tab is in front, so a flow that can end on an app's own
    # URL scheme keeps the setup options in its tab. The region proxy can send the browser to any URI the app registered.
    destinations = registered_redirect_uris if proxy_callbacks_on_host_of(redirect_uri) else [redirect_uri]
    if redirect_uri in _APP_SCHEME_FORWARDERS or any(urlparse(uri).scheme not in _WEB_SCHEMES for uri in destinations):
        return SetupTabPlacement.SAME_TAB
    return SetupTabPlacement.NEW_TAB


def is_desktop_browser(user_agent: str | None) -> bool:
    if not user_agent:
        return False
    from user_agents import parse  # noqa: PLC0415 — keeps the heavy dep off the import path

    return parse(user_agent).is_pc


def _setup_flag_identity(
    user: User,
    *,
    client_id: str,
    pending_connection_cookie: str | None,
    resource: str | None,
    redirect_uri: str | None,
    impersonated: bool,
) -> FlagIdentity | None:
    organization_id = user.current_organization_id
    pending_connection = PendingOAuthConnection.from_cookie_value(pending_connection_cookie)
    if organization_id is None or not is_setup_step_candidate(
        connects_posthog_mcp=resource is not None and is_trusted_posthog_mcp_resource(resource),
        redirects_to_web=redirects_to_web(redirect_uri),
        impersonated=impersonated,
        client_id=client_id,
        pending_connection_client_id=pending_connection.client_id if pending_connection else None,
        onboarding_skipped_reason=user.onboarding_skipped_reason,
        signup_organization_id=user.onboarding_skipped_organization_id,
        current_organization_id=organization_id,
        date_joined=user.date_joined,
        now=timezone.now(),
    ):
        return None
    # A person invited into an organization that already sends events has nothing to set up.
    if Team.objects.filter(organization_id=organization_id, ingested_event=True).exists():
        return None
    if _organization_completed_a_connection(organization_id):
        return None
    return flag_identity(user, user.team, user.organization)


def _evaluate_flag_locally(flag: str, identity: FlagIdentity) -> str | bool | None:
    # Local evaluation keeps the consent page off the network, and a flag it cannot decide shows nothing.
    return get_feature_flag_or_none(
        flag,
        identity.distinct_id,
        groups=identity.groups,
        person_properties=identity.person_properties,
        group_properties=identity.group_properties,
        only_evaluate_locally=True,
    )


def _connect_setup_context(
    user: User,
    *,
    client_id: str,
    pending_connection_cookie: str | None,
    resource: str | None,
    redirect_uri: str | None,
    registered_redirect_uris: Sequence[str],
    user_agent: str | None,
    impersonated: bool,
) -> dict[str, object]:
    identity = _setup_flag_identity(
        user,
        client_id=client_id,
        pending_connection_cookie=pending_connection_cookie,
        resource=resource,
        redirect_uri=redirect_uri,
        impersonated=impersonated,
    )
    if identity is None:
        return {}
    # Evaluating a flag sends its experiment exposure, so each flag runs only for people its experiment can enroll.
    setup_step_variant = _evaluate_flag_locally(OAUTH_CONNECT_SETUP_STEP_FLAG, identity)
    if setup_step_variant == "test":
        return {"oauth_connect_setup_step": True}
    # An organization the setup step experiment enrolled stays in that experiment only. The setup tab is untried in
    # mobile and in-app browsers, where a second tab could take the place of the page the app waits on.
    if setup_step_variant or redirect_uri is None or not is_desktop_browser(user_agent):
        return {}
    if _evaluate_flag_locally(OAUTH_CONNECT_SETUP_TAB_FLAG, identity) != "test":
        return {}
    return {"oauth_connect_setup_tab": setup_tab_placement(redirect_uri, registered_redirect_uris).value}


def connect_setup_step_context(
    user: User,
    *,
    client_id: str,
    pending_connection_cookie: str | None,
    resource: str | None,
    redirect_uri: str | None,
    registered_redirect_uris: Sequence[str],
    user_agent: str | None,
    impersonated: bool,
) -> dict[str, object]:
    try:
        return _connect_setup_context(
            user,
            client_id=client_id,
            pending_connection_cookie=pending_connection_cookie,
            resource=resource,
            redirect_uri=redirect_uri,
            registered_redirect_uris=registered_redirect_uris,
            user_agent=user_agent,
            impersonated=impersonated,
        )
    except Exception as error:
        capture_exception(
            error,
            {
                "feature_flags": [OAUTH_CONNECT_SETUP_STEP_FLAG, OAUTH_CONNECT_SETUP_TAB_FLAG],
                "oauth_client_id": client_id,
                "organization_id": user.current_organization_id,
            },
        )
        return {}
