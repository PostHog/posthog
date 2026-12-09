import os
import re
import json
import time
from collections.abc import Callable
from typing import Any, NoReturn, cast
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from django import forms
from django.conf import settings
from django.core.cache import cache, caches
from django.db import models, transaction
from django.http import HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme

import requests
import structlog
from django_filters.utils import translate_validation
from django_redis.cache import RedisCache
from django_redis.exceptions import ConnectionInterrupted
from drf_spectacular.plumbing import build_choice_description_list
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_field,
    extend_schema_serializer,
    extend_schema_view,
)
from prometheus_client import Counter
from redis.exceptions import RedisError
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from slack_sdk.errors import SlackApiError

from posthog.api.github_callback import state as github_callback_state
from posthog.api.github_callback.personal_state import PersonalGitHubDiscovery, user_has_personal_github_integration
from posthog.api.github_callback.team_services import (
    build_team_oauth_authorize_url,
    create_team_github_integration_from_oauth_code,
    link_existing_team_github_integration,
    list_org_github_installations,
)
from posthog.api.github_callback.types import (
    FlowKind,
    GitHubAuthorizeState,
    github_app_install_url,
    is_valid_github_installation_id,
)
from posthog.api.integration_domain_serializers import (
    DomainConnectApplyUrlRequestSerializer,
    DomainConnectApplyUrlResponseSerializer,
)
from posthog.api.integration_email_status_serializers import (
    EmailDomainConnectCheckQuerySerializer,
    EmailDomainConnectCheckSerializer,
    EmailDomainDnsHostSerializer,
    EmailDomainStatusQuerySerializer,
    EmailDomainStatusSerializer,
    EmailDomainVerificationSerializer,
)
from posthog.api.integration_push_tokens import (
    PushTokenImportRequestSerializer,
    PushTokenImportResponseSerializer,
    import_push_tokens,
    push_channel_app_id,
)
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import PageLinksSerializer, offset_page_links
from posthog.api.routing import PathParameter, TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.utils import ErrorResponseSerializer, action
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.caching.refused_value_client import decode_cached_value, encode_cached_value
from posthog.dns_hosts import lookup_dns_host
from posthog.domain_connect import (
    DomainConnectSigningKeyMissing,
    discover_domain_connect,
    extract_root_domain_and_host,
    generate_apply_url,
    get_available_providers,
    resolve_email_context,
    resolve_proxy_context,
)
from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.event_usage import report_user_action
from posthog.exceptions import InsufficientScope
from posthog.exceptions_capture import capture_exception
from posthog.helpers.fuzzy_search import fuzzy_filter
from posthog.helpers.impersonation import is_impersonated
from posthog.integrations import (
    IntegrationKind,
    IntegrationManager,
    IntegrationNotFound,
    IntegrationRecord,
    IntegrationUsage,
)
from posthog.models import OrganizationMembership, ProxyRecord, User
from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import (
    ANTHROPIC_DEFAULT_INTEGRATION_ID_PREFIX,
    ANTHROPIC_MANAGED_AGENT_LIST_PAGE_LIMIT,
    ANTHROPIC_WORKSPACE_LABEL_MAX_LENGTH,
    ERROR_TOKEN_REFRESH_FAILED,
    GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS,
    POSTHOG_CONNECT_ALLOWED_REGIONS,
    POSTHOG_CONNECT_DEFAULT_SCOPES,
    POSTHOG_CONNECT_GRANTABLE_SCOPES,
    POSTHOG_CONNECT_KIND,
    POSTHOG_SLACK_SCOPE,
    PUBLIC_INTEGRATION_KIND_CHOICES,
    SLACK_INTEGRATION_KINDS,
    AnthropicIntegration,
    ApplePushIntegration,
    Assignee,
    AssigneeLookupFailed,
    AWSKinesisIntegration,
    AWSKinesisRoleBasedIntegration,
    AWSRedshiftIntegration,
    AWSRedshiftRoleBasedIntegration,
    AWSS3Integration,
    AWSS3RoleBasedIntegration,
    AWSWarehouseSourcesRoleBasedIntegration,
    AzureBlobIntegration,
    AzureBlobIntegrationError,
    ClickUpIntegration,
    DatabricksIntegration,
    DatabricksIntegrationError,
    EmailIntegration,
    FirebaseIntegration,
    GitHubIntegration,
    GitHubIntegrationError,
    GitLabIntegration,
    GitLabIntegrationError,
    GitLabOverwriteNotAllowed,
    GoogleAdsIntegration,
    GoogleCloudIntegration,
    GoogleCloudServiceAccountIntegration,
    IntegrationAuthType,
    IntegrationError,
    JiraIntegration,
    LinearIntegration,
    LinkedInAdsIntegration,
    MotherDuckIntegration,
    MotherDuckIntegrationError,
    OauthIntegration,
    PostgreSQLIntegration,
    ReconnectRequired,
    RedshiftIntegration,
    S3CompatibleIntegration,
    SlackIntegration,
    SnowflakeIntegration,
    SnowflakeIntegrationError,
    StripeIntegration,
    TwilioIntegration,
    resolve_aliased_oauth_kind,
)
from posthog.models.integration.auth_types import default_auth_type
from posthog.models.integration.email import EmailDomainCheckThrottled
from posthog.models.integration.github_audit import GitHubAudit
from posthog.models.integration.stripe import stripe_signing_secret
from posthog.models.integration.twitter_ads import TwitterAdsIntegration
from posthog.models.user_integration import UserIntegration
from posthog.oauth_provenance import has_authorization_flow_lineage
from posthog.permissions import (
    AccessControlPermission,
    APIScopePermission,
    DenyWorkloadAccessToken,
    TeamMemberAccessPermission,
    TeamMemberLightManagementPermission,
    TeamMemberStrictManagementPermission,
    TimeSensitiveActionPermission,
    get_authenticator_scopes,
    is_service_auth,
    scopes_caller_lacks,
)
from posthog.rate_limit import EmailSenderCreateThrottle, GitHubRepositoryRefreshThrottle, PushTokenImportThrottle
from posthog.tasks.email import send_integration_access_request
from posthog.token_bucket import Budget, consume_or_local
from posthog.utils import absolute_uri, is_relative_url

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.slack_app.backend.services.slack_auth import SLACK_AUTH_FAILURE_CODES
from products.tasks.backend.facade.api import get_in_progress_runs_for_github_integration
from products.tasks.backend.facade.contracts import InProgressGithubRunsDTO
from products.workflows.backend.facade.api import lookup_existing_email_tools, lookup_existing_email_tools_when_answered
from products.workflows.backend.facade.contracts import EmailProviderUnavailableError
from products.workflows.backend.facade.enums import EmailDomainSetupMethod

logger = structlog.get_logger(__name__)

# The published app uses Connect-OAuth, which never signs its callback, so every real install
# lands unsigned and that alone says nothing. What is alertable is volume: this path can link a
# Stripe account to whichever project the browser is signed into, so a spike is the abuse signal.
# The label exists so the split moves if Stripe ever starts signing these.
stripe_marketplace_install_counter = Counter(
    "stripe_marketplace_install",
    "Stripe marketplace install callbacks, by whether an install signature was present and valid",
    labelnames=["signature_state"],
)

GITHUB_REPOSITORY_NAME_RE = re.compile(r"[A-Za-z0-9_.\-]+")


class EmailProviderUnavailable(APIException):
    # A stable code lets the setup page keep polling through an outage instead of treating it as a broken sender.
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "email_provider_unavailable"
    default_detail = "Couldn't reach the email provider to check this domain. Try again in a moment."


# email/verify and Domain Connect setup ask SES to verify the domain inside the request. The default throttles skip the
# browser, so these budgets cap it there too. The per-domain one keeps one sender from using up the project's budget.
EMAIL_DOMAIN_VERIFY_BUDGET = Budget(burst=30, per_hour=300)
EMAIL_DOMAIN_VERIFY_PER_DOMAIN_BUDGET = Budget(burst=10, per_hour=60)
# Each worker's own limit while Redis is down, no faster than the per-domain budget.
EMAIL_DOMAIN_VERIFY_FALLBACK_BUDGET = Budget(burst=3, per_hour=60)


class SlackIntegrationInactiveError(APIException):
    # Actionable 4xx (reconnect Slack) rather than a raw 500, so the channel picker can render
    # guidance inline instead of an unhelpful "server error" toast on every retry.
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "slack_integration_inactive"
    default_detail = (
        "Your Slack connection is no longer active. Reconnect Slack to load channels and pick a destination."
    )


class SlackIntegrationMissingScopeError(SlackIntegrationInactiveError):
    # Reuses the inactive error's code so the pickers' existing reconnect banner renders; only the
    # copy differs, because what the admin has to do — reinstall the app — is the same either way.
    default_detail = (
        "Your Slack connection is missing the permission PostHog needs to list workspace members. "
        "Reconnect Slack to grant it."
    )


def _reraise_slack_users_api_error(error: SlackApiError) -> NoReturn:
    """Same as `_reraise_slack_api_error`, plus the member endpoints' own scope failure.

    `users.list` and `users.info` need `users:read`, which an install predating that scope never
    granted. Slack answers `missing_scope`, which is not an auth failure, so without this it would
    surface as a 500 and dead-end the member picker instead of offering the reconnect that fixes it.
    """
    error_code = error.response.get("error") if error.response is not None else None
    if error_code == "missing_scope":
        raise SlackIntegrationMissingScopeError() from error
    _reraise_slack_api_error(error)


def _reraise_slack_api_error(error: SlackApiError) -> NoReturn:
    """Translate an inactive-auth Slack error into an actionable 4xx; re-raise everything else.

    The auth-failure codes come from the Slack auth-state cache, which already decides what
    counts as an install that can no longer authenticate. A second list here would drift from
    it — whatever bricks the workspace there is the same thing the user reconnects to fix.
    """
    error_code = error.response.get("error") if error.response is not None else None
    if error_code in SLACK_AUTH_FAILURE_CODES:
        raise SlackIntegrationInactiveError() from error
    raise error


def _take_slack_lookup_budget(budget_key: str, limit: int, detail: str) -> None:
    """Spend one unit of a per-integration, per-minute budget for uncached Slack lookups, or raise.

    A by-id lookup that misses every cache reaches Slack, and the caller chooses the id, so without
    a budget a loop over fabricated ids drains the workspace's Slack API quota one call at a time.
    Misses count as well as hits, because a miss caches nothing and can be repeated for free.
    """
    try:
        lookups = 1 if cache.add(budget_key, 1, 60) else cache.incr(budget_key)
    except ValueError:
        # The counter expired between the add and the incr, so this request opens the next minute.
        lookups = 1
    if lookups > limit:
        raise Throttled(detail=detail)


def validate_github_repository_name(repo: str) -> str:
    """Validate repository paths accepted by GitHub integration endpoints."""
    parts = repo.split("/")
    if (
        len(parts) != 2
        or not GITHUB_REPOSITORY_NAME_RE.fullmatch(parts[0])
        or not GITHUB_REPOSITORY_NAME_RE.fullmatch(parts[1])
        or parts[0] in (".", "..")
        or parts[1] in (".", "..")
    ):
        raise ValidationError("repo must be in owner/repo format")
    return repo


def _verify_stripe_install_signature(state: str, user_id: str, account_id: str, install_signature: str) -> bool:
    """Verify Stripe Apps marketplace install signature.

    Stripe signs the redirect with HMAC over the JSON object {state, user_id, account_id}
    in that exact key order using the app's signing secret. Without this check, a forged
    callback URL could link an attacker's Stripe account onto a victim's PostHog team.

    See: https://docs.stripe.com/stripe-apps/install-links-oauth
    """
    signing_secret = stripe_signing_secret()
    if not install_signature or not signing_secret:
        return False

    import stripe  # noqa: PLC0415

    payload = json.dumps(
        {"state": state, "user_id": user_id, "account_id": account_id},
        separators=(",", ":"),
    )
    try:
        # 300s tolerance matches the Stripe provisioning check at ee/partners/stripe/api/provisioning/signature.py.
        stripe.WebhookSignature.verify_header(payload, install_signature, signing_secret, tolerance=300)
        return True
    except stripe.SignatureVerificationError:
        return False


OAUTH_STATE_COOKIE_MAX_AGE = 60 * 5
# pinned: cookie name prefix — integrationsLogic.ts builds the same name to verify the callback.
OAUTH_STATE_COOKIE_PREFIX = "ph_oauth_state_"
OAUTH_STATE_COOKIE_KEY_LENGTH = 16


def oauth_state_cookie_name(token: str) -> str:
    return f"{OAUTH_STATE_COOKIE_PREFIX}{token[:OAUTH_STATE_COOKIE_KEY_LENGTH]}"


# Keep in sync with INTEGRATION_TOKEN_REFRESH_FAILED_ERROR_CODE in frontend/src/lib/api-error.ts, which
# keeps this expected failure out of error tracking.
INTEGRATION_TOKEN_REFRESH_FAILED_ERROR_CODE = "integration_token_refresh_failed"


def _token_refresh_failed_error() -> ValidationError:
    return ValidationError(
        "This integration's authentication token could not be refreshed. "
        "Please reconnect or disconnect this integration and connect a different account.",
        code=INTEGRATION_TOKEN_REFRESH_FAILED_ERROR_CODE,
    )


def _ensure_oauth_token_valid(instance: IntegrationRecord) -> IntegrationRecord:
    """Check that an OAuth integration's token is usable, attempting refresh if needed.

    Returns the current row. Use it instead of `instance` after the call, because a refresh replaces the row.

    Raises ValidationError with a clear message instead of letting stale tokens
    cause unhandled 500s from external API calls.
    """
    if instance.kind not in OauthIntegration.supported_kinds:
        return instance

    if instance.errors == ERROR_TOKEN_REFRESH_FAILED:
        raise _token_refresh_failed_error()

    oauth = OauthIntegration(instance)
    if oauth.access_token_expired():
        instance = oauth.refresh_access_token()
        if instance.errors == ERROR_TOKEN_REFRESH_FAILED:
            raise _token_refresh_failed_error()
    return instance


# Keyed by the `IntegrationUsage.type` that each product's `integration_usages.py` reports. The order
# is the order of the message.
_USAGE_TYPE_LABELS: dict[str, str] = {
    "warehouse_source": "data warehouse sources",
    "unreadable_warehouse_source": "data warehouse sources with unreadable settings",
    "warehouse_destination": "data warehouse destinations",
    "workflow": "active workflows",
    "hog_function": "enabled data pipelines",
    "batch_export": "batch exports",
    "knowledge_source": "business knowledge sources",
}


def _integration_in_use_error(usages: list[IntegrationUsage]) -> ValidationError:
    # Integration management does not grant read access to the sources and destinations that block deletion.
    types = [*_USAGE_TYPE_LABELS, *sorted({usage.type for usage in usages} - set(_USAGE_TYPE_LABELS))]
    used_by = [
        f"{_USAGE_TYPE_LABELS.get(usage_type, usage_type)}: "
        + (
            str(sum(usage.type == usage_type for usage in usages))
            if usage_type in ("warehouse_source", "unreadable_warehouse_source", "warehouse_destination")
            else ", ".join(sorted(usage.name for usage in usages if usage.type == usage_type))
        )
        for usage_type in types
        if any(usage.type == usage_type for usage in usages)
    ]
    return ValidationError(
        f"This integration is used by {' and '.join(used_by)}. "
        "Update them to use a different integration before disconnecting it."
    )


# Internal pipeline tasks carry a step marker, such as "[sandbox_prompt:signals_scout:<skill>] ...", in their title.
_SANDBOX_PROMPT_TASK_TITLE_PREFIX = "[sandbox_prompt:"
_SIGNALS_SCOUT_TASK_TITLE_PREFIX = "[sandbox_prompt:signals_scout:"


