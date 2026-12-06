"""Personal Settings → Personal integrations: manage the user's own GitHub integrations.

A ``UserIntegration`` (kind=github) stores the user's own GitHub App installation
plus user-to-server tokens. This gives the user independent repo access at the
personal level, separate from any team-level ``Integration``.

A user may have multiple GitHub integrations (one per GitHub App installation),
allowing coverage of repos across personal accounts and multiple organisations.

Login management is fully handled by ``UserSocialAuth`` (python-social-auth) and
is not controlled here.
"""

import os
from typing import Any, cast
from urllib.parse import urlencode

from django.utils.http import url_has_allowed_host_and_scheme

import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle

from posthog.api.github_callback import state as github_callback_state
from posthog.api.github_callback.personal_state import list_user_github_app_installations
from posthog.api.github_callback.types import (
    APP_CONNECT_FROM_VALUES,
    PERSONAL_INTEGRATIONS_SETTINGS_PATH,
    FlowKind,
    GitHubAuthorizeState,
    github_app_install_url,
    github_app_install_url_shareable,
    github_oauth_authorize_url,
)
from posthog.api.integration import (
    GITHUB_INSTALLATION_STATUS_CHOICES,
    GitHubBranchesQuerySerializer,
    GitHubBranchesResponseSerializer,
    GitHubReposQuerySerializer,
    GitHubReposRefreshResponseSerializer,
    GitHubReposResponseSerializer,
    external_page_links,
    github_rate_limited_response,
    github_repos_page,
    validate_github_repository_name,
)
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.scope_resolution import state_dependent_view
from posthog.api.user_integration_codex import (
    UserCodexConnectRequestSerializer,
    UserCodexIntegrationSerializer,
    connect_codex_integration,
    disconnect_codex_integration,
    ensure_codex_connect_enabled,
    ensure_not_sandbox_request,
    get_codex_integration,
)
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.ip_restrictions import enforce_ip_restrictions, get_ip_blocked_organization_ids
from posthog.models.integration import GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS, GitHubIntegrationError
from posthog.models.integration.github_audit import GitHubAudit
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.user_integration import (
    NEEDS_REAUTHORIZATION_Q,
    GitHubInstallRequest,
    ReauthorizationRequired,
    UserGitHubIntegration,
    UserIntegration,
    revoke_slack_user_token,
)
from posthog.permissions import (
    APIScopePermission,
    TimeSensitiveActionPermission,
    get_request_reachable_organization_ids,
)
from posthog.rate_limit import CodexConnectUserThrottle, UserAuthenticationThrottle
from posthog.user_permissions import UserPermissions
from posthog.utils import is_relative_url

from products.slack_app.backend.feature_flags import is_slack_app_oauth_enabled
from products.slack_app.backend.services.slack_user_oauth import build_invite_url

logger = structlog.get_logger(__name__)


class UserGitHubAccountSerializer(serializers.Serializer):
    type = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="GitHub account type for the installation (e.g. User or Organization).",
    )
    name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="GitHub login or organization name tied to the installation.",
    )


class UserGitHubIntegrationItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="PostHog UserIntegration row id.")
    kind = serializers.CharField(help_text="Integration kind; always `github` for this API.")
    installation_id = serializers.CharField(help_text="GitHub App installation id.")
    repository_selection = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Repository selection mode from GitHub (e.g. selected or all).",
    )
    account = UserGitHubAccountSerializer(
        required=False,
        allow_null=True,
        help_text="Installation account metadata from GitHub.",
    )
    github_login = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="The connected user's own GitHub login (distinct from the installation account).",
    )
    uses_shared_installation = serializers.BooleanField(
        help_text="True when this installation id matches a team-level GitHub integration on the active project.",
    )
    installation_shared = serializers.BooleanField(
        help_text=(
            "Whether any other PostHog project or personal connection references the same App installation. "
            "When false, disconnecting this integration also uninstalls the GitHub App from the connected "
            "account or organization."
        ),
    )
    installation_status = serializers.ChoiceField(
        choices=GITHUB_INSTALLATION_STATUS_CHOICES,
        help_text=(
            "`unavailable` means the App was uninstalled or suspended on GitHub and PostHog can no longer "
            "mint tokens for it; `connected` otherwise."
        ),
    )
    needs_reauthorization = serializers.BooleanField(
        help_text=(
            "True when GitHub rejected the stored credentials and PostHog dropped them. The installation is "
            "still on GitHub, but PostHog cannot act as the user until they authorize it again."
        ),
    )
    needs_reauthorization_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the stored credentials stopped working, or null while they still work.",
    )
    created_at = serializers.DateTimeField(help_text="When this integration row was created.")


class UserGitHubIntegrationListResponseSerializer(serializers.Serializer):
    results = UserGitHubIntegrationItemSerializer(
        many=True,
        help_text="GitHub personal integrations for the authenticated user.",
    )


class UserGitHubPrepareCallbackRequestSerializer(serializers.Serializer):
    installation_id = serializers.CharField(help_text="GitHub App installation id being managed on github.com.")


