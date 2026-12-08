from typing import cast
from urllib.parse import parse_qs, urlencode

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest
from django.utils.crypto import get_random_string

import requests
import structlog
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied

from posthog.api.github_callback import state
from posthog.api.github_callback.install_requests import record_install_request, requested_installation_approved
from posthog.api.github_callback.types import (
    FinishResult,
    FlowKind,
    GitHubAuthorizeState,
    github_app_install_url,
    github_oauth_redirect_uri,
    is_valid_github_installation_id,
)
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, github_request
from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.ip_restrictions import enforce_ip_restrictions
from posthog.models import Team, User
from posthog.models.integration import GitHubInstallationAccessFetchError, GitHubIntegration
from posthog.models.user_integration import (
    UserIntegration,
    refresh_user_github_installation_access,
    user_github_integration_from_installation,
)

logger = structlog.get_logger(__name__)


def _github_state_token(state_raw: str) -> str:
    state_params = parse_qs(state_raw)
    return state_params["token"][0] if "token" in state_params else state_raw


def finish_personal(request: HttpRequest) -> FinishResult:
    """Complete personal GitHub App install or OAuth flows."""
    user = cast(User, request.user)
    connect_from_value: str | None = None
    next_url_value: str | None = None

    def _error(reason: str) -> FinishResult:
        logger.warning("github_link: redirecting with error", reason=reason, user_id=user.id)
        return FinishResult(
            redirect_kind="personal_finish", connect_from=connect_from_value, next_url=next_url_value, error=reason
        )

    code = request.GET.get("code")
    state_raw = request.GET.get("state")

    if not state_raw:
        return _error("missing_params")

    token = _github_state_token(state_raw)
    authorize_state = state.load_authorize_state(token, user_id=user.id)
    if authorize_state is None:
        return _error("invalid_state")

    team: Team | None = None
    if authorize_state.flow.creates_team_integration:
        team_id = authorize_state.team_id
        if team_id is None:
            return _error("invalid_state")
        team = user.teams.select_related("organization").filter(id=team_id).first()
        if team is None:
            return _error("insufficient_permissions")
        existing_integration = IntegrationManager.github.oauth.find(
            team.id, external_id=str(authorize_state.installation_id)
        )
        has_required_access = (
            state.has_team_management_access(user, team)
            if existing_integration is not None
            else state.has_team_membership_access(user, team)
        )
        if not has_required_access:
            return _error("insufficient_permissions")
        try:
            enforce_ip_restrictions(request, user, organization_id=str(team.organization_id))
        except DRFPermissionDenied as error:
            raise PermissionDenied(str(error.detail)) from error

    if state.consume_authorize_state(token, user_id=user.id) is None:
        return _error("invalid_state")

    connect_from_value = authorize_state.connect_from
    next_url_value = authorize_state.personal_finish_next_url
    flow = authorize_state.flow
    installation_ids: list[str] = []
    redirect_uri = github_oauth_redirect_uri() if flow.is_oauth_redirect else None

    if request.GET.get("setup_action") == "request" and not request.GET.get("installation_id"):
        # Not an org owner: GitHub only requested approval instead of installing. It still
        # sends an OAuth `code` when the App asks for user authorization on install, so this
        # has to be checked before the code branches. Same code the team flow surfaces, so
        # the desktop treats both paths as one pending state.
        record_install_request(user, code, redirect_uri=redirect_uri)
        return _error("github_install_pending")

    if not code:
        # GitHub omits the OAuth `code` when the App is already installed on the
        # account: the install URL returns a setup update (installation_id, no code)
        # instead of a fresh-install authorization. Bounce through OAuth-discover to
        # mint a code, then link the installation(s) the user can already access.
        if flow == FlowKind.PERSONAL_INSTALL and request.GET.get("installation_id"):
            oauth_url = state.build_oauth_discover_authorize_url(
                user_id=user.id,
                originating_organization_id=authorize_state.originating_organization_id,
                connect_from=connect_from_value,
                next_url=next_url_value,
                flow_id=authorize_state.flow_id,
            )
            return FinishResult(redirect_kind="oauth_url", oauth_url=oauth_url)
        return _error("missing_params")

    match flow:
        case FlowKind.PERSONAL_OAUTH:
            installation_id = authorize_state.installation_id
            if not installation_id:
                return _error("missing_params")
            if not IntegrationManager.github.oauth.exists(
                team_ids=user.teams.values_list("id", flat=True), external_id=str(installation_id)
            ):
                return _error("invalid_installation")
            installation_ids = [installation_id]
        case FlowKind.TEAM_OAUTH:
            installation_id = authorize_state.installation_id
            if not installation_id:
                return _error("missing_params")
            if authorize_state.team_id is None:
                return _error("invalid_state")
            installation_ids = [installation_id]
        case FlowKind.OAUTH_DISCOVER:
            pass
        case _:
            installation_id = request.GET.get("installation_id")
            if not installation_id:
                return _error("missing_params")
            installation_ids = [installation_id]

    if flow.is_oauth_redirect:
        authorization = GitHubIntegration.github_user_from_code(code, redirect_uri=redirect_uri)
    else:
        authorization = GitHubIntegration.github_user_from_code(code)
    if authorization is None:
        return _error("exchange_failed")

    if flow.discovers_installations:
        try:
            # Identity-blind: user OAuth token, metered against the user's budget, not an installation's.
            response = github_request(
                "GET",
                "/user/installations",
                source="integration",
                headers={"Authorization": f"Bearer {authorization.access_token}"},
                params={"per_page": 100},
                timeout=10,
                priority=Priority.CRITICAL,
            )
            if response.status_code != 200:
                logger.warning("github_link: failed to list user installations", status_code=response.status_code)
                raise requests.RequestException(f"Unexpected status {response.status_code} listing user installations")
            installations = response.json().get("installations", [])
            installation_ids = []
            if isinstance(installations, list):
                for installation in installations:
                    if isinstance(installation, dict) and installation.get("id") is not None:
                        installation_ids.append(str(installation["id"]))
        except requests.RequestException:
            return _error("installation_fetch_failed")
        if not installation_ids:
            token = get_random_string(48)
            state_query = urlencode({"token": token, "source": "user_integration"})
            state.store_unified_authorize_state(
                GitHubAuthorizeState(
                    token=token,
                    flow=FlowKind.PERSONAL_INSTALL,
                    originating_organization_id=authorize_state.originating_organization_id,
                    flow_id=authorize_state.flow_id,
                    user_id=user.id,
                    connect_from=connect_from_value,
                    next_url=next_url_value,
                ),
            )
            return FinishResult(
                redirect_kind="oauth_url",
                oauth_url=github_app_install_url(state_query),
            )

    for installation_id in installation_ids:
        if not is_valid_github_installation_id(installation_id):
            return _error("invalid_installation_id")

    for installation_id in installation_ids:
        installation_id = str(installation_id)
        if not flow.discovers_installations:
            require_installation_owner = (
                flow.creates_team_integration
                and team is not None
                and not state.installation_linked_in_accessible_project(user, installation_id, team.organization_id)
                and not requested_installation_approved(user, installation_id, authorization.gh_id)
            )
            try:
                has_access = GitHubIntegration.verify_user_installation_access(
                    installation_id, authorization.access_token, require_installation_owner=require_installation_owner
                )
            except (requests.RequestException, GitHubEgressBudgetExhausted):
                logger.warning(
                    "github_link: installation ownership check failed",
                    installation_id=installation_id,
                    user_id=user.id,
                    exc_info=True,
                )
                return _error("installation_verify_failed")
            if not has_access:
                logger.warning(
                    "github_link: user does not have access to installation",
                    installation_id=installation_id,
                    user_id=user.id,
                )
                return _error(
                    "installation_owner_required" if require_installation_owner else "installation_not_authorized"
                )

        try:
            installation_access = GitHubIntegration.fetch_installation_access(installation_id)
        except GitHubInstallationAccessFetchError as exc:
            if exc.code == "installation_fetch_failed":
                logger.warning("github_link: failed to fetch installation info", exc_info=True)
            return _error(exc.code)

        user_github_integration_from_installation(
            user,
            installation_access,
            authorization,
            originating_organization_id=authorize_state.originating_organization_id,
        )

    if flow.creates_team_integration and authorize_state.team_id is not None:
        installation_id = str(installation_ids[0])
        try:
            team_integration: IntegrationRecord = GitHubIntegration.integration_from_installation_id(
                installation_id, authorize_state.team_id, user
            )
        except (GitHubInstallationAccessFetchError, requests.RequestException):
            logger.warning(
                "github_link: failed to create team integration",
                installation_id=installation_id,
                team_id=authorize_state.team_id,
                exc_info=True,
            )
            return _error("integration_create_failed")

        team_integration = IntegrationManager.github.oauth.update(
            team_integration.team_id,
            team_integration.id,
            config_patch={"connecting_user_github_login": authorization.gh_login},
        )

        return FinishResult(
            redirect_kind="team_oauth_success",
            next_url=authorize_state.next_url,
            installation_id=installation_id,
            integration_id=str(team_integration.id),
        )

    return FinishResult(redirect_kind="personal_finish", connect_from=connect_from_value, next_url=next_url_value)