def _github_disconnect_blocked_message(live_runs: InProgressGithubRunsDTO, team_id: int) -> str:
    # Link one task so that the user can find what blocks the disconnect, and count the rest.
    if live_runs.oldest_task_id is None:
        runs = f"{live_runs.count} in-progress background agent run{'s' if live_runs.count != 1 else ''}"
    else:
        task_url = absolute_uri(f"/project/{team_id}/ai?task={live_runs.oldest_task_id}")
        title = live_runs.oldest_task_title or ""
        if title.startswith(_SIGNALS_SCOUT_TASK_TITLE_PREFIX):
            runs = f"an in-progress signals scout run ({task_url})"
        elif title and not title.startswith(_SANDBOX_PROMPT_TASK_TITLE_PREFIX):
            runs = f'the in-progress background agent task "{title}" ({task_url})'
        else:
            runs = f"an in-progress background agent task ({task_url})"
        others = live_runs.count - 1
        if others:
            runs += f" and {others} other run{'s' if others != 1 else ''}"
    pronoun = "it" if live_runs.count == 1 else "them"
    return (
        f"This GitHub integration is being used by {runs}. "
        f"Wait for {pronoun} to finish or cancel {pronoun} before disconnecting it."
    )


class NativeEmailProvider(models.TextChoices):
    SES = "ses", "Amazon SES"
    MAILDEV = "maildev", "Maildev (local development only)"


class NativeEmailIntegrationSerializer(serializers.Serializer):
    email = serializers.EmailField(
        help_text=(
            "Sender address, for example `hello@mail.example.com`. Its domain is the sending domain that needs "
            "DNS records. Free and disposable mailbox domains such as gmail.com are rejected. "
            "Cannot be changed after creation; send the current address when updating."
        )
    )
    name = serializers.CharField(help_text="Sender display name recipients see in their inbox, for example `Acme`.")
    provider = serializers.ChoiceField(
        choices=NativeEmailProvider.choices,
        help_text="Sending provider. Always `ses`. `maildev` is only accepted in local development.",
    )
    mail_from_subdomain = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Subdomain of the sending domain used as the custom MAIL FROM (bounce) domain. "
            "`feedback` gives `feedback.mail.example.com`. Defaults to `feedback`. "
            "Pick another value if that subdomain already has MX records."
        ),
    )
    reply_to = serializers.EmailField(
        required=False,
        allow_blank=True,
        help_text="Reply-to address for emails from this sender when the email step sets none. Blank clears it.",
    )
    setup_method = serializers.ChoiceField(
        choices=EmailDomainSetupMethod.choices,
        required=False,
        help_text="How the DNS records are being published: `auto` through Domain Connect, `manual` by hand. "
        "Reported on the verification event.",
    )

    def validate_email(self, value: str) -> str:
        return value.lower()

    def validate_provider(self, value: str) -> str:
        if value == NativeEmailProvider.MAILDEV and not settings.DEBUG:
            raise serializers.ValidationError(f'"{value}" is not a valid choice.', code="invalid_choice")
        return value


class EmailSenderUpdateRequestSerializer(serializers.Serializer):
    config = NativeEmailIntegrationSerializer(
        help_text=(
            "The full sender config. Only `name`, `mail_from_subdomain` and `reply_to` change; "
            "`email` must stay the same."
        )
    )


class GitHubRepoSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="GitHub repository numeric identifier.")
    name = serializers.CharField(help_text="Repository short name (without the owner prefix).")
    full_name = serializers.CharField(help_text="Fully-qualified repository name as 'owner/repo'.")
    # The fields below come free from GitHub's installation/repositories payload. They are optional so
    # repositories cached before this change (which stored only id/name/full_name) still validate.
    private = serializers.BooleanField(required=False, help_text="Whether the repository is private.")
    default_branch = serializers.CharField(required=False, help_text="The repository's default branch (e.g. 'main').")
    language = serializers.CharField(
        required=False, help_text="Primary programming language GitHub detected for the repository."
    )
    pushed_at = serializers.CharField(
        required=False,
        help_text="ISO 8601 timestamp of the most recent push, useful for sorting by recent activity.",
    )
    archived = serializers.BooleanField(required=False, help_text="Whether the repository is archived.")
    can_push = serializers.BooleanField(
        required=False,
        help_text="Whether the PostHog GitHub App has write access — required to open pull requests.",
    )


class GitHubRepositoryAccessQuerySerializer(serializers.Serializer):
    repository = serializers.CharField(
        required=False,
        help_text="Repository in owner/repo format. Omit to check access to any repository.",
    )

    def validate_repository(self, value: str) -> str:
        return validate_github_repository_name(value)


class GitHubRepositoryAccessResponseSerializer(serializers.Serializer):
    available = serializers.BooleanField(help_text="Whether a live GitHub request confirmed repository access.")


class GitHubReposQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional case-insensitive repository name search query.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=500,
        help_text="Maximum number of repositories to return per request (max 500).",
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text="Number of repositories to skip before returning results.",
    )
    compact = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "When true, return only id, name, and full_name for each repository. "
            "Use it to list large rosters in fewer, smaller pages."
        ),
    )


class GitHubReposResponseSerializer(PageLinksSerializer):
    repositories = GitHubRepoSerializer(many=True)
    has_more = serializers.BooleanField(help_text="Whether more repositories are available beyond this page.")
    next_offset = serializers.IntegerField(
        allow_null=True,
        help_text="The offset to pass to get the next page, or null when this page is the last one.",
    )
    total = serializers.IntegerField(
        help_text="Total number of repositories matching the search query, across all pages."
    )


def external_page_links(request: Request, *, offset: int, limit: int, next_offset: int | None) -> dict[str, str | None]:
    """Build the `next` and `previous` links of one offset page of a list read from an external API.

    The links drop `force_refresh`, so a followed link reads the list that the first page cached
    and does not call the external API again.
    """
    return offset_page_links(request, offset=offset, limit=limit, next_offset=next_offset, drop="force_refresh")


def github_repos_page(request: Request, github: GitHubIntegrationBase, query: dict[str, Any]) -> dict[str, Any]:
    """Build one `GitHubReposResponseSerializer` page from validated `GitHubReposQuerySerializer` data."""
    search, limit, offset = query["search"], query["limit"], query["offset"]
    repositories, has_more = github.list_cached_repositories(search=search, limit=limit, offset=offset)
    total = github.count_cached_repositories(search=search)
    if query["compact"]:
        repositories = [
            {"id": repo["id"], "name": repo["name"], "full_name": repo["full_name"]} for repo in repositories
        ]
    next_offset = offset + len(repositories) if has_more else None
    return {
        "repositories": repositories,
        "has_more": has_more,
        "next_offset": next_offset,
        "total": total,
        **external_page_links(request, offset=offset, limit=limit, next_offset=next_offset),
    }


GITHUB_INSTALLATION_STATUS_CHOICES = ["connected", "unavailable"]


class GitHubReposRefreshResponseSerializer(serializers.Serializer):
    repositories = GitHubRepoSerializer(many=True, help_text="The refreshed repository cache.")
    installation_status = serializers.ChoiceField(
        choices=GITHUB_INSTALLATION_STATUS_CHOICES,
        help_text=(
            "`unavailable` when GitHub reports the App installation as uninstalled or suspended, in which "
            "case `repositories` is the last cached list rather than a fresh one."
        ),
    )


class JiraProjectSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Jira project ID.")
    key = serializers.CharField(help_text="Jira project key to pass as error tracking config.project_key.")
    name = serializers.CharField(help_text="Jira project display name.")


class JiraProjectsResponseSerializer(serializers.Serializer):
    projects = JiraProjectSerializer(many=True, help_text="Jira projects available to this integration.")


class GitLabProjectSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="GitLab numeric project ID.")
    path_with_namespace = serializers.CharField(
        help_text="Full project path, including nested groups, such as `acme/platform/api`. Use it as a task repository."
    )
    web_url = serializers.CharField(help_text="Project page on GitLab.")
    default_branch = serializers.CharField(
        allow_null=True, help_text="Default branch of the project. Null for a project without commits."
    )


class GitLabProjectsQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional search on the project name or path. Leave blank to list the most recently active projects.",
    )


class GitLabProjectsResponseSerializer(serializers.Serializer):
    projects = GitLabProjectSerializer(
        many=True,
        help_text=(
            "The connected project, when the token has the Developer role or higher on it. "
            "Empty when it does not, or when it does not match the search."
        ),
    )
    missing_scopes = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Token scopes that coding tasks need and the token does not have. "
            "Empty when the token has them, or when GitLab does not report the token's scopes."
        ),
    )
    token_expires_at = serializers.DateField(
        allow_null=True,
        help_text="Date when the token expires. Null when it does not expire or GitLab does not report it.",
    )


class LinearTeamSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Linear team ID to pass as error tracking config.team_id.")
    name = serializers.CharField(help_text="Linear team display name.")


class LinearTeamsResponseSerializer(serializers.Serializer):
    teams = LinearTeamSerializer(many=True, help_text="Linear teams available to this integration.")


class IntegrationAssigneeSerializer(serializers.Serializer):
    id = serializers.CharField(
        help_text=(
            "Provider user identifier to pass as error tracking config.assignee: a Linear user ID, "
            "a GitHub login, a GitLab user ID, or a Jira account ID."
        )
    )
    name = serializers.CharField(help_text="User display name.")


class IntegrationAssigneesResponseSerializer(serializers.Serializer):
    users = IntegrationAssigneeSerializer(many=True, help_text="Users who can be assigned an issue, up to 100.")
    reconnect_required = serializers.BooleanField(
        help_text=(
            "True when the connection lacks the permission to list users. Reconnecting the integration grants it."
        ),
    )


class IntegrationAssigneesQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional case-insensitive name search. Leave blank to list the first users.",
    )


class LinearTeamMembersQuerySerializer(IntegrationAssigneesQuerySerializer):
    team_id = serializers.CharField(help_text="Linear team ID whose members to list.")


class GitHubAssigneesQuerySerializer(IntegrationAssigneesQuerySerializer):
    repository = serializers.CharField(
        help_text="Repository name, or owner/name, whose assignable users to list.",
    )


class JiraAssignableUsersQuerySerializer(IntegrationAssigneesQuerySerializer):
    project_key = serializers.CharField(help_text="Jira project key whose assignable users to list.")


def assignees_response(lookup: Callable[[], list[Assignee]]) -> Response:
    """Shape an assignee lookup as an `IntegrationAssigneesResponseSerializer` body."""
    try:
        assignees = lookup()
    except ReconnectRequired:
        return Response({"users": [], "reconnect_required": True})
    except AssigneeLookupFailed as error:
        raise ValidationError(str(error))
    return Response(
        {"users": [{"id": assignee.id, "name": assignee.name} for assignee in assignees], "reconnect_required": False}
    )


class GitHubTeamSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="GitHub team numeric identifier.")
    slug = serializers.CharField(help_text="GitHub team slug.")
    name = serializers.CharField(help_text="GitHub team display name.")


class GitHubTeamsQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional case-insensitive team name or slug search query.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=500,
        help_text="Maximum number of teams to return per request (max 500).",
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text="Number of teams to skip before returning results.",
    )


class GitHubTeamsResponseSerializer(PageLinksSerializer):
    teams = GitHubTeamSerializer(
        many=True, help_text="List of GitHub teams available to the installation organization."
    )
    has_more = serializers.BooleanField(help_text="Whether more teams are available beyond this page.")


class GitHubBranchesQuerySerializer(serializers.Serializer):
    repo = serializers.CharField(help_text="Repository in owner/repo format")
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional case-insensitive branch name search query.",
    )
    limit = serializers.IntegerField(
        required=False, default=100, min_value=1, max_value=1000, help_text="Maximum number of branches to return"
    )
    offset = serializers.IntegerField(required=False, default=0, min_value=0, help_text="Number of branches to skip")


class GitHubBranchesResponseSerializer(PageLinksSerializer):
    branches = serializers.ListField(child=serializers.CharField(), help_text="List of branch names")
    default_branch = serializers.CharField(
        help_text="The default branch of the repository", required=False, allow_null=True
    )
    has_more = serializers.BooleanField(help_text="Whether more branches exist beyond the returned page")


class SlackChannelSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Slack channel ID (e.g. C0123ABC) — pass to cdp-functions inputs.channel.")
    name = serializers.CharField(help_text="Slack channel name without the leading '#'.")
    is_private = serializers.BooleanField(help_text="True if the channel is private.")
    is_member = serializers.BooleanField(
        help_text="True if the PostHog Slack app is a member of the channel and can post to it."
    )
    is_ext_shared = serializers.BooleanField(help_text="True if the channel is shared with another Slack workspace.")
    is_private_without_access = serializers.BooleanField(
        help_text="True if the channel is private and the PostHog Slack app cannot access it."
    )


class SlackChannelsQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional case-insensitive channel name or ID search query.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=50,
        min_value=1,
        max_value=200,
        help_text="Maximum number of channels to return per request (max 200).",
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text="Number of channels to skip before returning results.",
    )
    # Deliberately not nullable: generated clients serialize an explicit null as the literal
    # query string "channel_id=null", which would then be looked up as a channel id. Omit to skip.
    channel_id = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        help_text=(
            "Look up one channel directly by Slack channel ID (e.g. C0123ABC). When set, `search`, `limit`, and "
            "`offset` are ignored and the response holds at most that channel."
        ),
    )
    force_refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Bypass the 1 hour channel cache, including for a `channel_id` lookup, which is how a caller reads "
            "the channel's current membership after inviting the app to it. Honored only for browser session "
            "callers; API key, OAuth, and MCP callers always read through the cache."
        ),
    )


class SlackChannelsResponseSerializer(PageLinksSerializer):
    channels = SlackChannelSerializer(many=True, help_text="Slack channels visible to the PostHog Slack app.")
    lastRefreshedAt = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="ISO 8601 timestamp of the last full Slack API refresh (only set on full lists, not single-channel lookups).",
    )
    has_more = serializers.BooleanField(
        required=False,
        help_text="Whether more channels match the current search beyond this page.",
    )


class SlackUserSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Slack member ID (e.g. U0123ABC) — post to it to open a direct message.")
    name = serializers.CharField(help_text="Slack username (handle) without the leading '@'.")
    display_name = serializers.CharField(
        help_text="Name to show in pickers: the member's display name, falling back to their real name or handle."
    )


# How long a fetched Slack channel list stays cached.
SLACK_CHANNELS_CACHE_SECONDS = 60 * 60

# Cap on uncached per-id channel lookups per integration per minute; each one reaches Slack's
# conversations.info endpoint, so distinct fabricated ids must not be able to drain the workspace
# quota. A re-check spends one per channel it warned about, well inside the cap.
SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE = 30


def take_slack_channels_info_budget(integration_id: int) -> None:
    _take_slack_lookup_budget(
        f"slack/{integration_id}/channels_info_budget",
        SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE,
        "Too many Slack channel lookups. Try again in a minute.",
    )


# Server-side floor between forced member-list refreshes, matching the picker's visible cooldown.
SLACK_USERS_MIN_REFRESH_SECONDS = 30

# Cap on uncached per-id member lookups per integration per minute; each one reaches Slack's
# users.info endpoint, so distinct fabricated ids must not be able to drain the workspace quota.
SLACK_USERS_INFO_LOOKUPS_PER_MINUTE = 30

# How long a request that lost the member-list fill waits for the winner's result before
# enumerating Slack itself. Bounds a cold-cache burst to one enumeration without failing the
# request outright, at the cost of holding the losing requests for at most this long.
SLACK_USERS_FILL_WAIT_SECONDS = 3.0
SLACK_USERS_FILL_POLL_SECONDS = 0.1


class SlackUsersQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional case-insensitive member name or ID search query.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=50,
        min_value=1,
        max_value=200,
        help_text="Maximum number of members to return per request (max 200).",
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text="Number of members to skip before returning results.",
    )
    # Deliberately not nullable: generated clients serialize an explicit null as the literal
    # query string "user_id=null", which would then be looked up as a member id. Omit to skip.
    user_id = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        help_text=(
            "Look up one member directly by Slack member ID (e.g. U0123ABC). When set, `search`, `limit`, and "
            "`offset` are ignored and the response holds at most that member."
        ),
    )
    force_refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Bypass the 1 hour member cache. Honored only for browser session callers; API key, OAuth, and MCP "
            "callers always read through the cache."
        ),
    )