class UserGitHubLinkStartRequestSerializer(serializers.Serializer):
    team_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Optional team/project id (e.g. PostHog Desktop); web UI uses the session's current team.",
    )
    connect_from = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional client hint (e.g. posthog_code) for return routing after OAuth.",
    )
    discover = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Sign in with GitHub and link the installations the account can already access, instead of opening "
            "GitHub's install page. That page never returns to PostHog for an account that already has the App "
            "installed. When the account can access no installation, the flow continues to the install page."
        ),
    )
    next = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2048,
        help_text="Relative path on this site to return to after linking. Only used with `discover`.",
    )

    def validate_next(self, value: str) -> str:
        if value and not (is_relative_url(value) and url_has_allowed_host_and_scheme(value, allowed_hosts=None)):
            raise serializers.ValidationError("next must be a relative path on this site.")
        return value


class UserGitHubLinkStartResponseSerializer(serializers.Serializer):
    install_url = serializers.CharField(
        help_text="URL to open in the browser to install or authorize the GitHub App for this user.",
    )
    connect_flow = serializers.CharField(
        help_text="OAuth or install flow used for this GitHub connection.",
    )


class GitHubInstallRequestItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="PostHog GitHubInstallRequest row id.")
    github_login = serializers.CharField(
        allow_blank=True,
        help_text="GitHub login the install was requested under. Blank if it could not be resolved.",
    )
    status = serializers.ChoiceField(
        choices=GitHubInstallRequest.Status.choices,
        help_text=(
            "`pending` while waiting on an org owner's approval, `approved` once the installation webhook "
            "confirms it, `unidentified` when the requesting GitHub account could not be resolved. Approval "
            "can't be detected for an unidentified request, so the user has to start the connect flow again."
        ),
    )
    installation_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="GitHub App installation id, set once the request is approved.",
    )
    account_login = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="GitHub organization or user login the installation was approved under, once known.",
    )
    account_type = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="GitHub account type (`Organization` or `User`) the installation was approved under, once known.",
    )
    requested_at = serializers.DateTimeField(help_text="When the install approval was requested.")
    resolved_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When an org owner approved the request.",
    )


class GitHubInstallRequestListResponseSerializer(serializers.Serializer):
    results = GitHubInstallRequestItemSerializer(
        many=True,
        help_text="The user's GitHub App install-approval requests, newest first.",
    )
    install_url = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Shareable GitHub App install URL with no PostHog session state, for an org owner who needs to "
            "approve the install. Null when the GitHub App is not configured on this instance."
        ),
    )


class UserSlackIntegrationItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="PostHog UserIntegration row id.")
    kind = serializers.CharField(help_text="Integration kind; always `slack` for this API.")
    slack_user_id = serializers.CharField(help_text="Slack user id this PostHog account is linked to.")
    slack_team_id = serializers.CharField(help_text="Slack workspace (team) id the link belongs to.")
    slack_team_name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Slack workspace display name as of link time.",
    )
    slack_email_at_link = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Slack email at the time of linking. Stored for support; not consulted at resolve time.",
    )
    created_at = serializers.DateTimeField(help_text="When this link was first created.")


class UserSlackIntegrationListResponseSerializer(serializers.Serializer):
    results = UserSlackIntegrationItemSerializer(
        many=True,
        help_text="Slack identity links for the authenticated user.",
    )


class UserSlackLinkStartRequestSerializer(serializers.Serializer):
    """Settings-initiated link can target a specific PostHog team + Slack workspace.

    Both are optional — when omitted we fall back to the user's ``current_team``
    and that team's first Slack ``Integration`` (mirrors ``github_start`` for
    the simple case). The frontend passes both explicitly once it has the
    linkable-workspace list and the user has picked a workspace.
    """

    team_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Optional team/project id to link against; defaults to the user's current team.",
    )
    slack_team_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Specific Slack workspace id to link against, scoped to the team. Disambiguates when one team has multiple Slack integrations (rare).",
    )


class UserSlackLinkStartResponseSerializer(serializers.Serializer):
    install_url = serializers.CharField(
        help_text="URL to open in the browser to start the Sign-in-with-Slack flow.",
    )


class UserSlackLinkableWorkspaceItemSerializer(serializers.Serializer):
    posthog_team_id = serializers.IntegerField(help_text="PostHog team/project id owning the Slack workspace install.")
    posthog_team_name = serializers.CharField(help_text="PostHog team/project name, for display in a picker.")
    posthog_organization_name = serializers.CharField(
        help_text="PostHog organization name owning the team, for picker disambiguation.",
    )
    slack_team_id = serializers.CharField(help_text="Slack workspace (team) id.")
    slack_team_name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Slack workspace display name as known by PostHog.",
    )


class UserSlackLinkableWorkspaceListResponseSerializer(serializers.Serializer):
    results = UserSlackLinkableWorkspaceItemSerializer(
        many=True,
        help_text="Slack workspaces the user could link to but hasn't yet.",
    )