def finish_personal_setup_update(request: HttpRequest) -> FinishResult:
    """Refresh a personal UserIntegration after GitHub installation settings change."""
    user = cast(User, request.user)
    installation_id = request.GET.get("installation_id")

    def _error(reason: str) -> FinishResult:
        logger.warning("github_link: personal setup update failed", reason=reason, user_id=user.id)
        return FinishResult(redirect_kind="personal_finish", connect_from=None, error=reason)

    if not is_valid_github_installation_id(installation_id):
        return _error("invalid_installation_id")

    installation_id = str(installation_id)
    try:
        integration = UserIntegration.objects.get(
            user=user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id=installation_id,
        )
    except UserIntegration.DoesNotExist:
        return _error("invalid_installation")

    try:
        installation_access = GitHubIntegration.fetch_installation_access(installation_id)
    except GitHubInstallationAccessFetchError as exc:
        if exc.code == "installation_fetch_failed":
            logger.warning(
                "github_link: failed to refresh installation after update",
                installation_id=installation_id,
                user_id=user.id,
                exc_info=True,
            )
        return _error(exc.code)

    refresh_user_github_installation_access(integration, installation_access)

    # Burn the pending authorize state so a repeated GitHub setup-URL ping within
    # the 5-minute TTL doesn't re-run the refresh.
    pending_token = cache.get(state.unified_authorize_pending_cache_key(user.id))
    if pending_token:
        state.consume_authorize_state(str(pending_token), user_id=user.id)

    return FinishResult(redirect_kind="personal_finish", connect_from=None)