class SlackUsersResponseSerializer(PageLinksSerializer):
    users = SlackUserSerializer(many=True, help_text="Human Slack workspace members the PostHog Slack app can DM.")
    lastRefreshedAt = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="ISO 8601 timestamp of the last full Slack API refresh (only set on full lists, not single-member lookups).",
    )
    has_more = serializers.BooleanField(
        required=False,
        help_text="Whether more members match the current search beyond this page.",
    )


class IntegrationAccessRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=PUBLIC_INTEGRATION_KIND_CHOICES,
        help_text="The kind of integration the member is requesting be connected (e.g. 'slack', 'github').",
    )
    reason = serializers.CharField(
        max_length=2000,
        allow_blank=False,
        trim_whitespace=True,
        help_text="Explanation from the requester of why this integration is needed. Shown to admins in the notification email.",
    )


class IntegrationAccessRequestResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(
        help_text="Whether the access request was accepted and the project admins were notified."
    )


_PUBLIC_INTEGRATION_KINDS = frozenset(kind for kind, _label in PUBLIC_INTEGRATION_KIND_CHOICES)


@extend_schema_serializer(component_name="IntegrationConfig")
class IntegrationSerializer(serializers.Serializer):
    """Standard Integration serializer."""

    id = serializers.IntegerField(read_only=True)

    # A string, not an enum: a list can hold rows of kinds that a product registers, such as the kind of a
    # warehouse source's typed-in credentials. `validate_kind` limits a create to the public kinds.
    # Typed as a plain field, because the create request schema below swaps in a choice field.
    kind: serializers.Field = serializers.CharField(
        max_length=32,
        trim_whitespace=False,
        help_text=(
            "The provider of the integration, for example 'slack' or 'github'. A create accepts only the kinds "
            "that PostHog connects here. Data warehouse sources also store their typed-in credentials as "
            "integrations, under a kind per source type."
        ),
    )
    auth_type = serializers.ChoiceField(
        choices=IntegrationAuthType.choices,
        read_only=True,
        help_text=(
            "How this integration authenticates with the provider: `oauth` for a connection the provider manages "
            "(an OAuth grant or an app installation), `token` for one static secret, or `credentials` for several "
            "typed-in fields. A kind can have several auth types."
        ),
    )
    config = serializers.JSONField(required=False)
    created_at = serializers.DateTimeField(read_only=True)
    created_by = serializers.SerializerMethodField()
    # `errors` is added in `get_fields`: a class attribute of that name would shadow `Serializer.errors`.
    display_name = serializers.CharField(read_only=True)
    files_write_requestable = serializers.SerializerMethodField(
        help_text="Slack only: whether reconnecting can request the files:write scope."
    )
    installation_shared = serializers.SerializerMethodField(
        help_text=(
            "GitHub only, null otherwise. Whether another project's GitHub integration references the same "
            "App installation. When false, disconnecting this integration also uninstalls the GitHub App from "
            "the connected account or organization and removes personal GitHub connections that share it."
        )
    )
    installation_status = serializers.SerializerMethodField(
        help_text=(
            "GitHub only, null otherwise. `unavailable` means the App was uninstalled or suspended on GitHub "
            "and PostHog can no longer mint tokens for it; `connected` otherwise."
        )
    )
    needs_webhook_reconnect = serializers.SerializerMethodField(
        help_text=(
            "Linear only, null otherwise. True when the workspace last authorized PostHog before the Linear app "
            "had webhooks, so linked error tracking issues may not follow their tickets until someone reconnects it."
        )
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        fields: dict[str, serializers.Field] = {}
        for name, field in super().get_fields().items():
            fields[name] = field
            if name == "created_by":
                fields["errors"] = serializers.CharField(read_only=True)
        return fields

    @extend_schema_field(UserBasicSerializer)
    def get_created_by(self, obj: IntegrationRecord) -> dict[str, Any] | None:
        if obj.created_by_id is None:
            return None
        # A list passes the creators of the whole page, so the field costs one query however many rows there are.
        creators: dict[int, User] | None = self.context.get("integration_creators")
        creator = (
            creators.get(obj.created_by_id)
            if creators is not None
            else User.objects.filter(id=obj.created_by_id).first()
        )
        return UserBasicSerializer(creator).data if creator is not None else None

    @extend_schema_field(serializers.BooleanField())
    def get_files_write_requestable(self, obj: IntegrationRecord) -> bool:
        return (
            obj.kind == "slack"
            and obj.auth_type == IntegrationAuthType.OAUTH
            and "files:write" in POSTHOG_SLACK_SCOPE.split(",")
        )

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_installation_shared(self, obj: IntegrationRecord) -> bool | None:
        if obj.kind != "github" or obj.auth_type != IntegrationAuthType.OAUTH or not obj.integration_id:
            return None
        # Mirrors the check in IntegrationViewSet.perform_destroy: only other *team* rows keep the App
        # installed on GitHub. Personal rows don't count because destroy deletes them along with it.
        reference_counts = self.context.get("github_reference_counts")
        if reference_counts is not None:
            # List passes counts for the whole page, so the field costs one query however many rows there are.
            return reference_counts.get(obj.integration_id, 0) > 1
        return any(row.id != obj.id for row in IntegrationManager.github.oauth.list_by_external_id(obj.integration_id))

    @extend_schema_field(serializers.ChoiceField(choices=GITHUB_INSTALLATION_STATUS_CHOICES, allow_null=True))
    def get_installation_status(self, obj: IntegrationRecord) -> str | None:
        if obj.kind != "github" or obj.auth_type != IntegrationAuthType.OAUTH:
            return None
        return (
            "unavailable"
            if GitHubIntegration(obj, source="integrations_api", priority=Priority.NORMAL).installation_unavailable()
            else "connected"
        )

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_needs_webhook_reconnect(self, obj: IntegrationRecord) -> bool | None:
        # A self-hosted instance may never set up the Linear app, and then no reconnect brings webhooks.
        if obj.kind != "linear" or obj.auth_type != IntegrationAuthType.OAUTH or not settings.LINEAR_APP_WEBHOOK_SECRET:
            return None
        return LinearIntegration(obj).authorized_before_webhooks()

    def validate_config(self, value: Any) -> Any:
        if value is not None and not isinstance(value, dict):
            raise ValidationError("Config must be a JSON object.")
        return value

    def validate_kind(self, value: str) -> str:
        if value == IntegrationKind.SLACK_POSTHOG_CODE.value:
            raise ValidationError("This integration kind is deprecated and can no longer be created.")
        if value not in _PUBLIC_INTEGRATION_KINDS:
            raise ValidationError(f'"{value}" is not a kind that can be connected here.')
        return value

    def create(self, validated_data: Any) -> Any:
        team_id = self.context["team_id"]
        config_in = validated_data.get("config") or {}

        # A kind that borrows another kind's connected app returns on the owner's callback path, so
        # the client posts the path's kind. Both kinds derive the same integration id from the same
        # provider account, so the grant would overwrite the borrowed kind's working integration
        # with a token its API rejects. Promote the state kind before anything keys on it.
        state = config_in.get("state")
        validated_data["kind"] = resolve_aliased_oauth_kind(
            validated_data["kind"], state if isinstance(state, str) else ""
        )
        kind = validated_data["kind"]

        # Setting push identity verification is a security policy change, not a credential upload, so it
        # needs the same admin bar as editing an integration. Without this a plain member could add a
        # *new* APNs integration carrying someone else's bundle_id under a different Apple team id —
        # which sidesteps the overwrite check below, since it creates rather than overwrites — and set
        # `required` on it. The push endpoint resolves the strictest mode across every integration
        # matching a bundle_id, so that would start rejecting the real app's device registrations.
        #
        # `disabled` is gated too, not just the enabling modes. The overwrite check below reads the
        # existing ids before the write, so a member racing the first setup of an integration would
        # still be classified as a create and could land `disabled` over the policy an admin had just
        # written. Omitting the key entirely stays open to members and is what connecting a channel
        # without touching the policy does — that path preserves whatever is already stored.
        requested_verification = config_in.get("push_identity_verification")
        # Registering/clearing public keys is a security-policy change (it decides which signer is
        # trusted), so it carries the same admin bar as the mode. `is not None` covers clearing too.
        requested_public_keys = config_in.get("push_identity_public_keys")
        if (
            requested_verification or requested_public_keys is not None
        ) and not github_callback_state.has_team_management_access(
            self.context["request"].user, self.context["get_team"]()
        ):
            raise PermissionDenied("Changing push identity verification requires project admin access.")

        # `create` is a POST with upsert semantics: each kind's helper except email's does an `update_or_create`
        # keyed on (team, kind, integration_id), so re-submitting the same resource overwrites the
        # existing integration instead of adding a new one. Adding is allowed for any project
        # member. The creator of a Google account or a PostHog connection can also reconnect it because its
        # credentials are personal; every other overwrite still requires admin. The transaction rolls back an
        # unauthorized helper upsert.
        with transaction.atomic():
            existing_integrations = {
                integration.integration_id: integration for integration in IntegrationManager.kinds(kind).list(team_id)
            }
            instance = self._build_integration(validated_data)
            existing_integration = existing_integrations.get(instance.integration_id)
            is_overwrite = existing_integration is not None
            if existing_integration is not None:
                has_management_access = github_callback_state.has_team_management_access(
                    self.context["request"].user, self.context["get_team"]()
                )
                creator_can_manage = existing_integration.can_be_managed_by_creator(
                    getattr(self.context["request"].user, "id", None)
                )
                if not has_management_access and not creator_can_manage:
                    if kind == IntegrationKind.GOOGLE_CALENDAR:
                        raise PermissionDenied(
                            "Only the person who connected this Google account or a project admin can reconnect it."
                        )
                    raise PermissionDenied("Editing an existing integration requires project admin access.")
        # GitHub reports from GitHubIntegration.integration_from_installation_id instead, because it
        # is also created outside this serializer (the App installation callback, agentic
        # provisioning). This branch reaches that same helper, so reporting here too would count a
        # new connection twice.
        if kind != "github":
            report_user_action(
                self.context["request"].user,
                "integration created",
                {"integration_kind": kind, "is_overwrite": is_overwrite},
                team=self.context["get_team"](),
            )
        return instance

    def _build_integration(self, validated_data: Any) -> Any:
        request = self.context["request"]
        team_id = self.context["team_id"]

        if validated_data["kind"] in GoogleCloudIntegration.supported_kinds:
            key_file = request.FILES.get("key")
            if not key_file:
                raise ValidationError("Key file not provided")
            key_info = json.loads(key_file.read().decode("utf-8"))
            instance = GoogleCloudIntegration.integration_from_key(
                validated_data["kind"], key_info, team_id, request.user
            )
            return instance

        elif validated_data["kind"] == "firebase":
            # Support both file upload and JSON config
            key_file = request.FILES.get("key")
            if key_file:
                key_info = json.loads(key_file.read().decode("utf-8"))
            else:
                config = validated_data.get("config", {})
                key_info = config.get("key_info")
                if not key_info:
                    raise ValidationError("Firebase service account key must be provided")
            instance = FirebaseIntegration.integration_from_key(
                key_info,
                team_id,
                request.user,
                push_identity_verification=(validated_data.get("config") or {}).get("push_identity_verification"),
                push_identity_public_keys=(validated_data.get("config") or {}).get("push_identity_public_keys"),
            )
            return instance

        elif validated_data["kind"] == "email":
            config = validated_data.get("config", {})

            serializer = NativeEmailIntegrationSerializer(data=config)
            serializer.is_valid(raise_exception=True)

            get_organization = self.context.get("get_organization")
            if get_organization is None:
                raise ValidationError("Organization context is missing")
            organization_id = str(get_organization().id)

            instance = EmailIntegration.create_native_integration(
                serializer.validated_data,
                team_id=team_id,
                organization_id=organization_id,
                created_by=request.user,
            )
            return instance

        elif validated_data["kind"] == "github":
            config = validated_data.get("config", {})
            return create_team_github_integration_from_oauth_code(
                request=request,
                user=request.user,
                team_id=team_id,
                installation_id=config.get("installation_id"),
                state_token=config.get("state"),
                code=config.get("code"),
            )

        elif validated_data["kind"] == "gitlab":
            config = validated_data.get("config", {})
            hostname = config.get("hostname")
            project_id = config.get("project_id")
            project_access_token = config.get("project_access_token")

            try:
                instance = GitLabIntegration.create_integration(
                    hostname,
                    project_id,
                    project_access_token,
                    team_id,
                    request.user,
                    can_overwrite=github_callback_state.has_team_management_access(
                        request.user, self.context["get_team"]()
                    ),
                )
            except GitLabOverwriteNotAllowed:
                raise PermissionDenied("Editing an existing integration requires project admin access.")
            except GitLabIntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "anthropic":
            config = validated_data.get("config", {})
            api_key = config.get("api_key")
            workspace_label = config.get("workspace_label")
            force = bool(config.get("force", False))

            if not isinstance(api_key, str) or not api_key.strip():
                raise ValidationError("An Anthropic API key must be provided")
            api_key = api_key.strip()
            # Reject control characters / whitespace inside the key — pasted
            # tokens with trailing newlines silently break every Anthropic call.
            if any(ch.isspace() or ord(ch) < 0x20 for ch in api_key):
                raise ValidationError("Anthropic API key must not contain whitespace or control characters")

            if workspace_label is not None:
                if not isinstance(workspace_label, str):
                    raise ValidationError("Workspace label must be a string")
                workspace_label = workspace_label.strip()
                if not workspace_label:
                    workspace_label = None
                elif len(workspace_label) > ANTHROPIC_WORKSPACE_LABEL_MAX_LENGTH:
                    raise ValidationError(
                        f"Workspace label must be {ANTHROPIC_WORKSPACE_LABEL_MAX_LENGTH} characters or fewer"
                    )
                elif workspace_label.startswith(ANTHROPIC_DEFAULT_INTEGRATION_ID_PREFIX):
                    raise ValidationError(
                        f"Workspace label cannot start with '{ANTHROPIC_DEFAULT_INTEGRATION_ID_PREFIX}'"
                    )

            instance = AnthropicIntegration.integration_from_key(
                api_key=api_key,
                team_id=team_id,
                created_by=request.user,
                workspace_label=workspace_label,
                force=force,
            )
            return instance

        elif validated_data["kind"] == "twilio":
            config = validated_data.get("config", {})
            account_sid = config.get("account_sid")
            auth_token = config.get("auth_token")

            if not (account_sid and auth_token):
                raise ValidationError("Account SID and auth token must be provided")

            return TwilioIntegration.integration_from_credentials(
                account_sid=account_sid, auth_token=auth_token, team_id=team_id, created_by=cast(User, request.user)
            )

        elif validated_data["kind"] == "databricks":
            config = validated_data.get("config", {})
            server_hostname = config.get("server_hostname")
            client_id = config.get("client_id")
            client_secret = config.get("client_secret")
            if not (server_hostname and client_id and client_secret):
                raise ValidationError("Server hostname, client ID, and client secret must be provided")

            # ensure all fields are strings
            if not all(isinstance(value, str) for value in [server_hostname, client_id, client_secret]):
                raise ValidationError("Server hostname, client ID, and client secret must be strings")

            try:
                instance = DatabricksIntegration.integration_from_config(
                    team_id=team_id,
                    server_hostname=server_hostname,
                    client_id=client_id,
                    client_secret=client_secret,
                    created_by=request.user,
                )
            except DatabricksIntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "snowflake":
            config = validated_data.get("config", {})
            try:
                instance = SnowflakeIntegration.integration_from_config(
                    team_id=team_id,
                    name=config.get("name"),
                    account=config.get("account"),
                    user=config.get("user"),
                    authentication_type=config.get("authentication_type", "password"),
                    password=config.get("password"),
                    private_key=config.get("private_key"),
                    private_key_passphrase=config.get("private_key_passphrase"),
                    created_by=request.user,
                )
            except SnowflakeIntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "motherduck":
            config = validated_data.get("config", {})
            try:
                instance = MotherDuckIntegration.integration_from_config(
                    team_id=team_id,
                    name=config.get("name"),
                    access_token=config.get("access_token"),
                    created_by=request.user,
                )
            except MotherDuckIntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "google-cloud-service-account":
            config = validated_data.get("config", {})
            service_account_email = config.get("service_account_email")
            project_id = config.get("project_id")
            if not (service_account_email and project_id):
                raise ValidationError("Service account email and project ID must be provided")

            if not all(isinstance(value, str) for value in (service_account_email, project_id)):
                raise ValidationError("Service account email and project ID must be strings")

            get_organization = self.context.get("get_organization")
            if get_organization is None:
                raise ValidationError("Organization context is missing")
            organization_id = str(get_organization().id)

            instance = GoogleCloudServiceAccountIntegration.integration_from_service_account(
                team_id=team_id,
                organization_id=organization_id,
                service_account_email=service_account_email,
                project_id=project_id,
                private_key=config.get("private_key", None),
                private_key_id=config.get("private_key_id", None),
                token_uri=config.get("token_uri", None),
                created_by=request.user,
            )
            return instance

        elif validated_data["kind"] == "azure-blob":
            config = validated_data.get("config", {})
            connection_string = config.get("connection_string")
            if not connection_string:
                raise ValidationError("Connection string must be provided")

            if not isinstance(connection_string, str):
                raise ValidationError("Connection string must be a string")

            try:
                instance = AzureBlobIntegration.integration_from_config(
                    team_id=team_id,
                    connection_string=connection_string,
                    created_by=request.user,
                )
            except AzureBlobIntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "apns":
            config = validated_data.get("config", {})
            signing_key = config.get("signing_key")
            key_id = config.get("key_id")
            team_id_apple = config.get("team_id_apple")
            bundle_id = config.get("bundle_id")
            environment = config.get("environment", "production")

            instance = ApplePushIntegration.integration_from_key(
                signing_key=signing_key,
                key_id=key_id,
                team_id_apple=team_id_apple,
                bundle_id=bundle_id,
                team_id=team_id,
                created_by=request.user,
                environment=environment,
                push_identity_verification=config.get("push_identity_verification"),
                push_identity_public_keys=config.get("push_identity_public_keys"),
            )
            return instance

        elif validated_data["kind"] in ("aws-s3", "aws-kinesis"):
            config = validated_data.get("config", {})

            for key in ("team_id", "created_by", "organization_id"):
                _ = config.pop(key, None)

            get_organization = self.context.get("get_organization")
            if get_organization is None:
                raise ValidationError("Organization context is missing")
            organization_id = str(get_organization().id)

            aws_integration: (
                type[AWSS3RoleBasedIntegration]
                | type[AWSS3Integration]
                | type[AWSKinesisRoleBasedIntegration]
                | type[AWSKinesisIntegration]
            )
            if validated_data["kind"] == "aws-kinesis":
                aws_integration = AWSKinesisRoleBasedIntegration if "aws_role_arn" in config else AWSKinesisIntegration
            else:
                aws_integration = AWSS3RoleBasedIntegration if "aws_role_arn" in config else AWSS3Integration

            try:
                instance = aws_integration.integration_from_config(
                    team_id=team_id,
                    created_by=request.user,
                    organization_id=organization_id,
                    **config,
                )
            except IntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "aws-warehouse-sources":
            config = validated_data.get("config", {})

            for key in ("team_id", "created_by", "organization_id"):
                _ = config.pop(key, None)

            get_organization = self.context.get("get_organization")
            if get_organization is None:
                raise ValidationError("Organization context is missing")

            try:
                instance = AWSWarehouseSourcesRoleBasedIntegration.integration_from_config(
                    team_id=team_id,
                    created_by=request.user,
                    organization_id=str(get_organization().id),
                    **config,
                )
            except IntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "aws-redshift":
            config = validated_data.get("config", {})

            for key in ("team_id", "created_by", "organization_id"):
                _ = config.pop(key, None)

            get_organization = self.context.get("get_organization")
            if get_organization is None:
                raise ValidationError("Organization context is missing")
            organization_id = str(get_organization().id)

            if "aws_role_arn" in config:
                redshift_integration: (
                    type[RedshiftIntegration] | type[AWSRedshiftIntegration] | type[AWSRedshiftRoleBasedIntegration]
                ) = AWSRedshiftRoleBasedIntegration
            elif any(required in config for required in ("aws_access_key_id", "aws_secret_access_key")):
                # Checked before the plain-server keys: AWS-credential configs also carry
                # 'user' (the database user to obtain temporary credentials for).
                redshift_integration = AWSRedshiftIntegration
            elif any(required in config for required in ("host", "port", "user", "password")):
                redshift_integration = RedshiftIntegration
            else:
                raise ValidationError("Missing required inputs")

            try:
                instance = redshift_integration.integration_from_config(
                    team_id=team_id,
                    created_by=request.user,
                    organization_id=organization_id,
                    **config,
                )
            except IntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "s3-compatible":
            config = validated_data.get("config", {})

            for key in ("team_id", "created_by"):
                _ = config.pop(key, None)

            try:
                # SSRF validation of `endpoint_url` happens inside `integration_from_config`.
                instance = S3CompatibleIntegration.integration_from_config(
                    team_id=team_id,
                    created_by=request.user,
                    **config,
                )
            except IntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "postgresql":
            config = validated_data.get("config", {})

            for key in ("team_id", "created_by", "organization_id"):
                _ = config.pop(key, None)

            try:
                instance = PostgreSQLIntegration.integration_from_config(
                    team_id=team_id,
                    created_by=request.user,
                    **config,
                )
            except IntegrationError as e:
                raise ValidationError(str(e))
            return instance

        elif validated_data["kind"] == "twitter-ads":
            return TwitterAdsIntegration.integration_from_callback(
                team_id, request.user, validated_data.get("config") or {}
            )

        elif validated_data["kind"] in OauthIntegration.supported_kinds:
            config = validated_data.get("config")
            if not config or not isinstance(config, dict):
                raise ValidationError({"config": "Config must be provided."})
            if not isinstance(config.get("code"), str) or not config["code"]:
                raise ValidationError({"config": "OAuth authorization code must be provided."})

            # Stripe marketplace installs redirect to /integrations/stripe/callback without
            # a PostHog-minted CSRF state token — Stripe drives the OAuth flow itself.
            # Stripe's Connect-OAuth flow (used by stripe_api_access_type: oauth) does not
            # include `install_signature` in the redirect; that param is only emitted for
            # Stripe Apps install-link OAuth. If a signature is present we verify it; if
            # absent we fall through to the conflict guard for defense-in-depth.
            if validated_data["kind"] == "stripe":
                # The connect mints a token with StripeIntegration.SCOPES that outlives the caller's credential,
                # so only a person's own credential may start it: their session, their personal API key used
                # directly, or an OAuth grant they consented to, called directly rather than through a connection.
                # That refuses every credential whose access ends sooner (ID-JAG, workload, delegated job JWT, any
                # server-minted run token) and every relayed request. A scoped caller must also hold those scopes.
                # Check before the code exchange creates anything.
                authenticator = request.successful_authenticator
                own_credential = type(authenticator) in (SessionAuthentication, PersonalAPIKeyAuthentication) or (
                    type(authenticator) is OAuthAccessTokenAuthentication
                    and authenticator.scope_limit is None
                    and has_authorization_flow_lineage(authenticator.access_token)
                )
                if not own_credential:
                    raise PermissionDenied(
                        "This token can't connect Stripe, because the connection gives Stripe a token that outlives it."
                    )
                if is_impersonated(request):
                    raise PermissionDenied(
                        "You can't connect Stripe while impersonating, because the connection gives Stripe a token "
                        "that keeps working after impersonation ends."
                    )
                missing_scopes = scopes_caller_lacks(request, StripeIntegration.SCOPES.split())
                if missing_scopes:
                    raise InsufficientScope(
                        missing_scopes,
                        detail="Your API key or OAuth token can't connect Stripe, because the connection gives Stripe "
                        f"access with scopes it lacks. Use a key or token that has these scopes: {', '.join(missing_scopes)}.",
                    )

                stripe_user_id = config.get("stripe_user_id")
                state = config.get("state")
                if stripe_user_id and not state:
                    install_signature = config.get("install_signature")
                    if install_signature:
                        user_id = config.get("user_id") or ""
                        account_id = config.get("account_id") or ""
                        if not _verify_stripe_install_signature(
                            state="",
                            user_id=user_id,
                            account_id=account_id,
                            install_signature=install_signature,
                        ):
                            capture_exception(
                                Exception("Stripe marketplace callback rejected: invalid install_signature"),
                                {"team_id": team_id, "stripe_user_id": stripe_user_id},
                            )
                            raise ValidationError(
                                "Stripe install signature could not be verified.",
                                code="stripe_install_signature_invalid",
                            )
                        stripe_marketplace_install_counter.labels(signature_state="verified").inc()
                        logger.info(
                            "stripe.marketplace_install_signature_verified",
                            team_id=team_id,
                            stripe_user_id=stripe_user_id,
                            user_id=request.user.id,
                        )
                    else:
                        stripe_marketplace_install_counter.labels(signature_state="absent").inc()
                        logger.info(
                            "stripe.marketplace_install_no_signature",
                            team_id=team_id,
                            stripe_user_id=stripe_user_id,
                            user_id=request.user.id,
                        )

                    conflicting = any(
                        integration.integration_id != stripe_user_id
                        for integration in IntegrationManager.stripe.oauth.list(team_id)
                    )
                    if conflicting:
                        capture_exception(
                            Exception("Stripe marketplace callback rejected: conflicting integration"),
                            {"team_id": team_id, "stripe_user_id": stripe_user_id},
                        )
                        raise ValidationError(
                            "A different Stripe account is already connected to this team. Disconnect it first.",
                            code="stripe_integration_conflict",
                        )

            try:
                instance = OauthIntegration.integration_from_oauth_response(
                    validated_data["kind"], team_id, request.user, config
                )
            except NotImplementedError:
                raise ValidationError("Kind not configured")

            if validated_data["kind"] == "stripe":
                try:
                    stripe_integration = StripeIntegration(instance)
                    publication = stripe_integration.write_posthog_secrets(team_id, request.user)
                    if publication.unwritten:
                        capture_exception(
                            Exception(f"Stripe secret store not fully written: {', '.join(publication.unwritten)}"),
                            {"team_id": team_id, "integration_id": instance.id},
                        )
                except Exception as e:
                    capture_exception(e)

            return instance

        raise ValidationError("Kind not supported")


@extend_schema_serializer(component_name="IntegrationConfigCreate")
class IntegrationCreateRequestSerializer(IntegrationSerializer):
    """The request schema of a create. A create accepts only the public kinds, so the schema lists them."""

    kind = serializers.ChoiceField(
        choices=PUBLIC_INTEGRATION_KIND_CHOICES,
        help_text="The provider of the integration, for example 'slack' or 'github'.",
    )


class GitHubPrepareCallbackRequestSerializer(serializers.Serializer):
    next = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Relative URL to redirect to after GitHub setup completes (e.g. account-connected for PostHog Desktop).",
    )
    installation_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="GitHub installation ID being managed; binds the seeded update state so a callback can't swap in a different installation.",
    )