@extend_schema(extensions={"x-product": "core"})
class UserIntegrationViewSet(viewsets.GenericViewSet):
    """`/api/users/@me/integrations/` — manage the user's personal GitHub integrations."""

    # Only these actions read organization-owned installs; their targets are resolved inside the action.
    _ip_restrictions_use_view_scope = frozenset({"github_start", "slack_start", "slack_linkable"})

    scope_object = "user"
    required_scopes: list[str] | None = None
    scope_object_read_actions = [
        "list",
        "retrieve",
        "github_repos",
        "github_branches",
        "github_install_requests",
        "slack_linkable",
        "codex",
    ]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "github_start",
        "github_prepare_callback",
        "github_destroy",
        "github_repos_refresh",
        "github_install_requests_destroy",
        "slack_start",
        "slack_destroy",
        "codex_connect",
        "codex_destroy",
    ]

    authentication_classes = [OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, TimeSensitiveActionPermission]
    # Refreshing the cached repository list and dismissing a pending install request change no access.
    time_sensitive_exclude_actions = ["github_repos_refresh", "github_install_requests_destroy"]
    http_method_names = ["get", "post", "delete"]
    serializer_class = UserGitHubIntegrationItemSerializer

    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        if self.action == "codex_connect":
            throttles.append(CodexConnectUserThrottle())
        return throttles

    def handle_exception(self, exc: Exception) -> Response:
        # Personal-GitHub actions (repos, branches, refresh) raise the same egress
        # GitHubRateLimitError as the team integration endpoints — same 429 mapping.
        if isinstance(exc, GitHubRateLimitError):
            return github_rate_limited_response(exc)
        if isinstance(exc, ReauthorizationRequired):
            exc = exceptions.PermissionDenied("Your GitHub connection has expired. Reconnect GitHub in settings.")
        return super().handle_exception(exc)

    def _get_user(self) -> User:
        """Resolve the target user from the nested ``parent_lookup_uuid`` (same rules as ``UserViewSet``)."""
        request_user = cast(User, self.request.user)
        uuid_param = self.kwargs.get("parent_lookup_uuid")
        if uuid_param is None:
            return request_user
        if uuid_param == "@me":
            return request_user
        if not request_user.is_staff:
            raise exceptions.PermissionDenied(
                "As a non-staff user you're only allowed to access the `@me` user instance."
            )
        if get_request_reachable_organization_ids(self.request) is not None:
            raise exceptions.PermissionDenied(
                "A token limited to some organizations or projects can only access the `@me` user instance."
            )
        user = User.objects.filter(uuid=uuid_param, is_active=True).first()
        if user is None:
            raise exceptions.NotFound()
        return user

    def _get_connected_github_integration(self, installation_id: str) -> UserIntegration:
        # A flagged row still holds the installation token, but its owner's GitHub authorization is gone.
        integration = (
            UserIntegration.objects.filter(user=self._get_user(), kind="github", integration_id=installation_id)
            .exclude(NEEDS_REAUTHORIZATION_Q)
            .first()
        )
        if integration is None:
            raise exceptions.NotFound("No GitHub integration found for this installation.")
        return integration

    def _team_github_installation_ids(self, user: User) -> set[str]:
        """Installation IDs for the current team's GitHub integrations (for ``uses_shared_installation``)."""
        team = user.current_team
        if team is None:
            return set()

        installation_ids: set[str] = set()
        for ti in IntegrationManager.github.oauth.list(team.id):
            if ti.integration_id:
                installation_ids.add(str(ti.integration_id))
        return installation_ids

    @extend_schema(
        summary="List the user's personal integrations of a given kind",
        parameters=[
            OpenApiParameter(
                name="kind",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["github", "slack"],
                description="Integration kind to list. Defaults to `github` for back-compat with mobile and the Code SDK, which call this endpoint without a query param and expect GitHub-shaped items.",
            ),
        ],
        responses={200: UserGitHubIntegrationListResponseSerializer},
    )
    def list(self, request: Request, **_kwargs) -> Response:
        """Return the authenticated user's personal integrations of a given
        ``kind`` (``github`` or ``slack``).

        The response shape varies per kind because the underlying ``UserIntegration``
        rows carry different identity fields — GitHub rows expose
        ``installation_id`` / ``account`` / ``uses_shared_installation``; Slack
        rows expose ``slack_user_id`` / ``slack_team_id`` / ``slack_team_name``.
        Kind-specific destroy and start actions remain split so their distinct
        semantics (e.g. Slack's lack of "uninstall on last reference") stay
        explicit at the URL layer.

        Default of ``kind=github`` is load-bearing: mobile (``apps/mobile/...``)
        and the Code SDK (``packages/api-client/...``) both call this endpoint
        without a query param today and rely on receiving GitHub rows.
        """
        user = self._get_user()
        kind = request.query_params.get("kind") or "github"
        if kind not in {"github", "slack"}:
            raise exceptions.ValidationError(f"Unsupported integration kind: {kind!r}")

        # Single query and single pass — each row picks its own serializer
        # off `integration.kind`. Today the query is filtered to one kind so
        # the loop only sees that one shape, but the per-row dispatch keeps
        # the door open for dropping the kind default and returning github
        # + slack rows side-by-side in one response.
        integrations = list(UserIntegration.objects.filter(user=user, kind=kind).order_by("created_at"))
        # Only compute the github-specific lookups when there could be github rows in the
        # response; for `kind=slack` these would be unused DB roundtrips on every settings page load.
        team_installation_ids: set[str] = set()
        reference_counts: dict[str, int] = {}
        if kind == "github":
            team_installation_ids = self._team_github_installation_ids(user)
            # One grouped lookup for the whole page instead of a count pair per row, so
            # `installation_shared` stays a fixed two queries however many rows there are.
            reference_counts = UserGitHubIntegration.installation_reference_counts(
                {integration.integration_id for integration in integrations if integration.integration_id}
            )
        results: list[dict[str, Any]] = []
        for integration in integrations:
            if integration.kind == "github":
                UserGitHubIntegration(
                    integration, source="user_integrations_api", priority=Priority.NORMAL
                ).ensure_account_name()
                results.append(
                    _serialize_github_integration(
                        integration,
                        team_integration_installation_ids=team_installation_ids,
                        installation_reference_counts=reference_counts,
                    )
                )
            elif integration.kind == "slack":
                results.append(_serialize_slack_integration(integration))
        return Response({"results": results})

    @extend_schema(
        summary="Disconnect a personal GitHub integration",
        responses={204: OpenApiResponse(description="Integration removed.")},
    )
    @action(methods=["DELETE"], detail=False, url_path=r"github/(?P<installation_id>\d+)")
    def github_destroy(self, request: Request, installation_id: str, **_kwargs) -> Response:
        """Remove a specific GitHub installation by its installation_id."""
        user = self._get_user()
        integration = UserIntegration.objects.filter(user=user, kind="github", integration_id=installation_id).first()
        if integration is None:
            raise exceptions.NotFound("No GitHub integration found for this installation.")

        audit = GitHubAudit.personal(integration, user)
        remaining = UserGitHubIntegration.installation_reference_count(
            installation_id, exclude_user_integration_id=integration.id
        )
        audit.record("disconnect_started", last_reference=remaining == 0)
        try:
            outcome = (
                UserGitHubIntegration.uninstall_app_installation_status(installation_id)
                if remaining == 0
                else "skipped"
            )
            audit.record("uninstall_completed", outcome=outcome)
        except Exception as e:
            capture_exception(e)
            audit.record("uninstall_completed", outcome="failed", failure_type=type(e).__name__)
        try:
            integration.delete()
        except Exception as exc:
            audit.record("disconnect_failed", stage="personal_deletion", failure_type=type(exc).__name__)
            raise
        audit.record("credential_deleted", after_commit=True, reason="personal_disconnect")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="List repositories for a personal GitHub installation",
        parameters=[GitHubReposQuerySerializer],
        responses={200: GitHubReposResponseSerializer},
    )
    @action(methods=["GET"], detail=False, url_path=r"github/(?P<installation_id>\d+)/repos")
    def github_repos(self, request: Request, installation_id: str, **_kwargs) -> Response:
        """List repositories accessible to a specific GitHub installation (paginated, cached)."""
        query_serializer = GitHubReposQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        integration = self._get_connected_github_integration(installation_id)

        return Response(
            github_repos_page(
                request,
                UserGitHubIntegration(integration, source="user_integrations_api", priority=Priority.CRITICAL),
                query_serializer.validated_data,
            )
        )

    @extend_schema(
        summary="Refresh repositories for a personal GitHub installation",
        request=None,
        responses={200: GitHubReposRefreshResponseSerializer},
    )
    @action(methods=["POST"], detail=False, url_path=r"github/(?P<installation_id>\d+)/repos/refresh")
    def github_repos_refresh(self, request: Request, installation_id: str, **_kwargs) -> Response:
        """Refresh repositories accessible to a specific GitHub installation."""
        integration = self._get_connected_github_integration(installation_id)

        github = UserGitHubIntegration(integration, source="user_integrations_api", priority=Priority.CRITICAL)
        try:
            repositories = github.sync_repository_cache(
                min_refresh_interval_seconds=GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS
            )
        except GitHubIntegrationError as err:
            if not github.installation_unavailable():
                capture_exception(err)
                raise exceptions.ValidationError(
                    "Unable to refresh GitHub repositories. Please check integration settings and try again."
                ) from err
            repositories = github.list_all_cached_repositories(allow_refresh=False)
        return Response(
            {
                "repositories": repositories,
                "installation_status": "unavailable" if github.installation_unavailable() else "connected",
            }
        )

    @extend_schema(
        summary="List branches for a personal GitHub installation repository",
        parameters=[GitHubBranchesQuerySerializer],
        responses={200: GitHubBranchesResponseSerializer},
    )
    @action(methods=["GET"], detail=False, url_path=r"github/(?P<installation_id>\d+)/branches")
    def github_branches(self, request: Request, installation_id: str, **_kwargs) -> Response:
        """List branches for a repository accessible to a personal GitHub installation."""
        params = GitHubBranchesQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        repo: str = params.validated_data["repo"]
        search: str = params.validated_data["search"]
        limit: int = params.validated_data["limit"]
        offset: int = params.validated_data["offset"]

        validate_github_repository_name(repo)

        integration = self._get_connected_github_integration(installation_id)

        github = UserGitHubIntegration(integration, source="github_branch_picker", priority=Priority.CRITICAL)
        if not github.user_can_open_repository(repo):
            raise exceptions.NotFound("Repository not found for this GitHub connection.")
        branches, default_branch, has_more = github.list_cached_branches(
            repo,
            search=search,
            limit=limit,
            offset=offset,
        )

        next_offset = offset + limit if has_more else None
        return Response(
            {
                "branches": branches,
                "default_branch": default_branch,
                "has_more": has_more,
                **external_page_links(request, offset=offset, limit=limit, next_offset=next_offset),
            }
        )

    @extend_schema(
        summary="List the user's GitHub install-approval requests",
        responses={200: GitHubInstallRequestListResponseSerializer},
    )
    @action(methods=["GET"], detail=False, url_path="github/install_requests")
    def github_install_requests(self, request: Request, **_kwargs) -> Response:
        """Return the requesting user's GitHub App install-approval requests, newest first.

        This is the durable server-side "awaiting org owner approval" state (see
        ``posthog.models.user_integration.GitHubInstallRequest``), distinct from the in-flight
        connect spinner, which never touches this table.
        """
        user = self._get_user()
        install_requests = GitHubInstallRequest.objects.filter(user=user).order_by("-requested_at")
        results = [
            {
                "id": install_request.id,
                "github_login": install_request.github_login,
                "status": install_request.status,
                "installation_id": install_request.installation_id,
                "account_login": install_request.account_login,
                "account_type": install_request.account_type,
                "requested_at": install_request.requested_at,
                "resolved_at": install_request.resolved_at,
            }
            for install_request in install_requests
        ]
        try:
            install_url: str | None = github_app_install_url_shareable()
        except exceptions.ValidationError:
            install_url = None
        return Response({"results": results, "install_url": install_url})

    @extend_schema(
        summary="Dismiss a GitHub install-approval request",
        responses={204: OpenApiResponse(description="Request dismissed.")},
    )
    @action(methods=["DELETE"], detail=False, url_path=r"github/install_requests/(?P<request_id>[0-9a-fA-F-]{36})")
    def github_install_requests_destroy(self, request: Request, request_id: str, **_kwargs) -> Response:
        """Delete one of the requesting user's install-approval requests, whatever its status.

        User-facing bookkeeping only: a later connect attempt records a fresh row.
        """
        user = self._get_user()
        deleted, _ = GitHubInstallRequest.objects.filter(user=user, id=request_id).delete()
        if not deleted:
            raise exceptions.NotFound("No GitHub install request found.")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @state_dependent_view(only_without_body_team=True)
    @extend_schema(
        summary="Start GitHub personal integration linking",
        request=UserGitHubLinkStartRequestSerializer,
        responses={200: UserGitHubLinkStartResponseSerializer},
    )
    @action(
        methods=["POST"],
        detail=False,
        url_path="github/start",
        throttle_classes=[UserAuthenticationThrottle],
    )
    def github_start(self, request: Request, **_kwargs) -> Response:
        """Start GitHub linking: either full App install or OAuth-only (user-to-server).

        ``**_kwargs`` absorbs ``parent_lookup_uuid`` from the nested
        ``/api/users/{uuid}/integrations/`` router (same pattern as ``local_evaluation``
        under projects).

        Usually returns ``install_url`` pointing at ``/installations/new`` so the
        user can pick any GitHub org (new or already connected).  GitHub's install
        page handles both cases: orgs where the app is installed show "Configure"
        (no admin needed), orgs where it isn't show "Install" (needs admin).

        **OAuth fast path:** when the current project already has a team-level
        GitHub installation, and the user has no ``UserIntegration`` for that
        installation yet, we skip the org picker and redirect straight to
        ``/login/oauth/authorize`` so the user only authorizes themselves.
        ``connect_from`` is preserved for first-party clients so they return to
        the originating client immediately.

        **Discover:** with ``discover``, skip the install page. The user signs in
        with GitHub, PostHog links every installation that account can access,
        and the browser returns to ``next``.

        In every case the response key is ``install_url`` for compatibility with callers.
        """
        from django.utils.crypto import get_random_string

        token = get_random_string(48)
        state = urlencode({"token": token, "source": "user_integration"})
        user = self._get_user()
        team = _resolve_team_for_github_start(user, self.request)
        connect_from = request.data.get("connect_from")
        # team_id stays with _resolve_team_for_github_start, which accepts the empty string some callers send.
        options = UserGitHubLinkStartRequestSerializer(
            data={key: request.data[key] for key in ("discover", "next") if key in request.data}
        )
        options.is_valid(raise_exception=True)

        if options.validated_data["discover"]:
            return _oauth_discover_response(
                user, team, connect_from, next_url=options.validated_data.get("next") or None, choose_account=True
            )

        if fast_path_response := _attempt_app_oauth_fast_path(user, team, token, state, connect_from):
            return fast_path_response

        if connect_from in APP_CONNECT_FROM_VALUES and _team_github_installation_id(team) is None:
            return _oauth_discover_response(user, team, connect_from)

        # If the user already has linked integrations, check whether there are
        # any GitHub App installations they haven't linked yet. If everything
        # accessible is already linked, there's nothing to add.
        has_unlinked = _has_unlinked_github_installations(user)
        if has_unlinked is False:
            raise exceptions.ValidationError(
                "All GitHub App installations accessible to your account are already linked."
            )

        github_callback_state.store_unified_authorize_state(
            GitHubAuthorizeState(
                token=token,
                flow=FlowKind.PERSONAL_INSTALL,
                user_id=user.id,
                connect_from=str(connect_from) if connect_from else None,
                # The resolved team can be a Desktop-selected project outside the current organization.
                originating_organization_id=team.organization_id if team else None,
            ),
        )
        return Response(
            {
                "install_url": github_app_install_url(state),
                "connect_flow": "app_install",
            }
        )

    @extend_schema(
        request=UserGitHubPrepareCallbackRequestSerializer, responses={204: OpenApiResponse(description="No content")}
    )
    @action(methods=["POST"], detail=False, url_path="github/prepare_callback")
    def github_prepare_callback(self, request: Request, **_kwargs) -> Response:
        """Seed personal GitHub manage callback state before opening installation settings on GitHub."""
        serializer = UserGitHubPrepareCallbackRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        installation_id = str(serializer.validated_data["installation_id"])
        user = self._get_user()
        token = os.urandom(33).hex()
        github_callback_state.store_unified_authorize_state(
            GitHubAuthorizeState(
                token=token,
                flow=FlowKind.PERSONAL_UPDATE,
                user_id=user.id,
                installation_id=installation_id,
                next_url=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
            ),
        )
        return Response(status=204)

    @extend_schema(
        summary="List Slack workspaces this user could link to",
        responses={200: UserSlackLinkableWorkspaceListResponseSerializer},
    )
    @action(methods=["GET"], detail=False, url_path="slack/linkable_workspaces")
    def slack_linkable(self, request: Request, **_kwargs) -> Response:
        """Return Slack workspaces in the user's organizations that they have
        not yet linked. The settings UI uses this list to decide whether to
        show a "Link my Slack account" button (non-empty list) and what to
        offer in the picker when several are connectable.
        """
        user = self._get_user()
        org_ids = set(user.organization_memberships.values_list("organization_id", flat=True))
        if not org_ids:
            return Response({"results": []})

        already_linked_slack_team_ids = set(
            UserIntegration.objects.filter(
                user=user,
                kind=UserIntegration.IntegrationKind.SLACK,
            ).values_list("config__slack_team_id", flat=True)
        )

        teams_by_id = {
            team.id: team
            for team in Team.objects.filter(organization_id__in=org_ids)
            .exclude(organization_id__in=get_ip_blocked_organization_ids(request))
            .select_related("organization")
        }
        candidates = [
            integration
            for integration in IntegrationManager.slack.oauth.list_across_teams(
                CrossTeamFilter(team_ids=tuple(teams_by_id))
            )
            if integration.integration_id not in already_linked_slack_team_ids
        ]

        # Skip projects the user can't actually access (private project, no role
        # via access-control, etc.). Without the per-team check, an org member
        # would see Slack workspace IDs + project names for every project in
        # their orgs — including private ones their `effective_membership_level`
        # is `None` for. Using per-team `effective_membership_level` rather than
        # `user.teams` mirrors `resolve_user_for_workspace` and dodges the
        # `Organization.first()`-feature-flags quirk that gates `user.teams`.
        permissions = UserPermissions(user=user)

        results: list[dict[str, Any]] = []
        for integration in candidates:
            team = teams_by_id[integration.team_id]
            if permissions.team(team).effective_membership_level is None:
                continue
            # Scope check per workspace so an install that can't resolve identities
            # doesn't show up in another org's picker.
            if not is_slack_app_oauth_enabled(integration):
                continue
            # `(config or {}).get("team", {})` doesn't defend against an explicit
            # ``config["team"] = None`` — dict.get returns the literal None
            # rather than the default — so we coerce defensively before the
            # second `.get("name")`.
            team_block = (integration.config or {}).get("team") or {}
            results.append(
                {
                    "posthog_team_id": integration.team_id,
                    "posthog_team_name": team.name,
                    "posthog_organization_name": team.organization.name,
                    "slack_team_id": integration.integration_id,
                    "slack_team_name": team_block.get("name"),
                }
            )
        return Response({"results": results})

    @state_dependent_view(only_without_body_team=True)
    @extend_schema(
        summary="Start Slack identity link from settings",
        request=UserSlackLinkStartRequestSerializer,
        responses={200: UserSlackLinkStartResponseSerializer},
    )
    @action(methods=["POST"], detail=False, url_path="slack/start", throttle_classes=[UserAuthenticationThrottle])
    def slack_start(self, request: Request, **_kwargs) -> Response:
        """Mint a Sign-in-with-Slack invite URL initiated from settings, without
        Slack-DM context. The returned URL takes the user through PostHog login
        (already satisfied here), then to Slack OAuth, then back to our callback
        which writes the ``UserIntegration`` row.

        Without body params, falls back to the user's ``current_team`` and that
        team's first Slack ``Integration`` — works when there's exactly one
        linkable workspace. With ``team_id`` + ``slack_team_id``, links against
        the exact pair (what the frontend uses when a picker is shown).

        Refuses if the target team has no matching Slack workspace, if the
        feature flag is off for the workspace, or if the user is already linked
        to it.
        """
        user = self._get_user()
        team = _resolve_team_for_github_start(user, request)
        if team is None:
            raise exceptions.ValidationError("No team available for this user.")

        # If the caller specifies a Slack workspace explicitly, honor it (this
        # is the picker path). Otherwise pick the first Slack integration on
        # the resolved team (the simple "Link my Slack account" path).
        body: Any = request.data if isinstance(request.data, dict) else {}
        slack_team_id_hint = body.get("slack_team_id")
        workspace = IntegrationManager.slack.oauth.find(
            team.id, external_id=str(slack_team_id_hint) if slack_team_id_hint else None
        )
        if workspace is None:
            raise exceptions.ValidationError(
                "This project has no Slack workspace connected. Ask an admin to install the Slack app first."
            )

        if not is_slack_app_oauth_enabled(workspace):
            raise exceptions.PermissionDenied("Slack identity linking is not enabled for this organization.")

        if UserIntegration.objects.filter(
            user=user,
            kind=UserIntegration.IntegrationKind.SLACK,
            config__slack_team_id=workspace.integration_id,
        ).exists():
            raise exceptions.ValidationError("You're already linked to this Slack workspace.")

        install_url = build_invite_url(
            slack_user_id=None,
            slack_team_id=workspace.integration_id or "",
            posthog_team_id=team.id,
            channel=None,
            thread_ts=None,
        )
        return Response({"install_url": install_url})

    @extend_schema(
        summary="Unlink a Slack identity",
        responses={204: OpenApiResponse(description="Slack link removed.")},
    )
    # Restrict the slack_user_id capture to Slack's real id format ("U..." for
    # human users, "W..." for Enterprise Grid). A looser regex would shadow
    # sibling actions like ``slack/start`` and return 405 on their POSTs.
    @action(methods=["DELETE"], detail=False, url_path=r"slack/(?P<slack_user_id>[UW][A-Z0-9]+)")
    def slack_destroy(self, request: Request, slack_user_id: str, **_kwargs) -> Response:
        """Remove a Slack identity link by Slack user id. Idempotent and
        flag-agnostic — users must always be able to unlink even after the
        feature flag is turned off."""
        user = self._get_user()
        integration = UserIntegration.objects.filter(
            user=user,
            kind=UserIntegration.IntegrationKind.SLACK,
            integration_id=slack_user_id,
        ).first()
        if integration is None:
            raise exceptions.NotFound("No Slack link found for this Slack user id.")
        revoke_slack_user_token(integration)
        integration.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @state_dependent_view()
    @extend_schema(
        summary="Show the ChatGPT account connected for Codex cloud tasks",
        responses={200: UserCodexIntegrationSerializer},
    )
    @action(methods=["GET"], detail=False, url_path="codex")
    def codex(self, request: Request, **_kwargs) -> Response:
        user = self._get_user()
        return Response(get_codex_integration(user))

    @validated_request(
        request_serializer=UserCodexConnectRequestSerializer,
        responses={
            200: OpenApiResponse(response=UserCodexIntegrationSerializer, description="The account is connected."),
            400: OpenApiResponse(description="The tokens are not usable, or OpenAI rejected the refresh token."),
            403: OpenApiResponse(description="A cloud task sandbox token cannot connect an account."),
            404: OpenApiResponse(description="ChatGPT plans for cloud tasks are not available to this user."),
            502: OpenApiResponse(description="OpenAI could not be reached."),
            503: OpenApiResponse(description="PostHog Desktop access could not be verified. Try again."),
        },
        summary="Connect a ChatGPT account for Codex cloud tasks",
        description=(
            "Submit the `tokens` object of the `auth.json` that `codex login` wrote on the user's machine. PostHog "
            "refreshes the chain once to prove it works, stores the rotated tokens encrypted, and from then on "
            "refreshes them for the user's Codex cloud runs. Only the owning user can connect. No response carries "
            "a token."
        ),
    )
    @codex.mapping.post
    def codex_connect(self, request: ValidatedRequest, **_kwargs) -> Response:
        ensure_not_sandbox_request(request)
        user = self._get_user()
        ensure_codex_connect_enabled(user)
        return connect_codex_integration(user, request.validated_data)

    @extend_schema(
        summary="Disconnect the ChatGPT account used for Codex cloud tasks",
        description="Revokes the refresh token at OpenAI and deletes the stored tokens. Idempotent.",
        responses={
            204: OpenApiResponse(description="No account is connected any more."),
            403: OpenApiResponse(description="A cloud task sandbox token cannot disconnect an account."),
        },
    )
    @codex.mapping.delete
    def codex_destroy(self, request: Request, **_kwargs) -> Response:
        ensure_not_sandbox_request(request)
        user = self._get_user()
        return disconnect_codex_integration(user)


def _resolve_team_for_github_start(user: User, request: Request) -> "Team | None":
    """Resolve which team to use for team-level GitHub install discovery.

    PostHog Desktop passes ``team_id`` (project/team) in the JSON body because the
    session's ``user.current_team`` may not match the app UI. The web app omits
    it and uses ``current_team``.
    """
    data: Any = request.data
    if not isinstance(data, dict):
        data = {}
    raw_id = data.get("team_id")
    team = user.current_team
    if raw_id is not None and raw_id != "":
        try:
            tid = int(raw_id)
        except (TypeError, ValueError):
            raise exceptions.ValidationError("team_id must be an integer")
        team = Team.objects.filter(id=tid, organization_id__in=UserPermissions(user).organization_memberships).first()
    if team is not None:
        enforce_ip_restrictions(
            request, user, request.successful_authenticator, organization_id=str(team.organization_id)
        )
    if raw_id is not None and raw_id != "" and (team is None or not user.teams.filter(id=team.id).exists()):
        raise exceptions.ValidationError("Invalid or inaccessible team_id for this user.")
    return team


def _has_unlinked_github_installations(user: User) -> bool | None:
    """Check whether the user has GitHub App installations they haven't linked yet.

    Returns ``True`` if unlinked installations exist, ``False`` if all are
    linked, or ``None`` if the check couldn't be performed (no existing
    integration, token refresh failed, network error).
    """
    installations = list_user_github_app_installations(user)
    if installations is None:
        return None

    github_installation_ids = {str(installation["id"]) for installation in installations}
    linked_ids = set(
        UserIntegration.objects.filter(user=user, kind="github")
        .exclude(NEEDS_REAUTHORIZATION_Q)
        .values_list("integration_id", flat=True)
    )
    return bool(github_installation_ids - linked_ids)