class GitHubLinkExistingRequestSerializer(serializers.Serializer):
    discovery_id = serializers.UUIDField(
        required=False, allow_null=True, help_text="Discovery response ID for diagnostics only; grants no authority."
    )
    source_team_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Sibling team in the same organization whose GitHub installation should be reused.",
    )
    installation_id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="GitHub installation ID to link; resolved within the organization when source_team_id is omitted.",
    )


class GitHubAvailableInstallationSerializer(serializers.Serializer):
    installation_id = serializers.CharField(
        help_text="GitHub installation ID to pass to github/link_existing when linking this installation."
    )
    account_name = serializers.CharField(
        allow_null=True,
        help_text="GitHub account (organization or user) the installation belongs to, for display in the picker.",
    )
    account_type = serializers.CharField(
        allow_null=True,
        help_text="GitHub account type, e.g. 'Organization' or 'User'.",
    )
    source_team_id = serializers.IntegerField(
        allow_null=True,
        help_text="A project in the organization that already has this installation linked. "
        "Null when the installation isn't linked to any project yet — it was found via the user's "
        "personal GitHub link and can be adopted by linking it here.",
    )
    source_team_name = serializers.CharField(
        allow_null=True,
        help_text="Name of the project in source_team_id, so the picker can say where the "
        "installation comes from. Null for an installation no project has linked yet.",
    )


class GitHubPersonalDiscoveryStatus(models.TextChoices):
    OK = "ok"
    NOT_CONNECTED = "not_connected"
    UNAVAILABLE = "unavailable"


class GitHubAvailableInstallationsResponseSerializer(serializers.Serializer):
    discovery_id = serializers.UUIDField(help_text="Correlation ID for this discovery response.")
    discovered_at = serializers.DateTimeField(help_text="Time this discovery completed.")
    personal_github_login = serializers.CharField(
        allow_null=True, help_text="GitHub identity of the credential used for personal discovery."
    )
    personal_discovery_status = serializers.ChoiceField(
        choices=GitHubPersonalDiscoveryStatus.choices,
        help_text="Whether personal discovery succeeded, has no connection, or is unavailable.",
    )
    installations = GitHubAvailableInstallationSerializer(
        many=True,
        help_text="GitHub installations available to link to this project: the organization's "
        "existing installations plus any the user's personal GitHub link can see but that aren't "
        "linked to any project yet.",
    )
    personal_github_connected = serializers.BooleanField(
        help_text="Whether the requesting user has a personal GitHub account linked (via Linked "
        "Accounts). Used to prompt for that link when it would surface more installations to adopt.",
    )


class GitHubOAuthAuthorizeRequestSerializer(serializers.Serializer):
    installation_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="GitHub installation ID to carry through the User OAuth flow.",
    )
    next = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Relative URL to redirect to after the OAuth flow completes.",
    )
    connect_from = serializers.ChoiceField(
        required=False,
        choices=["posthog_code"],
        help_text="Originating surface for the connect flow; only 'posthog_code' is recognized.",
    )


class GitHubOAuthAuthorizeResponseSerializer(serializers.Serializer):
    oauth_url = serializers.CharField(help_text="GitHub User OAuth URL the client should redirect to.")