def _team_github_installation_id(team: Any) -> str | None:
    if team is None:
        return None
    team_row = next((row for row in IntegrationManager.github.oauth.list(team.id) if row.integration_id), None)
    return str(team_row.integration_id) if team_row is not None else None


def _oauth_discover_response(
    user: User, team: Team | None, connect_from: object, *, next_url: str | None = None, choose_account: bool = False
) -> Response:
    install_url = github_callback_state.build_oauth_discover_authorize_url(
        user_id=user.id,
        originating_organization_id=team.organization_id if team else None,
        connect_from=str(connect_from) if connect_from else None,
        next_url=next_url,
        choose_account=choose_account,
    )
    return Response({"install_url": install_url, "connect_flow": "oauth_discover"})


def _attempt_app_oauth_fast_path(
    user: User, team: Any, token: str, state: str, connect_from: str | None
) -> Response | None:
    """If the team has a GitHub installation the user hasn't linked yet, return
    an OAuth-only ``/login/oauth/authorize`` redirect so users authorize against
    the already-installed App — no org picker needed. ``connect_from`` is
    preserved so first-party app callbacks return to the right client.

    Returns ``None`` when the fast path doesn't apply (no team integration,
    user already linked, or missing config).
    """
    team_installation_id = _team_github_installation_id(team)
    if team_installation_id is None:
        return None
    if (
        UserIntegration.objects.filter(user=user, kind="github", integration_id=team_installation_id)
        .exclude(NEEDS_REAUTHORIZATION_Q)
        .exists()
    ):
        return None
    github_callback_state.store_unified_authorize_state(
        GitHubAuthorizeState(
            token=token,
            flow=FlowKind.PERSONAL_OAUTH,
            user_id=user.id,
            installation_id=team_installation_id,
            connect_from=connect_from,
            originating_organization_id=team.organization_id,
        ),
    )
    return Response({"install_url": github_oauth_authorize_url(state), "connect_flow": "oauth_authorize"})