def github_rate_limited_response(exc: GitHubRateLimitError) -> Response:
    """The 429 + Retry-After response for a GitHub rate limit.

    Shared by every GitHub-backed endpoint (integration and user-integration viewsets, signals)
    so the egress ``GitHubRateLimitError`` maps the same way everywhere instead of surfacing a 500.
    """
    response = Response(
        {"detail": "GitHub API rate limit exceeded. Please retry later.", "code": "rate_limited"},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    if exc.retry_after:
        response["Retry-After"] = str(exc.retry_after)
    return response


class IntegrationManagementPermission(TeamMemberStrictManagementPermission):
    def has_permission(self, request: Request, view: APIView) -> bool:
        integration_view = cast("IntegrationViewSet", view)
        if integration_view.action == "destroy":
            return TeamMemberAccessPermission().has_permission(request, view)
        return super().has_permission(request, view)

    def has_object_permission(self, request: Request, view: APIView, obj: object) -> bool:
        integration_view = cast("IntegrationViewSet", view)
        if integration_view.action != "destroy":
            return True
        requesting_level = integration_view.user_permissions.current_team.effective_membership_level
        has_management_access = requesting_level is not None and requesting_level >= OrganizationMembership.Level.ADMIN
        integration = cast(IntegrationRecord, obj)
        return has_management_access or integration.can_be_managed_by_creator(getattr(request.user, "id", None))


class PersonalConnectionRecentAuthPermission(BasePermission):
    """A `posthog` connection is the creator's personal credential, so creating or removing one needs a fresh
    session, like the other personal integrations. Team-shared kinds keep their existing rules."""

    message = TimeSensitiveActionPermission.message
    code = TimeSensitiveActionPermission.code

    def has_permission(self, request: Request, view: APIView) -> bool:
        if getattr(view, "action", None) == "create" and request.data.get("kind") == POSTHOG_CONNECT_KIND:
            return TimeSensitiveActionPermission().has_permission(request, view)
        return True

    def has_object_permission(self, request: Request, view: APIView, obj: object) -> bool:
        if cast(IntegrationRecord, obj).kind == POSTHOG_CONNECT_KIND:
            return TimeSensitiveActionPermission().has_permission(request, view)
        return True


def _points_back_to_posthog(url: str) -> bool:
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        return False
    return bool(scheme) and url_has_allowed_host_and_scheme(url, allowed_hosts={urlsplit(settings.SITE_URL).netloc})


_GITHUB_LINKING_ACTIONS = frozenset(
    {"github_available_installations", "github_link_existing", "github_oauth_authorize"}
)


class DenyWorkloadTokenGitHubLinking(DenyWorkloadAccessToken):
    """Linking reuses a GitHub installation from another project, or one the creator's personal GitHub
    access can see. A workload token is confined to one project and has no personal access to lend."""

    message = "Workload tokens can't link GitHub installations."

    def has_permission(self, request: Request, view: APIView) -> bool:
        if getattr(view, "action", None) not in _GITHUB_LINKING_ACTIONS:
            return True
        return super().has_permission(request, view)


class IntegrationListFilterForm(forms.Form):
    kind = forms.ChoiceField(choices=PUBLIC_INTEGRATION_KIND_CHOICES, required=False)


_EVERY_ROW_ACTIONS = frozenset({"retrieve", "destroy"})


@extend_schema(extensions={"x-product": "integrations"})
@extend_schema_view(
    # The response holds a string kind, because a list can hold kinds that a product registers.
    create=extend_schema(request=IntegrationCreateRequestSerializer, responses={201: IntegrationSerializer}),
)
class IntegrationViewSet(
    TeamAndOrgViewSetMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "integration"
    scope_object_read_actions = [
        "list",
        "retrieve",
        "channels",
        "users",
        "github_repos",
        "github_repository_access",
        "github_branches",
        "github_teams",
        "github_available_installations",
        "jira_projects",
        "jira_assignable_users",
        "linear_teams",
        "linear_team_members",
        "github_assignees",
        "gitlab_members",
        "gitlab_projects",
        "anthropic_managed_agents",
        "anthropic_managed_agent_environments",
        "anthropic_managed_agent_vaults",
        "email_status",
        "domain_connect_check",
    ]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "refresh_github_repos",
        "github_prepare_callback",
        "github_link_existing",
        "github_oauth_authorize",
        "email_verify",
        # Side-effecting POST (emails admins) — a read-only token must not be able to trigger it.
        "request_access",
        "push_tokens",
        "email_update",
        "domain_connect_apply_url",
    ]
    permission_classes = [
        IntegrationManagementPermission,
        PersonalConnectionRecentAuthPermission,
        DenyWorkloadTokenGitHubLinking,
    ]
    serializer_class = IntegrationSerializer
    path_parameters = {
        "pk": PathParameter(type=int, description="A unique integer value identifying this integration."),
    }

    def _visible_to_requester(self, record: IntegrationRecord) -> bool:
        # A `posthog` connection holds the creator's delegated grant into another project plus personal
        # target metadata (account email, region, scopes) in its config, and is only usable by its
        # creator. Unlike team-shared integrations, don't expose other members' connections in
        # list/retrieve — scope `posthog` rows to the requesting user. Other kinds stay team-visible.
        return record.kind != POSTHOG_CONNECT_KIND or record.created_by_id == getattr(self.request.user, "id", None)

    def read_object(self) -> IntegrationRecord | None:
        every_row = self.action in _EVERY_ROW_ACTIONS
        # The list shows every auth type and the warehouse source rows, so typed-in credentials show next to
        # installations and OAuth grants. Destroy accepts every row that the list shows, and skips provider
        # teardown for the rest. The other actions keep to rows with the default auth type, without source rows.
        reader = IntegrationManager.any.with_source_rows() if every_row else IntegrationManager.any
        try:
            record = reader.get(self.team_id, self.kwargs["pk"])
        except IntegrationNotFound:
            return None
        if not self._visible_to_requester(record):
            return None
        if not every_row and record.auth_type != default_auth_type(record.kind).value:
            return None
        return record

    def object_access_ref(self, record: IntegrationRecord) -> ObjectAccessRef:
        return ObjectAccessRef(
            resource="integration", id=str(record.id), team_id=record.team_id, created_by_id=record.created_by_id
        )

    def _list_records(self) -> list[IntegrationRecord]:
        form = IntegrationListFilterForm(self.request.query_params)
        if not form.is_valid():
            raise translate_validation(form.errors)
        kind = form.cleaned_data["kind"]
        records = [
            record
            for record in IntegrationManager.any.with_source_rows().list(self.team_id)
            if self._visible_to_requester(record) and (not kind or record.kind == kind)
        ]
        records = self._filter_by_access_level(records)
        # Pagination needs a total order, or a row can land on neither side of a page boundary. Clients page
        # this list to find one kind, so a dropped row reads as "not configured". Order oldest-first: several
        # clients take the first row of a kind as their default connection.
        return sorted(records, key=lambda record: (record.created_at, record.id))

    def _filter_by_access_level(self, records: list[IntegrationRecord]) -> list[IntegrationRecord]:
        # The same rules as `filter_queryset_by_access_level` applies to a queryset list.
        if is_service_auth(self.request):
            return records
        access = self.user_access_control.list_access_filter(
            "integration", include_all_if_admin=self.request.GET.get("admin_include_all") == "true"
        )
        if access is None:
            return records
        user_id = getattr(self.request.user, "id", None)
        if access.only_allowed:
            return [
                record
                for record in records
                if str(record.id) in access.allowed_ids or (user_id is not None and record.created_by_id == user_id)
            ]
        return [
            record
            for record in records
            if str(record.id) not in access.blocked_ids or (user_id is not None and record.created_by_id == user_id)
        ]

    def handle_exception(self, exc: Exception) -> Response:
        # GitHub rate limits surface from any GitHub-backed action (teams, repos, branches, refresh);
        # map them to 429 + Retry-After once here instead of per action.
        if isinstance(exc, GitHubRateLimitError):
            return github_rate_limited_response(exc)
        return super().handle_exception(exc)

    def dangerously_get_permissions(self):
        base_permissions = [
            IsAuthenticated(),
            APIScopePermission(),
            AccessControlPermission(),
            TeamMemberAccessPermission(),
            PersonalConnectionRecentAuthPermission(),
            DenyWorkloadTokenGitHubLinking(),
        ]
        # Adding an integration only requires project membership. Every edit and removal uses the
        # viewset permission class, including the creator exception for Google account removal.
        if self.action in ("create", "github_link_existing", "github_oauth_authorize", "request_access"):
            return base_permissions
        if self.action == "refresh_github_repos":
            return [*base_permissions, TeamMemberLightManagementPermission()]
        raise NotImplementedError()

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Importing devices writes person properties and tells which distinct IDs have a person.
        if self.action == "push_tokens":
            return ["integration:write", "person:write"]
        return None

    def get_throttles(self):
        if self.action == "refresh_github_repos":
            return [GitHubRepositoryRefreshThrottle(), *super().get_throttles()]
        if self.action == "push_tokens":
            return [PushTokenImportThrottle(), *super().get_throttles()]
        if self.action == "create" and self.request.data.get("kind") == "email":
            return [EmailSenderCreateThrottle(), *super().get_throttles()]
        return super().get_throttles()

    def perform_destroy(self, instance: IntegrationRecord) -> None:
        # Check before the teardown below, which revokes grants at the provider. The delete at the end
        # does not check again, because a check decrypts the inputs of every warehouse source of the team.
        try:
            usages = IntegrationManager.any.with_source_rows().usages(instance.team_id, instance.id)
        except IntegrationNotFound:
            # A concurrent request (a second click, another tab) deleted the row after `get_object`.
            return
        if usages:
            raise _integration_in_use_error(usages)

        if instance.kind == "github":
            live_runs = get_in_progress_runs_for_github_integration(
                team_id=instance.team_id, integration_id=instance.id, user_id=self.request.user.id
            )
            if live_runs.count:
                raise ValidationError(_github_disconnect_blocked_message(live_runs, team_id=instance.team_id))

        # Provider teardown (secret clearing, grant revoke, App uninstall) applies only to the connection
        # that the kind's default auth type describes. A typed-in key or token has no grant to revoke.
        provider_connection = instance.auth_type == default_auth_type(instance.kind).value

        if instance.kind == "stripe" and provider_connection:
            try:
                stripe_integration = StripeIntegration(instance)
                stripe_integration.clear_posthog_secrets()
            except Exception as e:
                capture_exception(e)
        if instance.kind in OauthIntegration.supported_kinds and provider_connection:
            # Disconnecting should sever the grant at the provider too, not just delete our copy
            # of the tokens — otherwise the provider keeps treating the app as authorized.
            try:
                OauthIntegration(instance).revoke_token()
            except NotImplementedError:
                pass  # kind not configured on this instance
            except Exception as e:
                capture_exception(e)
        github_audit = (
            GitHubAudit.project(instance, cast(User, self.request.user))
            if instance.kind == "github" and provider_connection
            else None
        )
        if github_audit is not None and instance.integration_id:
            # Team integrations own the installation; personal ones are subordinate. When the
            # last team integration for an installation is removed, tear it down everywhere:
            # uninstall the App on GitHub and delete the now-orphaned personal integrations.
            # Other teams still sharing the same GitHub account keep it installed.
            is_last_team_reference = not any(
                row.id != instance.id
                for row in IntegrationManager.github.oauth.list_by_external_id(instance.integration_id)
            )
            github_audit.record("disconnect_started", last_reference=is_last_team_reference)
            if not is_last_team_reference:
                github_audit.record("uninstall_completed", outcome="skipped", reason="other_project_references")
            if is_last_team_reference:
                try:
                    outcome = GitHubIntegration.uninstall_app_installation_status(instance.integration_id)
                    github_audit.record("uninstall_completed", outcome=outcome)
                except Exception as e:
                    capture_exception(e)
                    github_audit.record("uninstall_completed", outcome="failed", failure_type=type(e).__name__)
                # Separate try so a DB error deleting personal rows isn't masked by the GitHub call.
                try:
                    personal_rows = list(
                        UserIntegration.objects.filter(kind="github", integration_id=instance.integration_id)
                    )
                    personal_audits = [
                        GitHubAudit.personal(row, cast(User, self.request.user)) for row in personal_rows
                    ]
                    UserIntegration.objects.filter(pk__in=[row.pk for row in personal_rows]).delete()
                    for personal_audit in personal_audits:
                        personal_audit.record(
                            "credential_deleted", after_commit=True, reason="last_project_disconnected"
                        )
                except Exception as e:
                    capture_exception(e)
                    github_audit.record("personal_cleanup_failed", failure_type=type(e).__name__)

        try:
            IntegrationManager.any.with_source_rows().delete(instance.team_id, instance.id, ignore_usages=True)
        except IntegrationNotFound:
            pass  # A concurrent request deleted the row during the teardown.
        except Exception as exc:
            if github_audit:
                github_audit.record("disconnect_failed", stage="project_deletion", failure_type=type(exc).__name__)
            raise
        if github_audit:
            github_audit.record("deleted", after_commit=True, customer_visible=True, outcome="disconnected")

    @action(methods=["GET"], detail=False)
    def authorize(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        kind = request.GET.get("kind")
        next = request.GET.get("next", "")
        token = os.urandom(33).hex()

        if kind == "twitter-ads":
            response = redirect(TwitterAdsIntegration.authorize_url(self.team_id, cast(User, request.user).id, next))
            response.set_cookie(
                "ph_twitter_ads_team_id",
                str(self.team_id),
                max_age=600,
                samesite="Lax",
                secure=request.is_secure(),
                httponly=False,
            )
            return response

        if kind in OauthIntegration.supported_kinds:
            region: str | None = None
            scopes: list[str] | None = None
            if kind == "posthog":
                region = (request.GET.get("region") or "").upper()
                if region not in POSTHOG_CONNECT_ALLOWED_REGIONS:
                    raise ValidationError(f"region must be one of {', '.join(POSTHOG_CONNECT_ALLOWED_REGIONS)}")
                raw_scopes = (request.GET.get("scopes") or "").strip()
                if raw_scopes == "full":
                    scopes = sorted(POSTHOG_CONNECT_GRANTABLE_SCOPES)
                elif raw_scopes == "read_only":
                    scopes = sorted(s for s in POSTHOG_CONNECT_GRANTABLE_SCOPES if s.endswith(":read"))
                else:
                    scopes = [s for s in re.split(r"[,\s]+", raw_scopes) if s] or list(POSTHOG_CONNECT_DEFAULT_SCOPES)
                    invalid = [s for s in scopes if s not in POSTHOG_CONNECT_GRANTABLE_SCOPES]
                    if invalid:
                        raise ValidationError(f"Unsupported connection scopes: {', '.join(invalid)}")
            try:
                auth_url = OauthIntegration.authorize_url(
                    kind, next=next, token=token, region=region, scopes=scopes, team_id=self.team_id
                )
                # Capture the hand-off to the provider's authorize page. A rejection there (e.g.
                # TikTok's "app has been blocked") never returns to us, so this is the only leg we
                # can record — an authorize start with no matching completion is now countable.
                report_user_action(
                    request.user,
                    "integration authorize started",
                    {"integration_kind": kind},
                    team=self.team,
                )
                response = redirect(auth_url)
                # One cookie per flow, so a second connect started before the first one returns (another
                # tab, a double click) does not overwrite the first flow's token. The callback in
                # integrationsLogic.ts reads the cookie whose name ends with the same token prefix.
                # nosemgrep: python.django.security.audit.secure-cookies.django-secure-set-cookie (OAuth state, short-lived, needed for cross-site redirect)
                response.set_cookie(oauth_state_cookie_name(token), token, max_age=OAUTH_STATE_COOKIE_MAX_AGE)

                return response
            except NotImplementedError:
                raise ValidationError("Kind not configured")
        elif kind == "github":
            if next and not is_relative_url(next):
                raise ValidationError("next must be a relative path starting with /")
            state_param = urlencode({"next": next, "token": token})
            installation_url = github_app_install_url(state_param)
            github_callback_state.store_unified_authorize_state(
                GitHubAuthorizeState(
                    token=token,
                    flow=FlowKind.TEAM_INSTALL,
                    user_id=github_callback_state.authenticated_user_id(request),
                    team_id=self.team_id,
                    next_url=next or None,
                ),
            )
            return redirect(installation_url)

        raise ValidationError("Kind not supported")

    @staticmethod
    def _serialize_slack_channel(channel: dict) -> dict:
        return {
            "id": channel["id"],
            "name": channel["name"],
            "is_private": channel["is_private"],
            "is_member": channel.get("is_member", True),
            "is_ext_shared": channel["is_ext_shared"],
            "is_private_without_access": channel.get("is_private_without_access", False),
        }

    @staticmethod
    def _mutate_cached_slack_channels(key: str, mutate: Callable[[dict[str, dict]], bool]) -> None:
        """Apply `mutate` to the cached list's channels, keyed by id, and write the result back.

        `mutate` returns False when it changed nothing, which skips the write.
        """
        backend = caches["default"]
        if not isinstance(backend, RedisCache):
            return
        try:
            client = backend.client
            redis_client = client.get_client(write=True)
            redis_key = client.make_key(key)
            for _ in range(5):
                previous = redis_client.get(redis_key)
                if previous is None or redis_client.pttl(redis_key) <= 0:
                    return
                data = decode_cached_value(client, previous, redis_key)
                channels_by_id = {item["id"]: item for item in data["channels"]}
                if not mutate(channels_by_id):
                    return
                updated = encode_cached_value(client, {**data, "channels": list(channels_by_id.values())}, redis_key)
                # Compare the encoded value so concurrent lookups and list refreshes cannot lose writes.
                if redis_client.eval(
                    """
                    if redis.call('GET', KEYS[1]) == ARGV[1] and redis.call('PTTL', KEYS[1]) > 0 then
                        return redis.call('SET', KEYS[1], ARGV[2], 'XX', 'KEEPTTL')
                    end
                    return false
                    """,
                    1,
                    redis_key,
                    previous,
                    updated,
                ):
                    return
        except (ConnectionInterrupted, RedisError, OSError):
            # The caller already resolved the channel, so a Redis failure here must not turn a
            # successful lookup into a 500. The next list refresh rebuilds the cache.
            logger.warning("slack_channel_cache_update_failed", cache_key=key, exc_info=True)

    @classmethod
    def _cache_slack_channel(cls, key: str, channel: dict) -> None:
        def merge(channels_by_id: dict[str, dict]) -> bool:
            channels_by_id[channel["id"]] = channel
            return True

        cls._mutate_cached_slack_channels(key, merge)

    @classmethod
    def _drop_cached_slack_channel(cls, key: str, channel_id: str) -> None:
        """Remove a channel Slack no longer returns from the cached list.

        It is gone, or no longer visible to the app, so the list has to stop offering it for the
        same reason a rejoined one has to replace its stale copy.
        """

        def drop(channels_by_id: dict[str, dict]) -> bool:
            return channels_by_id.pop(channel_id, None) is not None

        cls._mutate_cached_slack_channels(key, drop)

    @staticmethod
    def _filter_slack_channels_for_search(channels: list[dict], search: str) -> list[dict]:
        visible = [channel for channel in channels if not channel.get("is_private_without_access")]
        query = search.strip()
        if not query:
            return visible
        # Fuzzy-rank by name, then union in any channel whose id contains the query so pasting an id still resolves.
        ranked = fuzzy_filter(query, visible, key=lambda channel: channel["name"])
        ranked_ids = {channel["id"] for channel in ranked}
        id_matches = [
            channel for channel in visible if query.lower() in channel["id"].lower() and channel["id"] not in ranked_ids
        ]
        return ranked + id_matches

    @extend_schema(
        parameters=[SlackChannelsQuerySerializer],
        responses={200: SlackChannelsResponseSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="channels")
    def channels(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind not in SLACK_INTEGRATION_KINDS:
            raise ValidationError("channels endpoint is only supported for Slack integrations")
        slack = SlackIntegration(instance)
        should_include_private_channels: bool = instance.created_by_id == request.user.id
        query_serializer = SlackChannelsQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        # force_refresh is only honored for cookie-session callers — MCP / API-key / OAuth
        # callers always read through the 1h cache so an agent loop can't bypass it.
        is_session_auth = isinstance(request.successful_authenticator, SessionAuthentication)
        force_refresh: bool = is_session_auth and query_serializer.validated_data["force_refresh"]
        authed_user = cast(str | None, instance.config.get("authed_user", {}).get("id")) if instance.config else None
        if not authed_user:
            raise ValidationError("SlackIntegration: Missing authed_user_id in integration config")

        # Key on the Integration row PK (unique per PostHog team × Slack workspace), not
        # integration_id (the Slack workspace id, shared across teams). Two teams that
        # install the same workspace must not share cached private-channel lists.
        key = f"slack/{instance.id}/{should_include_private_channels}/channels"

        channel_id = query_serializer.validated_data["channel_id"]
        if channel_id:
            if not force_refresh:
                data = cache.get(key)
                if data is not None:
                    for channel in data["channels"]:
                        if channel["id"] == channel_id:
                            return Response({"channels": [channel], "next": None, "previous": None})
            # Past the cached list every lookup reaches Slack, and a forced one skips the list
            # altogether, so the same per-minute budget the member lookup uses applies here.
            take_slack_channels_info_budget(instance.id)
            try:
                channel = slack.get_channel_by_id(channel_id, should_include_private_channels, authed_user)
            except SlackApiError as e:
                _reraise_slack_api_error(e)
            if channel:
                serialized_channel = self._serialize_slack_channel(channel)
                self._cache_slack_channel(key, serialized_channel)
                return Response({"channels": [serialized_channel], "next": None, "previous": None})
            # Only a forced lookup reaches Slack for a channel the cached list still holds, so this
            # drops a channel the workspace no longer offers rather than leaving it pickable.
            self._drop_cached_slack_channel(key, channel_id)
            return Response({"channels": [], "next": None, "previous": None})

        search = query_serializer.validated_data["search"]
        limit = query_serializer.validated_data["limit"]
        offset = query_serializer.validated_data["offset"]

        data = cache.get(key)

        if data is None or force_refresh:
            try:
                channels = slack.list_channels(should_include_private_channels, authed_user)
            except SlackApiError as e:
                _reraise_slack_api_error(e)
            data = {
                "channels": [self._serialize_slack_channel(channel) for channel in channels],
                "lastRefreshedAt": timezone.now().isoformat(),
            }
            cache.set(key, data, SLACK_CHANNELS_CACHE_SECONDS)

        filtered_channels = self._filter_slack_channels_for_search(data["channels"], search)
        page = filtered_channels[offset : offset + limit]
        has_more = offset + limit < len(filtered_channels)

        return Response(
            {
                "channels": page,
                "lastRefreshedAt": data.get("lastRefreshedAt"),
                "has_more": has_more,
                **external_page_links(
                    request, offset=offset, limit=limit, next_offset=offset + limit if has_more else None
                ),
            }
        )

    @staticmethod
    def _serialize_slack_user(member: dict) -> dict:
        profile = member.get("profile") or {}
        return {
            "id": member["id"],
            "name": member.get("name", ""),
            "display_name": profile.get("display_name") or member.get("real_name") or member.get("name", ""),
        }

    @staticmethod
    def _filter_slack_users_for_search(users: list[dict], search: str) -> list[dict]:
        query = search.strip()
        if not query:
            return users
        # Fuzzy-rank by display name and handle, then union in any member whose id contains the query
        # so pasting an id still resolves.
        ranked = fuzzy_filter(query, users, key=lambda member: f"{member['display_name']} {member['name']}")
        ranked_ids = {member["id"] for member in ranked}
        id_matches = [
            member for member in users if query.lower() in member["id"].lower() and member["id"] not in ranked_ids
        ]
        return ranked + id_matches

    @extend_schema(
        parameters=[SlackUsersQuerySerializer],
        responses={200: SlackUsersResponseSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="users")
    def users(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind not in SLACK_INTEGRATION_KINDS:
            raise ValidationError("users endpoint is only supported for Slack integrations")
        slack = SlackIntegration(instance)
        query_serializer = SlackUsersQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        # force_refresh is only honored for cookie-session callers — MCP / API-key / OAuth
        # callers always read through the 1h cache so an agent loop can't bypass it.
        is_session_auth = isinstance(request.successful_authenticator, SessionAuthentication)
        force_refresh: bool = is_session_auth and query_serializer.validated_data["force_refresh"]

        # Key on the Integration row PK (unique per PostHog team × Slack workspace), not
        # integration_id (the Slack workspace id, shared across teams).
        key = f"slack/{instance.id}/users"

        user_id = query_serializer.validated_data["user_id"]
        if user_id:
            data = cache.get(key)
            if data is not None:
                for member in data["users"]:
                    if member["id"] == user_id:
                        return Response({"users": [member], "next": None, "previous": None})
            # Cache hits AND misses per id, so a loop over arbitrary ids can't spend the
            # workspace's Slack API quota one uncached users.info call at a time.
            lookup_key = f"slack/{instance.id}/users/{user_id}"
            cached_lookup = cache.get(lookup_key)
            if cached_lookup is not None:
                return Response({"users": cached_lookup, "next": None, "previous": None})
            # The per-id cache doesn't bound a caller cycling through distinct fabricated ids, so
            # also cap how many uncached lookups an integration can send to Slack per minute.
            _take_slack_lookup_budget(
                f"slack/{instance.id}/users_info_budget",
                SLACK_USERS_INFO_LOOKUPS_PER_MINUTE,
                "Too many Slack member lookups. Try again in a minute.",
            )
            try:
                member = slack.get_user_by_id(user_id)
            except SlackApiError as e:
                _reraise_slack_users_api_error(e)
            serialized_lookup = [self._serialize_slack_user(member)] if member else []
            cache.set(lookup_key, serialized_lookup, 60 * 60)
            return Response({"users": serialized_lookup, "next": None, "previous": None})

        search = query_serializer.validated_data["search"]
        limit = query_serializer.validated_data["limit"]
        offset = query_serializer.validated_data["offset"]

        data = cache.get(key)

        if data is not None and force_refresh:
            # Server-side floor under the picker's cooldown: a session user mashing refresh must
            # not spend up to ten Slack API pages per click.
            last_refreshed = parse_datetime(data.get("lastRefreshedAt") or "")
            if (
                last_refreshed is not None
                and (timezone.now() - last_refreshed).total_seconds() < SLACK_USERS_MIN_REFRESH_SECONDS
            ):
                force_refresh = False

        # The refresh floor above compares a value that concurrent requests all read before any of
        # them writes, so it alone can't stop parallel forced refreshes from each enumerating the
        # workspace. Whoever claims this sentinel refreshes; the rest serve the list they have.
        needs_fill = data is None or force_refresh
        filling_key = f"{key}/filling"
        claimed_fill = needs_fill and cache.add(filling_key, 1, 60)

        if needs_fill and not claimed_fill and data is None:
            # Nothing to serve, so a cold-cache burst would otherwise have every request enumerate
            # the workspace at once. Wait for the winner instead, and only enumerate if it never
            # lands — a winner that died must not leave the rest waiting on a list that never comes.
            deadline = time.monotonic() + SLACK_USERS_FILL_WAIT_SECONDS
            while data is None and time.monotonic() < deadline:
                time.sleep(SLACK_USERS_FILL_POLL_SECONDS)
                data = cache.get(key)
            if data is None:
                claimed_fill = cache.add(filling_key, 1, 60)

        if needs_fill and (claimed_fill or data is None):
            try:
                members = slack.list_users()
            except SlackApiError as e:
                _reraise_slack_users_api_error(e)
            finally:
                if claimed_fill:
                    cache.delete(filling_key)
            serialized = sorted(
                (self._serialize_slack_user(member) for member in members),
                key=lambda member: member["display_name"].lower(),
            )
            data = {
                "users": serialized,
                "lastRefreshedAt": timezone.now().isoformat(),
            }
            cache.set(key, data, 60 * 60)  # one hour

        filtered_users = self._filter_slack_users_for_search(data["users"], search)
        page = filtered_users[offset : offset + limit]
        has_more = offset + limit < len(filtered_users)

        return Response(
            {
                "users": page,
                "lastRefreshedAt": data.get("lastRefreshedAt"),
                "has_more": has_more,
                **external_page_links(
                    request, offset=offset, limit=limit, next_offset=offset + limit if has_more else None
                ),
            }
        )

    @action(methods=["GET"], detail=True, url_path="twilio_phone_numbers")
    def twilio_phone_numbers(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        twilio = TwilioIntegration(instance)
        force_refresh: bool = request.query_params.get("force_refresh", "false").lower() == "true"

        key = f"twilio/{instance.integration_id}/phone_numbers"
        data = cache.get(key)

        if data is not None and not force_refresh:
            return Response(data)

        response = {
            "phone_numbers": [
                {
                    "sid": phone_number["sid"],
                    "phone_number": phone_number["phone_number"],
                    "friendly_name": phone_number["friendly_name"],
                }
                for phone_number in twilio.list_twilio_phone_numbers()
            ],
            "lastRefreshedAt": timezone.now().isoformat(),
        }

        cache.set(key, response, 60 * 60)  # one hour
        return Response(response)

    @action(methods=["GET"], detail=True, url_path="google_conversion_actions")
    def conversion_actions(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        google_ads = GoogleAdsIntegration(instance)
        customer_id = request.query_params.get("customerId")
        parent_id = request.query_params.get("parentId")

        try:
            search_stream = google_ads.list_google_ads_conversion_actions(customer_id, parent_id)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as error:
            # Still captured although the user gets a 400: it is the only signal that retries were not enough.
            capture_exception(error)
            raise ValidationError("Google Ads did not respond in time. Try again.") from error

        if not search_stream or "results" not in search_stream[0]:
            return Response({"conversionActions": []})

        conversion_actions = [
            {
                "id": conversionAction["conversionAction"]["id"],
                "name": conversionAction["conversionAction"]["name"],
                "resourceName": conversionAction["conversionAction"]["resourceName"],
            }
            for conversionAction in search_stream[0]["results"]
        ]

        return Response({"conversionActions": conversion_actions})

    @action(methods=["GET"], detail=True, url_path="google_accessible_accounts")
    def accessible_accounts(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        google_ads = GoogleAdsIntegration(instance)

        key = f"google_ads/{google_ads.integration.integration_id}/accessible_accounts"
        data = cache.get(key)

        if data is not None:
            return Response(data)

        response_data = {"accessibleAccounts": google_ads.list_google_ads_accessible_accounts()}
        cache.set(key, response_data, 60)
        return Response(response_data)

    @action(methods=["GET"], detail=True, url_path="linkedin_ads_conversion_rules")
    def linkedin_ad_conversion_rules(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        linkedin_ads = LinkedInAdsIntegration(instance)
        account_id = request.query_params.get("accountId")

        response = linkedin_ads.list_linkedin_ads_conversion_rules(account_id)
        conversion_rules = [
            {
                "id": conversionRule["id"],
                "name": conversionRule["name"],
            }
            for conversionRule in response.get("elements", [])
        ]

        return Response({"conversionRules": conversion_rules})

    @action(methods=["GET"], detail=True, url_path="linkedin_ads_accounts")
    def linkedin_ad_accounts(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        linkedin_ads = LinkedInAdsIntegration(instance)

        accounts = [
            {
                "id": account["id"],
                "name": account["name"],
                "reference": account["reference"],
            }
            for account in linkedin_ads.list_linkedin_ads_accounts().get("elements", [])
        ]

        return Response({"adAccounts": accounts})

    @action(methods=["GET"], detail=True, url_path="clickup_spaces")
    def clickup_spaces(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        clickup = ClickUpIntegration(instance)
        workspace_id = request.query_params.get("workspaceId")

        spaces = [
            {
                "id": space["id"],
                "name": space["name"],
            }
            for space in clickup.list_clickup_spaces(workspace_id)["spaces"]
        ]

        return Response({"spaces": spaces})

    @action(methods=["GET"], detail=True, url_path="clickup_lists")
    def clickup_lists(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        clickup = ClickUpIntegration(instance)
        space_id = request.query_params.get("spaceId")

        all_lists = []

        raw_folders = clickup.list_clickup_folders(space_id)
        for folder in raw_folders.get("folders", []):
            for list_item in folder.get("lists", []):
                all_lists.append(
                    {
                        "id": list_item["id"],
                        "name": list_item["name"],
                        "folder_id": folder["id"],
                        "folder_name": folder["name"],
                    }
                )

        raw_folderless_lists = clickup.list_clickup_folderless_lists(space_id)
        for list_item in raw_folderless_lists.get("lists", []):
            all_lists.append(
                {
                    "id": list_item["id"],
                    "name": list_item["name"],
                }
            )

        return Response({"lists": all_lists})

    @action(methods=["GET"], detail=True, url_path="clickup_workspaces")
    def clickup_workspaces(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        instance = _ensure_oauth_token_valid(instance)
        clickup = ClickUpIntegration(instance)

        workspaces = [
            {
                "id": workspace["id"],
                "name": workspace["name"],
            }
            for workspace in clickup.list_clickup_workspaces()["teams"]
        ]

        return Response({"workspaces": workspaces})

    @extend_schema(responses={200: LinearTeamsResponseSerializer})
    @action(methods=["GET"], detail=True, url_path="linear_teams")
    def linear_teams(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind != "linear":
            raise ValidationError("linear_teams endpoint is only supported for Linear integrations")
        instance = _ensure_oauth_token_valid(instance)
        linear = LinearIntegration(instance)
        return Response({"teams": linear.list_teams()})

    @extend_schema(
        parameters=[LinearTeamMembersQuerySerializer], responses={200: IntegrationAssigneesResponseSerializer}
    )
    @action(methods=["GET"], detail=True, url_path="linear_team_members")
    def linear_team_members(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = LinearTeamMembersQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if instance.kind != "linear":
            raise ValidationError("linear_team_members endpoint is only supported for Linear integrations")
        instance = _ensure_oauth_token_valid(instance)
        query = query_serializer.validated_data
        return assignees_response(lambda: LinearIntegration(instance).list_assignees(query["team_id"], query["search"]))

    @extend_schema(operation_id="integrations_anthropic_managed_agents_retrieve")
    @action(methods=["GET"], detail=True, url_path="anthropic_managed_agents")
    def anthropic_managed_agents(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._anthropic_managed_list_response(request, resource="agents")

    @extend_schema(operation_id="integrations_anthropic_managed_agent_envs_retrieve")
    @action(methods=["GET"], detail=True, url_path="anthropic_managed_agent_environments")
    def anthropic_managed_agent_environments(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._anthropic_managed_list_response(request, resource="environments")

    @extend_schema(operation_id="integrations_anthropic_managed_agent_vaults_retrieve")
    @action(methods=["GET"], detail=True, url_path="anthropic_managed_agent_vaults")
    def anthropic_managed_agent_vaults(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._anthropic_managed_list_response(request, resource="vaults")

    def _anthropic_managed_list_response(self, request: Request, *, resource: str) -> Response:
        from anthropic import (  # noqa: PLC0415
            APIConnectionError,
            APIStatusError,
            AuthenticationError,
            PermissionDeniedError,
        )

        instance = self._get_anthropic_integration_or_400()

        try:
            limit = int(request.query_params.get("limit", ANTHROPIC_MANAGED_AGENT_LIST_PAGE_LIMIT))
        except (TypeError, ValueError):
            raise ValidationError("`limit` must be an integer")
        after = request.query_params.get("after") or None
        force_refresh = request.query_params.get("force_refresh", "false").lower() == "true"

        # Cache only the default first page; paginated requests bypass the
        # cache because the cursor reflects upstream state we shouldn't pin.
        cache_eligible = not after and limit == ANTHROPIC_MANAGED_AGENT_LIST_PAGE_LIMIT
        cache_key = f"anthropic/{instance.id}/{resource}"
        if cache_eligible and not force_refresh:
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached)

        try:
            anthropic = AnthropicIntegration(instance)
            data, next_cursor = self._anthropic_resource_list(anthropic, resource=resource, after=after, limit=limit)
        except AuthenticationError:
            self._record_anthropic_auth_failure(instance, "Anthropic API key is no longer valid")
            raise ValidationError("Anthropic API key is no longer valid. Please reconnect the integration.")
        except PermissionDeniedError:
            self._record_anthropic_auth_failure(instance, "Anthropic API key is missing required permissions")
            raise ValidationError(
                "Anthropic API key is missing required permissions. Please reconnect with a key that has access "
                "to the Managed Agents beta."
            )
        except APIConnectionError:
            logger.warning("anthropic_list_connection_error", resource=resource, exc_info=True)
            raise ValidationError("Could not reach Anthropic. Please try again.")
        except APIStatusError as e:
            logger.warning("anthropic_list_status_error", resource=resource, status_code=e.status_code, exc_info=True)
            raise ValidationError(f"Anthropic returned an error (HTTP {e.status_code}). Please try again.")

        body: dict[str, Any] = {"next_cursor": next_cursor, "has_more": bool(next_cursor)}
        if resource == "agents":
            body["agents"] = [
                {
                    "id": agent["id"],
                    "name": agent.get("name", agent["id"]),
                    "version": agent.get("version"),
                }
                for agent in data
                if "id" in agent
            ]
        elif resource == "environments":
            body["environments"] = [
                {"id": env["id"], "name": env.get("name", env["id"])} for env in data if "id" in env
            ]
        else:  # vaults
            body["vaults"] = [
                {"id": vault["id"], "display_name": vault.get("display_name", vault["id"])}
                for vault in data
                if "id" in vault
            ]

        if cache_eligible:
            cache.set(cache_key, body, 60 * 5)  # 5 minutes — UI dropdown freshness window

        return Response(body)

    def _get_anthropic_integration_or_400(self) -> IntegrationRecord:
        instance = self.get_object()
        if instance.kind != IntegrationKind.ANTHROPIC.value:
            raise ValidationError(f"Integration {instance.id} is not an Anthropic integration (kind={instance.kind!r})")
        return instance

    @staticmethod
    def _anthropic_resource_list(
        anthropic: AnthropicIntegration, *, resource: str, after: str | None, limit: int
    ) -> tuple[list[dict], str | None]:
        if resource == "agents":
            return anthropic.list_managed_agents(after=after, limit=limit)
        if resource == "environments":
            return anthropic.list_managed_agent_environments(after=after, limit=limit)
        if resource == "vaults":
            return anthropic.list_managed_agent_vaults(after=after, limit=limit)
        raise ValueError(f"unknown anthropic managed-agents resource: {resource!r}")

    @staticmethod
    def _record_anthropic_auth_failure(instance: IntegrationRecord, message: str) -> None:
        if instance.errors != ERROR_TOKEN_REFRESH_FAILED:
            IntegrationManager.anthropic.token.update(instance.team_id, instance.id, errors=ERROR_TOKEN_REFRESH_FAILED)
        logger.warning("anthropic_managed_list_auth_failure", integration_id=instance.id, message=message)

    @extend_schema(
        parameters=[GitHubReposQuerySerializer],
        responses={200: GitHubReposResponseSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="github_repos")
    def github_repos(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = GitHubReposQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if instance.kind != "github":
            raise ValidationError("github_repos endpoint is only supported for GitHub integrations")
        return Response(
            github_repos_page(
                request,
                GitHubIntegration(instance, source="integrations_api", priority=Priority.CRITICAL),
                query_serializer.validated_data,
            )
        )

    @validated_request(
        query_serializer=GitHubRepositoryAccessQuerySerializer,
        responses={200: GitHubRepositoryAccessResponseSerializer, 503: ErrorResponseSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="github_repository_access")
    def github_repository_access(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind != "github":
            raise ValidationError("github_repository_access endpoint is only supported for GitHub integrations")
        github = GitHubIntegration(instance, source="integrations_api", priority=Priority.CRITICAL)
        repository = request.validated_query_data.get("repository")
        try:
            if repository:
                available = github.installation_can_access_repository(repository, raise_on_transient=True)
            else:
                repositories, _ = github.list_repositories(per_page=1)
                available = bool(repositories)
        except GitHubIntegrationError as error:
            if error.status_code in (401, 403, 404) or github.installation_unavailable():
                available = False
            else:
                return Response(
                    {"error": "Couldn't check GitHub access. Try again in a moment."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        return Response({"available": available})

    @extend_schema(parameters=[GitHubAssigneesQuerySerializer], responses={200: IntegrationAssigneesResponseSerializer})
    @action(methods=["GET"], detail=True, url_path="github_assignees")
    def github_assignees(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = GitHubAssigneesQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if instance.kind != "github":
            raise ValidationError("github_assignees endpoint is only supported for GitHub integrations")
        query = query_serializer.validated_data
        return assignees_response(
            lambda: GitHubIntegration(instance, source="integrations_api", priority=Priority.CRITICAL).list_assignees(
                query["repository"], query["search"]
            )
        )

    @extend_schema(request=GitHubPrepareCallbackRequestSerializer, responses={204: None})
    @action(methods=["POST"], detail=False, url_path="github/prepare_callback")
    def github_prepare_callback(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Seed GitHub setup callback state without redirecting to GitHub.

        Used when the user opens an existing installation's settings on github.com (e.g. PostHog
        Code "Update in GitHub") so the subsequent Setup URL redirect can be validated.
        """
        serializer = GitHubPrepareCallbackRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        next_url = str(serializer.validated_data.get("next") or "")
        if next_url and not is_relative_url(next_url):
            raise ValidationError("next must be a relative path starting with /")
        installation_id = str(serializer.validated_data.get("installation_id") or "") or None
        if installation_id is not None and not is_valid_github_installation_id(installation_id):
            raise ValidationError("Invalid installation_id")
        token = os.urandom(33).hex()
        github_callback_state.store_unified_authorize_state(
            GitHubAuthorizeState(
                token=token,
                flow=FlowKind.TEAM_UPDATE,
                user_id=github_callback_state.authenticated_user_id(request),
                team_id=self.team_id,
                installation_id=installation_id,
                next_url=next_url or None,
            ),
        )
        return Response(status=204)

    @extend_schema(responses={200: GitHubAvailableInstallationsResponseSerializer})
    @action(methods=["GET"], detail=False, url_path="github/available_installations")
    def github_available_installations(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List GitHub installations this project can link.

        A GitHub App installs once per organization, so a second project links an existing
        installation rather than reinstalling. This backs the picker: when more than one option
        exists, the client passes the chosen installation_id to github/link_existing. The list also
        includes installations the user's personal GitHub link can see but that aren't linked to any
        project yet (``source_team_id: null``) — orphan installations approved on GitHub outside
        PostHog's callback, which ``github/link_existing`` can adopt.
        """
        user = cast(User, request.user)
        discovery = PersonalGitHubDiscovery(
            audit=GitHubAudit(organization_id=self.organization.id, team_id=self.team_id, user=user),
            discovery_id=str(uuid4()),
        )
        installations = list_org_github_installations(
            user=user,
            organization=self.organization,
            exclude_team_id=self.team_id,
            discovery=discovery,
        )
        payload = {
            "installations": GitHubAvailableInstallationSerializer(installations, many=True).data,
            "personal_github_connected": user_has_personal_github_integration(user),
            "personal_github_login": discovery.login,
            "personal_discovery_status": discovery.status,
            "discovery_id": discovery.discovery_id,
            "discovered_at": timezone.now().isoformat(),
        }
        discovery.audit.record("discovery_completed", discovery_id=discovery.discovery_id, response=payload)
        return Response(payload, headers={"Cache-Control": "private, no-store"})

    @extend_schema(
        request=GitHubLinkExistingRequestSerializer,
        responses={200: IntegrationSerializer},
    )
    @action(methods=["POST"], detail=False, url_path="github/link_existing")
    def github_link_existing(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Reuse a GitHub installation already linked to a sibling team in the same organization."""
        serializer = GitHubLinkExistingRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        discovery_id = str(serializer.validated_data.get("discovery_id") or "")
        audit = GitHubAudit(organization_id=self.organization.id, team_id=self.team_id, user=cast(User, request.user))
        selected_id = serializer.validated_data.get("installation_id")
        selected_id = selected_id if is_valid_github_installation_id(selected_id) else None
        audit.record("link_started", discovery_id=discovery_id, installation_id=selected_id)
        try:
            instance = link_existing_team_github_integration(
                user=cast(User, request.user),
                organization=self.organization,
                team_id=self.team_id,
                source_team_id=serializer.validated_data.get("source_team_id"),
                installation_id_param=serializer.validated_data.get("installation_id"),
                discovery_id=discovery_id,
            )
        except ValidationError as exc:
            audit.record(
                "link_rejected",
                discovery_id=discovery_id,
                installation_id=selected_id,
                rejection_reason=exc.get_codes(),
            )
            raise
        except Exception as exc:
            audit.record(
                "link_failed", discovery_id=discovery_id, installation_id=selected_id, failure_type=type(exc).__name__
            )
            raise
        audit.record(
            "link_completed",
            discovery_id=discovery_id,
            installation_id=instance.integration_id,
            linked_integration_id=instance.id,
            after_commit=True,
        )
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        request=GitHubOAuthAuthorizeRequestSerializer,
        responses={200: GitHubOAuthAuthorizeResponseSerializer},
    )
    @action(methods=["POST"], detail=False, url_path="github/oauth_authorize")
    def github_oauth_authorize(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Mint a User OAuth URL to bootstrap a fresh `code` when the install flow returns without one."""
        oauth_url = build_team_oauth_authorize_url(
            user_id=cast(User, request.user).id,
            team_id=self.team_id,
            installation_id=str(request.data.get("installation_id") or ""),
            next_url=str(request.data.get("next") or ""),
            connect_from=request.data.get("connect_from")
            if request.data.get("connect_from") == "posthog_code"
            else None,
        )
        return Response({"oauth_url": oauth_url})

    @extend_schema(
        request=IntegrationAccessRequestSerializer,
        responses={200: IntegrationAccessRequestResponseSerializer},
    )
    @action(methods=["POST"], detail=False, url_path="request_access")
    def request_access(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Notify project admins that a member is requesting an integration be connected."""
        # Members only — admins can connect integrations themselves, so there's nobody to ask.
        requesting_level = self.user_permissions.current_team.effective_membership_level
        if requesting_level is None or requesting_level >= OrganizationMembership.Level.ADMIN:
            raise PermissionDenied("Only members can request access; admins can connect integrations directly.")

        serializer = IntegrationAccessRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        send_integration_access_request.delay(
            team_id=self.team_id,
            requesting_user_id=cast(User, request.user).id,
            kind=serializer.validated_data["kind"],
            reason=serializer.validated_data["reason"],
        )
        # Keep the free-text reason out of properties (PII + cardinality); a length signal is enough.
        report_user_action(
            cast(User, request.user),
            "integration access requested",
            {
                "integration_kind": serializer.validated_data["kind"],
                "requester_level": requesting_level,
                "reason_length": len(serializer.validated_data["reason"]),
            },
            team=self.team,
            request=request,
        )
        return Response({"success": True})

    @extend_schema(request=None, responses={200: GitHubReposRefreshResponseSerializer})
    @action(methods=["POST"], detail=True, url_path="github_repos/refresh")
    def refresh_github_repos(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind != "github":
            raise ValidationError("refresh_github_repos endpoint is only supported for GitHub integrations")
        github = GitHubIntegration(instance, source="integrations_api", priority=Priority.CRITICAL)
        try:
            repositories = github.sync_repository_cache(
                min_refresh_interval_seconds=GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS
            )
        except GitHubIntegrationError as err:
            # A refresh against an installation GitHub has since removed marks it unavailable; report
            # that as a state rather than a failure so the UI can offer removal instead of a retry loop.
            if not github.installation_unavailable():
                capture_exception(err)
                raise ValidationError(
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
        parameters=[GitHubTeamsQuerySerializer],
        responses={200: GitHubTeamsResponseSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="github_teams")
    def github_teams(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = GitHubTeamsQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        search = query_serializer.validated_data["search"]
        limit = query_serializer.validated_data["limit"]
        offset = query_serializer.validated_data["offset"]

        github = GitHubIntegration(self.get_object(), source="integrations_api", priority=Priority.CRITICAL)
        try:
            teams, has_more = github.list_teams(search=search, limit=limit, offset=offset)
        except GitHubIntegrationError as err:
            capture_exception(err)
            raise ValidationError(
                "Unable to fetch GitHub teams. Please check integration settings and try again."
            ) from err

        next_offset = offset + limit if has_more else None
        return Response(
            {
                "teams": teams,
                "has_more": has_more,
                **external_page_links(request, offset=offset, limit=limit, next_offset=next_offset),
            }
        )

    @extend_schema(
        parameters=[GitHubBranchesQuerySerializer],
        responses={200: GitHubBranchesResponseSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="github_branches")
    def github_branches(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        params = GitHubBranchesQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        repo: str = params.validated_data["repo"]
        search: str = params.validated_data["search"]
        limit: int = params.validated_data["limit"]
        offset: int = params.validated_data["offset"]

        validate_github_repository_name(repo)

        instance = self.get_object()
        if instance.kind != "github":
            raise ValidationError("github_branches endpoint is only supported for GitHub integrations")
        github = GitHubIntegration(instance, source="github_branch_picker", priority=Priority.CRITICAL)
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

    @extend_schema(responses={200: JiraProjectsResponseSerializer})
    @action(methods=["GET"], detail=True, url_path="jira_projects")
    def jira_projects(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind != "jira":
            raise ValidationError("jira_projects endpoint is only supported for Jira integrations")
        instance = _ensure_oauth_token_valid(instance)
        jira = JiraIntegration(instance)
        return Response({"projects": jira.list_projects()})

    @extend_schema(
        parameters=[JiraAssignableUsersQuerySerializer], responses={200: IntegrationAssigneesResponseSerializer}
    )
    @action(methods=["GET"], detail=True, url_path="jira_assignable_users")
    def jira_assignable_users(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = JiraAssignableUsersQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if instance.kind != "jira":
            raise ValidationError("jira_assignable_users endpoint is only supported for Jira integrations")
        instance = _ensure_oauth_token_valid(instance)
        query = query_serializer.validated_data
        return assignees_response(
            lambda: JiraIntegration(instance).list_assignees(query["project_key"], query["search"])
        )

    @extend_schema(
        parameters=[IntegrationAssigneesQuerySerializer], responses={200: IntegrationAssigneesResponseSerializer}
    )
    @action(methods=["GET"], detail=True, url_path="gitlab_members")
    def gitlab_members(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = IntegrationAssigneesQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if instance.kind != "gitlab":
            raise ValidationError("gitlab_members endpoint is only supported for GitLab integrations")
        search = query_serializer.validated_data["search"]
        return assignees_response(lambda: GitLabIntegration(instance).list_assignees(search))

    @extend_schema(parameters=[GitLabProjectsQuerySerializer], responses={200: GitLabProjectsResponseSerializer})
    @action(methods=["GET"], detail=True, url_path="gitlab_projects")
    def gitlab_projects(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query_serializer = GitLabProjectsQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if instance.kind != "gitlab":
            raise ValidationError("gitlab_projects endpoint is only supported for GitLab integrations")
        gitlab = GitLabIntegration(instance)
        search = query_serializer.validated_data["search"].strip().lower()
        try:
            # A connection covers the project it was set up for. A broader token must not let every
            # project member see the other private projects it can reach.
            deadline = time.monotonic() + 10.0
            project = gitlab.get_pushable_project(gitlab.project_path) if gitlab.project_path else None
            projects = [project] if project and search in project.path_with_namespace.lower() else []
            remaining = deadline - time.monotonic()
            token_info = gitlab.credentials.describe(timeout=remaining) if remaining > 0 else None
        except GitLabIntegrationError as error:
            raise ValidationError(str(error))
        except requests.RequestException as error:
            raise ValidationError("Could not connect to GitLab. Try again.") from error
        return Response(
            GitLabProjectsResponseSerializer(
                {
                    "projects": projects,
                    "missing_scopes": list(token_info.missing_task_scopes) if token_info else [],
                    "token_expires_at": token_info.expires_at if token_info else None,
                }
            ).data
        )

    @validated_request(
        PushTokenImportRequestSerializer,
        responses={
            200: OpenApiResponse(response=PushTokenImportResponseSerializer, description="Import outcome."),
            400: OpenApiResponse(description="The rows are invalid, or the integration is not a push channel."),
            429: OpenApiResponse(description="Too many imports for this project. Retry after a minute."),
        },
        summary="Import push device tokens",
        description="Register existing device tokens, for example exported from another provider, on this push "
        "channel. Each token is stored encrypted on its person, as the mobile SDK stores it. A row fails when no "
        "person has its distinct ID, unless create_missing_persons is set, or when the token is the wrong kind for "
        "the channel. Send dry_run first to see every failure without storing anything.",
    )
    @action(methods=["POST"], detail=True, url_path="push_tokens")
    def push_tokens(self, request: ValidatedRequest, **kwargs) -> Response:
        # Session users skip API scopes, and access control checks only the integration scope_object.
        if not self.user_access_control.check_access_level_for_resource("person", "editor"):
            raise PermissionDenied("You need edit access to persons to import push devices.")
        integration = self.get_object()
        if not push_channel_app_id(integration):
            raise ValidationError("Device tokens can only be imported into an APNs or Firebase push channel.")
        data = request.validated_data
        result = import_push_tokens(
            integration,
            data["subscriptions"],
            self.team.api_token,
            dry_run=data["dry_run"],
            create_missing_persons=data["create_missing_persons"],
            import_id=data["import_id"],
        )
        return Response(
            PushTokenImportResponseSerializer(
                {
                    "imported": result.imported,
                    "dry_run": result.dry_run,
                    "failed": result.failed,
                    "failed_distinct_ids": result.failed_distinct_ids,
                }
            ).data
        )

    @extend_schema(
        request=None,
        responses={
            200: EmailDomainVerificationSerializer,
            429: OpenApiResponse(description="The project checked its sending domains too many times."),
        },
        summary="Verify an email sending domain",
        description="Ask SES to check the domain's DNS records again. When SES has verified the domain, mark "
        "the domain's senders as verified so they can send. Call it once email/status reports status verified.",
    )
    @action(methods=["POST"], detail=True, url_path="email/verify")
    def email_verify(self, request: Request, **kwargs: Any) -> Response:
        email = self._get_email_integration()
        self._consume_email_verify_budget(email.integration.config.get("domain", ""))
        verification_result = email.verify(
            on_domain_verified=lambda: self._report_email_domain_verified(request, email.integration)
        )
        return Response(verification_result)

    @validated_request(
        query_serializer=EmailDomainStatusQuerySerializer,
        responses={
            200: EmailDomainStatusSerializer,
            429: OpenApiResponse(
                description="The project checked its sending domains too many times and no earlier result is "
                "recorded. Poll again after Retry-After."
            ),
            503: OpenApiResponse(
                description="The email provider could not be reached. The error code is email_provider_unavailable. "
                "Nothing changed, so poll again."
            ),
        },
        summary="Get email sending domain status",
        description="Read the setup progress of an email sender's domain from SES and public DNS without "
        "changing either. Poll this until status is verified, then call email/verify once so the sender can send.",
    )
    @action(methods=["GET"], detail=True, url_path="email/status")
    def email_status(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        instance = self.get_object()
        if instance.kind != "email":
            raise ValidationError("email/status is only supported for email integrations")
        try:
            report = EmailIntegration(instance).status(refresh=request.validated_query_data["refresh"])
        except EmailProviderUnavailableError as error:
            raise EmailProviderUnavailable() from error
        return Response(EmailDomainStatusSerializer(report).data)

    def _consume_email_verify_budget(self, domain: str) -> None:
        for key, budget in (
            (f"email_domain_verify_domain_rate:{self.team_id}:{domain}", EMAIL_DOMAIN_VERIFY_PER_DOMAIN_BUDGET),
            (f"email_domain_verify_rate:{self.team_id}", EMAIL_DOMAIN_VERIFY_BUDGET),
        ):
            decision = consume_or_local(key, budget, fallback=EMAIL_DOMAIN_VERIFY_FALLBACK_BUDGET)
            if not decision.allowed:
                raise EmailDomainCheckThrottled(decision.retry_after)

    def _report_email_domain_verified(self, request: Request, instance: IntegrationRecord) -> None:
        report_user_action(
            request.user,
            "email domain verified",
            {
                "method": self._email_domain_setup_method(request, instance),
                "seconds_since_created": int((timezone.now() - instance.created_at).total_seconds()),
                "previous_email_providers": self._previous_email_providers(instance),
            },
            team=self.team,
            organization=self.team.organization,
        )

    # The domain is already verified when this runs, so a failed lookup must not fail the request.
    @staticmethod
    def _previous_email_providers(instance: IntegrationRecord) -> list[str] | None:
        try:
            return lookup_existing_email_tools_when_answered(
                extract_root_domain_and_host(instance.config["domain"]).root_domain
            )
        except Exception as e:
            capture_exception(e)
            return None

    @staticmethod
    def _email_domain_setup_method(request: Request, instance: IntegrationRecord) -> str:
        if isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication | OAuthAccessTokenAuthentication):
            return "agent"
        return instance.config.get("setup_method", "manual")

    @validated_request(
        EmailSenderUpdateRequestSerializer,
        responses={200: IntegrationSerializer},
        summary="Update an email sender",
    )
    @action(methods=["PATCH"], detail=True, url_path="email")
    def email_update(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        email = self._get_email_integration()
        config = request.validated_data["config"]
        scoped = get_authenticator_scopes(request.successful_authenticator) is not None
        email.reject_address_change(config["email"])
        email.update_native_integration(config, email.integration.team_id, keep_shared_mail_from=scoped)
        return Response(IntegrationSerializer(email.integration).data)

    def _get_email_integration(self) -> EmailIntegration:
        instance = self.get_object()
        if instance.kind != "email":
            raise ValidationError("This endpoint is only supported for email integrations")
        return EmailIntegration(instance)

    @validated_request(
        query_serializer=EmailDomainConnectCheckQuerySerializer,
        responses={200: EmailDomainConnectCheckSerializer},
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["GET"], detail=False, url_path="domain-connect/check")
    def domain_connect_check(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        # Extract root domain so subdomains (e.g. ph.example.com) resolve correctly
        domain_parts = extract_root_domain_and_host(request.validated_query_data["domain"])
        result = discover_domain_connect(domain_parts.root_domain)
        include_email_setup = request.validated_query_data["include_email_setup"]
        dns_host = lookup_dns_host(domain_parts.root_domain) if include_email_setup else None
        return Response(
            {
                "supported": result is not None,
                "provider_name": result["provider_name"] if result else None,
                "available_providers": get_available_providers() if result is None else [],
                "dns_host": EmailDomainDnsHostSerializer(dns_host).data if dns_host else None,
                "existing_email_tools": lookup_existing_email_tools(domain_parts.root_domain)
                if include_email_setup
                else [],
            }
        )

    @validated_request(
        DomainConnectApplyUrlRequestSerializer,
        responses={
            200: DomainConnectApplyUrlResponseSerializer,
            429: OpenApiResponse(description="The project checked its sending domains too many times."),
        },
        summary="Generate a Domain Connect apply URL",
        description=(
            "Build the signed URL that sends a person to their DNS host to approve the records for an email "
            "sending domain or a reverse proxy domain."
        ),
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["POST"], detail=False, url_path="domain-connect/apply-url")
    def domain_connect_apply_url(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        context = data["context"]
        redirect_uri = data.get("redirect_uri")
        if get_authenticator_scopes(request.successful_authenticator) is not None:
            self._check_scoped_domain_connect_request(context, redirect_uri)
        provider_endpoint = data.get("provider_endpoint")

        if context == "email":
            integration_id = data["integration_id"]
            try:
                # Checked like email/verify, before the budget, so a request that can't edit the sender spends none.
                sender = IntegrationManager.email.credentials.get(self.team_id, integration_id)
                self.check_object_permissions(request, sender)
                # Resolving the context runs the same SES verify as email/verify, so it spends the same budget.
                self._consume_email_verify_budget(sender.config.get("domain", ""))
                resolved = resolve_email_context(
                    integration_id,
                    self.team_id,
                    on_domain_verified=lambda instance: self._report_email_domain_verified(request, instance),
                )
            except IntegrationNotFound:
                raise NotFound("Email integration not found.")
            except ValueError as e:
                capture_exception(e, {"integration_id": integration_id, "team_id": self.team_id, "context": context})
                raise ValidationError(
                    "Validation error resolving email context. Please try again later or contact support."
                )
        else:
            proxy_record_id = data["proxy_record_id"]
            organization = self.organization
            try:
                resolved = resolve_proxy_context(str(proxy_record_id), str(organization.id))
            except ProxyRecord.DoesNotExist:
                raise NotFound("No reverse proxy record with this proxy_record_id exists in this organization.")
            except ValueError as e:
                capture_exception(
                    e, {"proxy_record_id": proxy_record_id, "organization_id": organization.id, "context": context}
                )
                raise ValidationError(
                    "Validation error resolving proxy context. Please try again later or contact support."
                )

        try:
            url = generate_apply_url(
                domain=resolved.root_domain,
                service_id=resolved.service_id,
                variables=resolved.variables,
                host=resolved.host,
                provider_endpoint=provider_endpoint,
                redirect_uri=redirect_uri,
                group_ids=resolved.group_ids,
            )
        except DomainConnectSigningKeyMissing as e:
            capture_exception(
                e, {"context": context, "domain": resolved.root_domain, "provider_endpoint": provider_endpoint}
            )
            raise ValidationError(
                "Automatic DNS configuration is temporarily unavailable for this provider. "
                "Please configure your DNS records manually."
            )
        except ValueError as e:
            capture_exception(
                e,
                {
                    "context": context,
                    "domain": resolved.root_domain,
                    "service_id": resolved.service_id,
                    "host": resolved.host,
                    "provider_endpoint": provider_endpoint,
                    "redirect_uri": redirect_uri,
                },
            )
            raise ValidationError("Error generating apply URL. Please try again later or contact support.")

        if context == "email":
            self._record_email_setup_method(integration_id, "auto")
        return Response({"url": url})

    def _record_email_setup_method(self, integration_id: int, setup_method: str) -> None:
        IntegrationManager.email.credentials.update(
            self.team_id, integration_id, config_patch={"setup_method": setup_method}
        )

    @staticmethod
    def _check_scoped_domain_connect_request(context: str, redirect_uri: str | None) -> None:
        if context != "email":
            raise PermissionDenied("Scoped credentials only support email Domain Connect.")
        if redirect_uri and not _points_back_to_posthog(redirect_uri):
            raise ValidationError("redirect_uri must point back to PostHog.")

    # Defined last: a method named `list` shadows the builtin for the annotations of every method
    # declared after it in this class body.
    @extend_schema(
        parameters=[
            OpenApiParameter(
                "kind",
                OpenApiTypes.STR,
                enum=[kind for kind, _label in PUBLIC_INTEGRATION_KIND_CHOICES],
                description=build_choice_description_list(PUBLIC_INTEGRATION_KIND_CHOICES),
            )
        ]
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # A GitHub row connected while GitHub was flaky may still carry the numeric installation id
        # as its account name. Healing here (throttled inside ensure_account_name) fixes the display
        # everywhere the row is listed, including surfaces that never open the repository picker.
        # Inlined from ListModelMixin so the heal runs over the page being returned rather than the
        # whole list — each heal can spend a GitHub round trip, so rows nobody asked for mustn't
        # pay for one.
        records = self._list_records()
        page = self.paginate_queryset(records)
        instances = page if page is not None else records
        # Only App installations have an installation id to heal from. A typed-in token row does not.
        github_adapters = {
            instance.id: GitHubIntegration(instance, source="integrations_api", priority=Priority.NORMAL)
            for instance in instances
            if instance.kind == "github" and instance.auth_type == IntegrationAuthType.OAUTH
        }
        for adapter in github_adapters.values():
            adapter.ensure_account_name()
        # The heal replaces the adapter's row, so serialize the adapter's row.
        instances = [github_adapters[i.id].integration if i.id in github_adapters else i for i in instances]
        # One grouped lookup for the whole page instead of an `exists()` per row, so
        # `installation_shared` stays a fixed one query however many GitHub rows there are.
        reference_counts = GitHubIntegration.installation_reference_counts(
            {
                adapter.integration.integration_id
                for adapter in github_adapters.values()
                if adapter.integration.integration_id
            },
            include_personal=False,
        )
        serializer = self.get_serializer(
            instances,
            many=True,
            context={
                **self.get_serializer_context(),
                "github_reference_counts": reference_counts,
                "integration_creators": User.objects.in_bulk(
                    {instance.created_by_id for instance in instances if instance.created_by_id is not None}
                ),
            },
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # Inlined from RetrieveModelMixin too: deferring to it would re-run `get_object`, paying a
        # second query and permission check for the row already in hand.
        instance = self.get_object()
        if instance.kind == "github" and instance.auth_type == IntegrationAuthType.OAUTH:
            github = GitHubIntegration(instance, source="integrations_api", priority=Priority.NORMAL)
            github.ensure_account_name()
            instance = github.integration
        return Response(self.get_serializer(instance).data)