def _serialize_github_integration(
    integration: UserIntegration,
    *,
    team_integration_installation_ids: set[str],
    installation_reference_counts: dict[str, int],
) -> dict[str, Any]:
    """Build the response payload for a single GitHub UserIntegration."""
    github = UserGitHubIntegration(integration, source="user_integrations_api", priority=Priority.NORMAL)
    # Mirrors github_destroy's uninstall_if_last_reference: any other row, team or personal, keeps the
    # App installed on GitHub after this one is deleted. The precomputed map counts every reference
    # for the installation including this row, so more than one means another row still shares it.
    installation_shared = installation_reference_counts.get(integration.integration_id or "", 0) > 1
    return {
        "id": integration.id,
        "kind": "github",
        "installation_id": integration.integration_id,
        "repository_selection": integration.config.get("repository_selection"),
        "account": integration.config.get("account"),
        # The user's own GitHub login (distinct from `account`, which is the installation's
        # org/user). Lets the frontend tell which PR comments/reactions are the user's own.
        "github_login": (integration.config.get("github_user") or {}).get("login"),
        "uses_shared_installation": integration.integration_id in team_integration_installation_ids,
        "installation_shared": installation_shared,
        "installation_status": "unavailable" if github.installation_unavailable() else "connected",
        "needs_reauthorization": github.needs_reauthorization,
        "needs_reauthorization_at": github.needs_reauthorization_at,
        "created_at": integration.created_at,
    }


def _serialize_slack_integration(integration: UserIntegration) -> dict[str, Any]:
    """Build the response payload for a single Slack UserIntegration row."""
    config = integration.config or {}
    return {
        "id": integration.id,
        "kind": "slack",
        "slack_user_id": integration.integration_id,
        "slack_team_id": config.get("slack_team_id"),
        "slack_team_name": config.get("slack_team_name"),
        "slack_email_at_link": config.get("slack_email_at_link"),
        "created_at": integration.created_at,
    }
