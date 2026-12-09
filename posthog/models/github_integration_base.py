"""Base class for GitHub integrations (team-scoped and user-scoped).

Provides installation-token management and installation-authenticated GitHub API
operations that are shared between :class:`GitHubIntegration` (team-scoped) and
:class:`UserGitHubIntegration` (user-scoped).
"""

import re
import json
import time
import uuid
from collections import deque
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, Literal, TypedDict, cast
from urllib.parse import urlparse

from django.core.cache import cache
from django.db.models import Count, F, Func, JSONField, Value
from django.db.models.functions import Cast
from django.utils import timezone

import jwt
import requests
import structlog
from prometheus_client import Counter

from posthog.cache_utils import cache_for
from posthog.credentials_service.callers import CredentialsCaller
from posthog.credentials_service.errors import CredentialsServiceFailure
from posthog.credentials_service.settings_fallback import get_many_or_settings
from posthog.dataclasses import frozen
from posthog.egress.github.limiter import github_installation_pace_seconds, remember_observed_core_limit
from posthog.egress.github.transport import (
    GitHubRateLimitError,
    github_api_path,
    github_request,
    raise_if_github_rate_limited,
)
from posthog.egress.limiter.policies import Priority
from posthog.github.merge_queue import MergeQueueState
from posthog.integrations.backend.patching import changed_fields
from posthog.integrations.contracts import IntegrationPatch, RepositoryCache
from posthog.redis import get_client as get_redis_client
from posthog.sync import database_sync_to_async_pool
from posthog.utils import safe_cache_add, safe_cache_delete

logger = structlog.get_logger(__name__)

# App-JWT and user-OAuth calls made directly by this class record under this source.
_OBSERVABILITY_SOURCE = "integration"

github_cache_access_counter = Counter(
    "github_integration_cache_accesses",
    "Number of GitHub integration cache accesses by cache type, repository, and result.",
    labelnames=["integration_id", "cache", "repository", "result"],
)

CREDENTIALS_CALLER = CredentialsCaller.INTEGRATIONS


@frozen
class GitHubInstallationToken:
    token: str = field(repr=False)
    expires_at: datetime


@frozen
class GitHubAppJwtCredentials:
    """What PostHog's GitHub App signs its App JWT with."""

    client_id: str
    private_key: str = field(repr=False)

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.private_key)


@frozen
class GitHubAppOauthCredentials:
    """What PostHog's GitHub App exchanges a user authorization code or refresh token with."""

    client_id: str
    client_secret: str = field(repr=False)


@cache_for(timedelta(minutes=5))
def github_app_jwt_credentials() -> GitHubAppJwtCredentials:
    """The App's client id and private key, read from the credentials service.

    Cached because an App JWT is signed for every installation token and every App API call. A
    rotated key reaches each process within five minutes, and GitHub accepts more than one private
    key per App, so the old key stays valid for that time.
    """
    values = get_many_or_settings(["GITHUB_APP_CLIENT_ID", "GITHUB_APP_PRIVATE_KEY"], CREDENTIALS_CALLER)
    return GitHubAppJwtCredentials(
        client_id=values["GITHUB_APP_CLIENT_ID"], private_key=values["GITHUB_APP_PRIVATE_KEY"]
    )


def github_app_oauth_credentials() -> GitHubAppOauthCredentials:
    """The App's client id and secret, read from the credentials service.

    Not cached: they are read only when a person authorizes the App or a user token is refreshed.
    """
    values = get_many_or_settings(["GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET"], CREDENTIALS_CALLER)
    return GitHubAppOauthCredentials(
        client_id=values["GITHUB_APP_CLIENT_ID"], client_secret=values["GITHUB_APP_CLIENT_SECRET"]
    )


# Repository cache: 1-hour staleness window.
GITHUB_REPOSITORY_CACHE_TTL_SECONDS = 60 * 60

# Branch cache: 10-minute staleness, 24-hour eviction timeout.
GITHUB_BRANCH_CACHE_TTL_SECONDS = 60 * 10
GITHUB_BRANCH_REFRESH_MAX_WAIT_SECONDS = 60.0
# Outlives a paced refresh and its retries, so picker views do not queue a second one meanwhile.
GITHUB_BRANCH_REFRESH_LOCK_SECONDS = 60 * 60

# Token-checked lock operations, so only the refresh that holds the lock renews or releases it.
_RENEW_OWNED_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_OWNED_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""
GITHUB_BRANCH_CACHE_TIMEOUT_SECONDS = 60 * 60 * 24

INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY = "installation_unavailable_since"

ACCOUNT_NAME_HEAL_ATTEMPTED_AT_CONFIG_KEY = "account_name_heal_attempted_at"
GITHUB_ACCOUNT_NAME_HEAL_COOLDOWN_SECONDS = 5 * 60
# Held only while a heal is in flight, and released as soon as it finishes. The TTL is the backstop
# for a process that dies mid-heal, so it just has to outlast the 10s request timeout.
GITHUB_ACCOUNT_NAME_HEAL_CLAIM_TTL_SECONDS = 60

# GitHub's add-assignees endpoint caps a single call at 10 logins and silently drops the rest.
MAX_PR_ASSIGNEES = 10
# GitHub's request-reviewers endpoint caps a single call at 15 users.
MAX_PR_REVIEWERS = 15

# GitHub label names cap at 50 characters, and a self-driving pull request only ever carries the one
# label its team configured, so a longer list is a caller mistake rather than a use we support.
MAX_PR_LABELS = 10
MAX_LABEL_NAME_LENGTH = 50

# Reactions cost one extra round trip per reacted comment, and GitHub offers no way to fetch them in
# bulk, so bound the fan-out. Set high enough that a real pull request never reaches it: past this
# point a comment renders without its pills, which is worse than the extra requests.
MAX_REACTION_HYDRATIONS = 100


class NormalizedPRComment(TypedDict):
    """Wire shape for a PR comment shared by the read path and the review-comment write endpoints."""

    id: str
    author: str | None
    author_avatar_url: str | None
    body: str
    created_at: str | None
    url: str | None
    comment_type: str
    # Diff-anchor fields are only populated for review comments (None for conversation comments).
    path: str | None
    line: int | None
    start_line: int | None
    side: str | None
    diff_hunk: str | None
    in_reply_to_id: str | None
    commit_id: str | None
    reactions: list[dict[str, Any]]


@dataclass(frozen=True)
class GitHubCommitAuthor:
    login: str
    name: str | None
    commit_url: str
    # GitHub caps the file listing at 300 entries.
    file_paths: tuple[str, ...] = ()
    is_bot: bool = False


@frozen
class GitHubAuthorLastCommit:
    """When an account last landed a commit on a repository's default branch.

    ``last_commit_at`` is None when GitHub answered and the account has no commit there. A
    caller that could not ask GitHub at all gets no instance, so the two cases stay apart.
    """

    last_commit_at: datetime | None


@dataclass(frozen=True)
class GitHubCommitAttribution:
    """GitHub's own commit→account attribution, from the commits listing."""

    sha: str
    login: str
    is_bot: bool
    # Git author display name — untrusted free text, for display only, never parse it.
    name: str | None = None


@frozen
class PullRequestRef:
    """A pull request or an issue's coordinates, parsed from its GitHub HTML URL.

    One shape for both, because GitHub numbers issues and pull requests in one sequence per
    repository and answers for both on the issues endpoints.
    """

    owner: str
    repo: str
    number: int

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"


@frozen
class PullRequestCiStatus:
    """The coarse CI rollup of a pull request's head commit, and whether it conflicts with its base."""

    # `passing`, `failing`, `pending`, or `none`, as `_map_ci_status` returns it.
    ci_status: str
    # True only when GitHub reports `CONFLICTING`. `UNKNOWN` means GitHub has not computed it yet,
    # and it reads False so that a caller waits for the next refresh instead of guessing.
    has_conflict: bool


# `owner/repo`, single slash, no traversal. Used to keep repo/ref/sha values out of GitHub API URL
# paths where a crafted value (e.g. `../../other-repo/contents/x?ref=y`) could redirect the
# authenticated request to a different endpoint.
_GITHUB_REPO_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _is_safe_github_repo_path(repo_path: str) -> bool:
    return ".." not in repo_path and bool(_GITHUB_REPO_PATH_RE.fullmatch(repo_path))


TOKEN_REFRESH_SERVER_ERROR = "GitHub server error"


class GitHubIntegrationError(Exception):
    """A GitHub API call failed for a non-rate-limit reason (bad response, auth failure, network
    error after retry). Rate limits raise ``GitHubRateLimitError`` from ``posthog.egress.github``
    instead — a transient limit isn't an integration failure."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        # Needed, so retry wrappers can make decisions without reparsing the response.
        self.status_code = status_code


class GitHubInstallationUnavailableError(GitHubIntegrationError):
    """The installation is suspended or uninstalled, so only a reconnect fixes the call (see
    :meth:`GitHubIntegrationBase.installation_unavailable`). A retry can't."""


class GitHubRepositoryRenamedError(GitHubIntegrationError):
    pass


class ReauthorizationRequired(Exception):
    """The stored GitHub tokens cannot produce a usable access token; user must re-authorize."""


def _jsonb_merge(column: str, patch: dict[str, Any]) -> Func:
    """Postgres ``column || patch``: a top-level key merge performed by the database.

    Lets a writer that owns a few keys of a shared JSON column update them without reading the
    column first, so keys it never looks at survive a concurrent write either way round.
    """
    return Func(
        F(column),
        Cast(Value(json.dumps(patch)), output_field=JSONField()),
        template="%(expressions)s",
        arg_joiner=" || ",
        output_field=JSONField(),
    )


def _github_repo_optional_fields(repo: dict) -> dict:
    """Display fields for a repo, taken off the GitHub payload or a cached entry.

    Returns only the keys that are present and well-typed, so repositories cached before these fields
    existed keep their original (id, name, full_name) shape and don't sprout nulls. Handles both the
    raw GitHub shape (nested ``permissions.push``) and the already-flattened cache shape (``can_push``).
    """
    optional: dict = {}
    for key in ("default_branch", "language", "pushed_at"):
        value = repo.get(key)
        if isinstance(value, str):
            optional[key] = value
    for key in ("private", "archived"):
        value = repo.get(key)
        if isinstance(value, bool):
            optional[key] = value
    permissions = repo.get("permissions")
    can_push = permissions.get("push") if isinstance(permissions, dict) else repo.get("can_push")
    if isinstance(can_push, bool):
        optional["can_push"] = can_push
    return optional


class GitHubIntegrationBase:
    """Installation-token operations shared between team and user GitHub integrations."""

    integration: Any  # Integration | UserIntegration -- subclasses narrow the type
    # Names the table `integration` lives in, so a background task can load the row again.
    is_user_integration: bool = False
    # Per-subsystem attribution on the shared egress metrics. Every caller constructs its client
    # with its own source (e.g. GitHubIntegration(integration, source="visual_review", ...)) so every
    # request made through this instance — api_request, verbs, GraphQL — is attributed to it.
    source: str
    # How sheddable this instance's calls are when the installation's shared budget runs hot.
    # Every caller picks it at construction. CRITICAL is never blocked; deferrable background callers
    # construct with priority=Priority.BATCH so the egress limiter sheds them first — a denied
    # sheddable call raises GitHubEgressBudgetExhausted from api_request before anything is sent.
    priority: Priority

    @property
    def github_installation_id(self) -> str | None:
        """The GitHub App installation ID. Override in subclasses where the field name differs."""
        return self.integration.integration_id

    def _installation_cache_scope(self) -> str:
        """Cache identity for data GitHub scopes to the installation, not to the PostHog row.

        Many rows can share one installation and they all read it through the same installation
        token, so keying on the row splits one answer into N copies that each refetch it against the
        one shared rate-limit budget. Same identity rule as the egress limiter (posthog/egress/README.md).
        A row with no installation id falls back to its own scope so it cannot read another's entry.
        """
        installation_id = self.github_installation_id
        if installation_id:
            return f"installation:{installation_id}"
        return self._row_identity()

    def _row_identity(self) -> str:
        # Integration and UserIntegration are separate tables with independent primary keys, so the
        # row id alone names two different rows.
        table = "UserIntegration" if self.is_user_integration else "Integration"
        return f"{table}:{self.integration.id}"

    # --- App-level JWT authentication ---

    @classmethod
    def app_request(
        cls,
        endpoint: str,
        method: str = "GET",
        timeout: float | None = 10,
        json_body: dict[str, Any] | None = None,
    ) -> requests.Response:
        """Make a request to the GitHub App API using a JWT.

        ``timeout`` defaults to 10s so callers in web request and token-refresh paths
        can't hang indefinitely on an unresponsive GitHub endpoint. Pass an explicit
        value (or ``None`` to disable) when a different bound is needed.
        """
        from rest_framework.exceptions import ValidationError

        credentials = github_app_jwt_credentials()
        github_app_client_id = credentials.client_id
        github_app_private_key = credentials.private_key

        if not github_app_client_id:
            raise ValidationError("GITHUB_APP_CLIENT_ID is not configured")
        if not github_app_private_key:
            raise ValidationError("GITHUB_APP_PRIVATE_KEY is not configured")

        github_app_private_key = github_app_private_key.replace("\\n", "\n").strip()

        try:
            jwt_token = jwt.encode(
                {
                    "iat": int(time.time()) - 300,
                    "exp": int(time.time()) + 300,
                    "iss": github_app_client_id,
                },
                github_app_private_key,
                algorithm="RS256",
            )
        except Exception:
            logger.error("Failed to encode JWT token", exc_info=True)
            raise ValidationError(
                "Failed to create GitHub App JWT token. Please check your GITHUB_APP_PRIVATE_KEY format."
            )

        # Identity-blind on purpose: App-JWT calls are metered per App, not per installation, so
        # gating them under an installation budget would be wrong — but volume telemetry still counts.
        return github_request(
            method,
            f"/{endpoint.lstrip('/')}",
            source=_OBSERVABILITY_SOURCE,
            headers={"Authorization": f"Bearer {jwt_token}"},
            timeout=timeout,
            # requests omits the body entirely when json is None
            json=json_body,
            priority=Priority.CRITICAL,
        )

    @classmethod
    def client_request(
        cls,
        endpoint: str,
        method: str = "GET",
        timeout: float | None = 10,
        json_body: dict[str, Any] | None = None,
    ) -> requests.Response:
        return cls.app_request(f"app/{endpoint}", method=method, timeout=timeout, json_body=json_body)

    # --- App installation lifecycle (uninstall) ---

    @staticmethod
    def installation_reference_count(
        installation_id: str,
        *,
        exclude_team_integration_id: int | None = None,
        exclude_user_integration_id: uuid.UUID | None = None,
    ) -> int:
        """Count PostHog rows that reference a GitHub App installation.

        One installation can be shared by many team ``Integration`` rows and many
        personal ``UserIntegration`` rows. Callers pass the id of the row currently
        being deleted via the ``exclude_*`` params so it is not counted against itself.
        """
        # Local imports: both model modules import this module at load time.
        from posthog.integrations import IntegrationManager, IntegrationNotFound
        from posthog.models.user_integration import UserIntegration

        team_rows = IntegrationManager.github.oauth.count_by_external_id(installation_id)
        if exclude_team_integration_id is not None:
            try:
                IntegrationManager.github.oauth.get_by_external_id(installation_id, exclude_team_integration_id)
                team_rows -= 1
            except IntegrationNotFound:
                pass

        user_qs = UserIntegration.objects.filter(kind="github", integration_id=installation_id)
        if exclude_user_integration_id is not None:
            user_qs = user_qs.exclude(id=exclude_user_integration_id)

        return team_rows + user_qs.count()

    @staticmethod
    def installation_reference_counts(
        installation_ids: Iterable[str], *, include_personal: bool = True
    ) -> dict[str, int]:
        """PostHog rows referencing each GitHub App installation, keyed by installation id.

        Batched form of :meth:`installation_reference_count` for list endpoints: one grouped
        query per model for the whole page instead of a count pair per row. The returned count
        includes every reference, so a caller checking "is this shared besides the current row"
        tests ``> 1``. Pass ``include_personal=False`` to count team rows only — those are the
        ones that keep the App installed on GitHub, since disconnecting the last team row
        deletes the personal rows sharing it.
        """
        # Local imports: both model modules import this module at load time.
        from posthog.integrations import IntegrationManager
        from posthog.models.user_integration import UserIntegration

        ids = {installation_id for installation_id in installation_ids if installation_id}
        counts: dict[str, int] = {}
        if not ids:
            return counts

        counts.update(IntegrationManager.github.oauth.count_by_external_ids(ids))
        if include_personal:
            grouped = (
                UserIntegration.objects.filter(kind="github", integration_id__in=ids)
                .values("integration_id")
                .annotate(count=Count("id"))
            )
            for row in grouped:
                # The integration_id__in filter excludes rows without an installation id.
                installation_id = cast(str, row["integration_id"])
                counts[installation_id] = counts.get(installation_id, 0) + row["count"]
        return counts

    @classmethod
    def uninstall_app_installation(cls, installation_id: str) -> bool:
        return cls.uninstall_app_installation_status(installation_id) in ("uninstalled", "already_absent")

    @classmethod
    def uninstall_app_installation_status(
        cls, installation_id: str
    ) -> Literal["uninstalled", "already_absent", "skipped", "failed"]:
        """Tell GitHub to uninstall the App via ``DELETE /app/installations/{id}``.

        Best-effort: never raises. Treats 204 (removed) and 404 (already gone) as
        success. The result distinguishes removal, absence, skipped requests, and failures.
        """
        if not installation_id:
            return "skipped"
        try:
            app_configured = github_app_jwt_credentials().configured
        except CredentialsServiceFailure:
            logger.warning("GitHubIntegration: uninstall failed, GitHub App credentials unavailable", exc_info=True)
            return "failed"
        if not app_configured:
            logger.warning("GitHubIntegration: uninstall skipped, GitHub App not configured")
            return "skipped"

        try:
            response = cls.client_request(f"installations/{installation_id}", method="DELETE", timeout=10)
        except Exception:
            logger.warning(
                "GitHubIntegration: uninstall_app_installation request failed",
                installation_id=installation_id,
                exc_info=True,
            )
            return "failed"

        if response.status_code in (204, 404):
            logger.info(
                "GitHubIntegration: uninstalled App installation",
                installation_id=installation_id,
                status_code=response.status_code,
            )
            return "uninstalled" if response.status_code == 204 else "already_absent"

        logger.warning(
            "GitHubIntegration: uninstall_app_installation unexpected status",
            installation_id=installation_id,
            status_code=response.status_code,
        )
        return "failed"

    @classmethod
    def uninstall_if_last_reference(
        cls,
        installation_id: str,
        *,
        exclude_team_integration_id: int | None = None,
        exclude_user_integration_id: uuid.UUID | None = None,
    ) -> bool:
        """Uninstall the App on GitHub only when no other PostHog row references it."""
        if not installation_id:
            return False

        remaining = cls.installation_reference_count(
            installation_id,
            exclude_team_integration_id=exclude_team_integration_id,
            exclude_user_integration_id=exclude_user_integration_id,
        )
        if remaining > 0:
            logger.info(
                "GitHubIntegration: skipping uninstall, other references remain",
                installation_id=installation_id,
                remaining=remaining,
            )
            return False

        return cls.uninstall_app_installation(installation_id)

    @classmethod
    def verify_user_installation_access(
        cls, installation_id: str, user_access_token: str, *, require_installation_owner: bool = False
    ) -> bool:
        """Check that a GitHub user has access to the given App installation.

        Calls ``GET /user/installations/{id}/repositories`` with the user's
        OAuth token.  Returns ``True`` when the user has access, ``False``
        when GitHub returns 404 (no access).  Raises on network errors or
        unexpected status codes so callers can surface an appropriate error.
        With ``require_installation_owner``, the user must also own the account the
        installation belongs to: an admin of the organization, or the personal account itself.
        """
        # installation_id stays None: this call is authenticated with the *user's* OAuth token, so
        # GitHub meters it against the user's budget, not the installation's — gating or writing
        # gauges under the installation would consume/clobber a budget the call never draws from.
        response = github_request(
            "GET",
            f"/user/installations/{installation_id}/repositories",
            source=_OBSERVABILITY_SOURCE,
            headers={"Authorization": f"Bearer {user_access_token}"},
            endpoint="/user/installations/{installation_id}/repositories",
            params={"per_page": 1},
            timeout=10,
            priority=Priority.CRITICAL,
        )
        if response.status_code == 404:
            return False
        if response.status_code != 200:
            logger.warning(
                "verify_user_installation_access: unexpected status",
                installation_id=installation_id,
                status_code=response.status_code,
            )
            raise requests.RequestException(f"Unexpected status {response.status_code} verifying installation access")
        if not require_installation_owner:
            return True
        if cls._user_owns_installation_account(installation_id, user_access_token):
            return True
        logger.warning(
            "verify_user_installation_access: user does not own the installation account",
            installation_id=installation_id,
        )
        return False

    @classmethod
    def _user_owns_installation_account(cls, installation_id: str, user_access_token: str) -> bool:
        installation_response = cls.client_request(f"installations/{installation_id}")
        if installation_response.status_code != 200:
            raise requests.RequestException(
                f"Unexpected status {installation_response.status_code} fetching installation account"
            )
        account = cls._response_json(installation_response).get("account")
        if not isinstance(account, dict):
            raise requests.RequestException("Installation has no account")
        account_type = account.get("type")
        account_login = account.get("login")

        if account_type == "User":
            user_response = cls._user_github_get(user_access_token, "/user", endpoint="/user")
            if user_response.status_code != 200:
                raise requests.RequestException(f"Unexpected status {user_response.status_code} fetching GitHub user")
            user_id = cls._response_json(user_response).get("id")
            return isinstance(user_id, int) and user_id == account.get("id")

        if account_type == "Organization" and isinstance(account_login, str) and account_login:
            membership_response = cls._user_github_get(
                user_access_token,
                f"/user/memberships/orgs/{account_login}",
                endpoint="/user/memberships/orgs/{org}",
            )
            if membership_response.status_code in (403, 404):
                return False
            if membership_response.status_code != 200:
                raise requests.RequestException(
                    f"Unexpected status {membership_response.status_code} fetching organization membership"
                )
            membership = cls._response_json(membership_response)
            return membership.get("role") == "admin" and membership.get("state") == "active"

        return False

    @staticmethod
    def _user_github_get(
        user_access_token: str, path: str, *, endpoint: str, params: dict[str, str | int] | None = None
    ) -> requests.Response:
        return github_request(
            "GET",
            path,
            source=_OBSERVABILITY_SOURCE,
            headers={"Authorization": f"Bearer {user_access_token}"},
            endpoint=endpoint,
            params=params,
            timeout=10,
            priority=Priority.CRITICAL,
        )

    @staticmethod
    def _response_json(response: requests.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise requests.RequestException("Invalid response from GitHub") from exc
        if not isinstance(body, dict):
            raise requests.RequestException("Invalid response from GitHub")
        return body

    def _record_github_cache_access(
        self, cache_type: Literal["repositories", "branches"], result: Literal["hit", "miss"], repository: str
    ) -> None:
        github_cache_access_counter.labels(str(self.integration.id), cache_type, repository.casefold(), result).inc()

    # --- Installation access token ---

    @property
    def installation_access_token(self) -> str | None:
        sc = self.integration.sensitive_config
        return sc.get("access_token") if sc else None

    def access_token_expired(self) -> bool:
        expires_in = self.integration.config.get("expires_in")
        refreshed_at = self.integration.config.get("refreshed_at")
        if not expires_in or not refreshed_at:
            return False
        threshold = max(1, int(expires_in / 2))
        return time.time() > refreshed_at + expires_in - threshold

    def refresh_access_token(self) -> None:
        """Refresh the installation access token via the GitHub App JWT.

        Calls :meth:`_on_token_refresh_failed` or :meth:`_on_token_refreshed`
        so subclasses can add side effects (error recording, counters, worker
        reloads).

        On failure the hook is called and then an exception is raised; the hook
        is responsible for persisting any error state it needs.  On success
        :meth:`_token_refreshed_patch` can add changes to the one write that
        :meth:`_store_patch` makes.
        """
        # client_request records the call via the egress transport — no manual recording here,
        # or every refresh would count twice.
        response = self.client_request(f"installations/{self.github_installation_id}/access_tokens", method="POST")
        try:
            data = response.json()
        except ValueError:
            self._on_token_refresh_failed(response)
            raise GitHubIntegrationError(
                f"Non-JSON response when refreshing installation token: {response.text[:500]}",
                status_code=response.status_code,
            ) from None

        if response.status_code != 201 or not data.get("token"):
            self._on_token_refresh_failed(response)
            # A 5xx names its status in fixed wording, so callers can classify it as transient without
            # matching GitHub's body, which can arrive pretty-printed.
            server_error = (
                f"{TOKEN_REFRESH_SERVER_ERROR} (HTTP {response.status_code}): " if response.status_code >= 500 else ""
            )
            raise GitHubIntegrationError(
                f"Failed to refresh installation token: {server_error}{response.text}",
                status_code=response.status_code,
            )

        if "expires_at" not in data:
            raise Exception("GitHub API response missing expires_at field")
        try:
            expires_in = datetime.fromisoformat(data["expires_at"]).timestamp() - int(time.time())
        except ValueError as e:
            raise Exception(f"Invalid expires_at format from GitHub: {e}")

        config: dict[str, Any] = {
            "expires_in": expires_in,
            "refreshed_at": int(time.time()),
        }
        # The token response names the permissions this installation actually holds. Persisting them
        # lets the warehouse schema picker mark tables the installation can't read without an API
        # call, and keeps the copy current as the App's requested permissions change: every hourly
        # refresh rewrites it, including for integrations connected before this key existed.
        if isinstance(data.get("permissions"), dict):
            config["permissions"] = data["permissions"]
        # Same reasoning for the "all" vs "selected" repository scope: an org owner can flip it on
        # GitHub at any time, and the UI uses it to decide whether to list repositories at all.
        if isinstance(data.get("repository_selection"), str):
            config["repository_selection"] = data["repository_selection"]
        patch = IntegrationPatch(
            config_patch=config,
            config_remove=(INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY,),
            sensitive_config_patch={"access_token": data["token"]},
        )
        self._on_token_refreshed()
        self._store_patch(self._token_refreshed_patch(patch))

    def _store_patch(self, patch: IntegrationPatch) -> None:
        """Store `patch` on the row and keep `self.integration` current.

        This base writes the `UserIntegration` row. `GitHubIntegration` stores the team row through
        the integrations SDK.
        """
        changed = changed_fields(
            config=self.integration.config, sensitive_config=self.integration.sensitive_config, errors="", patch=patch
        )
        if not changed:
            return
        for field_name, value in changed.items():
            setattr(self.integration, field_name, value)
        self.integration.save(update_fields=[*changed, "updated_at"])

    def _token_refreshed_patch(self, patch: IntegrationPatch) -> IntegrationPatch:
        """The patch that a successful token refresh stores. Override to add changes to the same write."""
        return patch

    def mint_scoped_installation_token(
        self,
        permissions: Mapping[str, str] | None,
        repositories: list[str] | None = None,
    ) -> str:
        """Mint an ephemeral installation token downscoped to ``permissions`` (e.g.
        ``{"contents": "read", "metadata": "read"}``) and optionally to ``repositories``
        (bare repo names, no owner prefix). ``None`` permissions keep every permission the
        installation holds.

        The token is returned to the caller and deliberately NOT persisted: the cached
        ``sensitive_config`` token is the shared full-permission credential every other
        flow reads, and overwriting it with a downscoped one would silently break them.
        Scoped tokens expire like any installation token (~1h) and cannot be refreshed —
        mint a new one instead. Requesting a permission the installation doesn't have
        fails the mint (422), which surfaces as ``GitHubIntegrationError``.
        """
        return self._mint_scoped_installation_token(permissions, repositories)["token"]

    def mint_scoped_installation_credential(
        self,
        permissions: Mapping[str, str],
        repositories: list[str] | None = None,
        *,
        repositories_by_id: Mapping[int, str] | None = None,
    ) -> GitHubInstallationToken:
        if not repositories and not repositories_by_id:
            raise GitHubIntegrationError("Scoped installation credential requires at least one repository")
        if repositories_by_id is not None and (
            repositories is not None
            or any(type(repository_id) is not int or repository_id <= 0 for repository_id in repositories_by_id)
        ):
            raise GitHubIntegrationError("Invalid scoped installation repository identities")
        data = self._mint_scoped_installation_token(
            permissions, repositories, repository_ids=list(repositories_by_id) if repositories_by_id else None
        )
        if repositories_by_id is not None:
            if data.get("permissions") != permissions:
                raise GitHubIntegrationError("Scoped installation permissions changed")
            returned = data.get("repositories")
            if not isinstance(returned, list) or len(returned) != len(repositories_by_id):
                raise GitHubIntegrationError("Scoped installation repository identities changed")
            identities = {
                item["id"]: item["full_name"].lower()
                for item in returned
                if isinstance(item, dict)
                and type(item.get("id")) is int
                and isinstance(item.get("full_name"), str)
                and _GITHUB_REPO_PATH_RE.fullmatch(item["full_name"])
                and all(segment not in {".", ".."} for segment in item["full_name"].split("/"))
            }
            if identities.keys() != repositories_by_id.keys():
                raise GitHubIntegrationError("Scoped installation repository identities changed")
            if identities != {repository_id: name.lower() for repository_id, name in repositories_by_id.items()}:
                raise GitHubRepositoryRenamedError("Scoped installation repository names changed")
        try:
            expires_at = datetime.fromisoformat(data["expires_at"])
            if timezone.is_naive(expires_at) or expires_at <= timezone.now():
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise GitHubIntegrationError("Invalid scoped installation token expiry") from None
        return GitHubInstallationToken(token=data["token"], expires_at=expires_at)

    def _mint_scoped_installation_token(
        self,
        permissions: Mapping[str, str] | None,
        repositories: list[str] | None,
        *,
        repository_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        installation_id = self.github_installation_id
        if not installation_id:
            raise GitHubIntegrationError("No GitHub App installation id on this integration")

        body: dict[str, Any] = {}
        if permissions is not None:
            body["permissions"] = dict(permissions)
        if repositories:
            body["repositories"] = repositories
        if repository_ids:
            body["repository_ids"] = repository_ids

        response = self.client_request(f"installations/{installation_id}/access_tokens", method="POST", json_body=body)
        raise_if_github_rate_limited(response)
        try:
            data = response.json()
        except ValueError:
            self._mark_if_installation_gone(response)
            raise GitHubIntegrationError(
                f"Non-JSON response when minting scoped installation token: {response.text[:500]}",
                status_code=response.status_code,
            ) from None
        if response.status_code != 201 or not data.get("token"):
            self._mark_if_installation_gone(response)
            raise GitHubIntegrationError(
                f"Failed to mint scoped installation token: {response.text[:500]}",
                status_code=response.status_code,
            )
        return data

    def _mark_if_installation_gone(self, response: requests.Response) -> None:
        """Persist the permanently-gone marker after a failed scoped mint (404 uninstalled /
        403 suspended), so callers that check :meth:`installation_unavailable` stop re-minting a
        dead installation on every run. Deliberately NOT the full ``_on_token_refresh_failed``
        hook: that one also stamps ``errors`` on transient failures, which would exclude the
        integration from team resolution over a passing GitHub 500."""
        self._disarm_proactive_refresh_if_installation_gone(response)

    @staticmethod
    def _installation_permanently_unavailable(response: requests.Response) -> bool:
        """Whether a mint response (POST installations/{id}/access_tokens) shows the installation is
        permanently gone — 404 (uninstalled) or a 403 suspension — as opposed to a transient failure.

        A rate-limited 403 is transient and must return False, so a live installation is never mistaken
        for a dead one: the shared :func:`raise_if_github_rate_limited` detector is the single source of
        truth for that, and any 403 it doesn't flag as a rate limit is only treated as suspension when
        the body says so. When in doubt, return False and leave the row armed.
        """
        if response.status_code == 404:
            return True
        if response.status_code != 403:
            return False
        try:
            raise_if_github_rate_limited(response)
        except GitHubRateLimitError:
            return False
        try:
            body = (response.text or "").lower()
        except Exception:
            body = ""
        return "suspended" in body

    def _disarm_proactive_refresh_if_installation_gone(self, response: requests.Response) -> bool:
        """Stop the every-minute beat loop from re-minting a dead installation forever.

        ``access_token_expired()`` returns False when ``config`` lacks ``expires_in``/``refreshed_at``,
        so dropping those two keys permanently disarms proactive refresh for this row. Only fires for a
        permanently-gone installation (404 uninstalled / 403 suspended), never a transient failure.
        Also stamps ``installation_unavailable_since`` so callers can distinguish a dead installation's
        stale stored token from a usable one (see :meth:`installation_unavailable`).
        Self-healing: if the installation is later restored, a real API call 401s and ``api_request``'s
        refresh-retry mints successfully, re-persists the fields, and clears the marker. Stores the
        change and returns whether anything changed.
        """
        patch = self._installation_gone_patch(response)
        if patch is None:
            return False
        self._store_patch(patch)
        return True

    def _installation_gone_patch(self, response: requests.Response) -> IntegrationPatch | None:
        """The config change of :meth:`_disarm_proactive_refresh_if_installation_gone`, or None when there is none."""
        if not self._installation_permanently_unavailable(response):
            return None
        config = self.integration.config
        if INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY in config and not (
            "expires_in" in config or "refreshed_at" in config
        ):
            return None
        marker = (
            {}
            if INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY in config
            else {INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY: int(time.time())}
        )
        return IntegrationPatch(config_patch=marker, config_remove=("expires_in", "refreshed_at"))

    def installation_unavailable(self) -> bool:
        """Whether a failed mint marked this installation permanently gone (uninstalled or
        suspended) and no mint has succeeded since. While True, the stored access token is
        stale — it survives disarming but GitHub will reject it once it expires server-side."""
        return bool(self.integration.config.get(INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY))

    def account_name_needs_heal(self) -> bool:
        """True when the stored account name is missing or is the numeric installation id, which is
        the placeholder written when ``GET /app/installations/{id}`` failed at connect time."""
        installation_id = self.github_installation_id
        account = self.integration.config.get("account")
        name = account.get("name") if isinstance(account, dict) else None
        return not name or str(name) == str(installation_id)

    def ensure_account_name(self, *, force_refresh: bool = False) -> bool:
        """Refresh a placeholder (or suspected stale) login, at most once per cooldown.

        Skips installations already marked unavailable, since the lookup would fail the same way.
        Returns True when the name was healed. Persists the attempt timestamp either way so a broken
        installation costs one GitHub call per cooldown window, not one per list request.
        """
        installation_id = self.github_installation_id
        if not installation_id or self.installation_unavailable():
            return False
        if not force_refresh and not self.account_name_needs_heal():
            return False
        now = int(time.time())
        last_attempt = self.integration.config.get(ACCOUNT_NAME_HEAL_ATTEMPTED_AT_CONFIG_KEY)
        if isinstance(last_attempt, int | float) and now - last_attempt < GITHUB_ACCOUNT_NAME_HEAL_COOLDOWN_SECONDS:
            return False
        # The attempt timestamp is only written once the request below returns, so a burst of
        # concurrent list requests would all clear the cooldown check and each spend a GitHub call
        # against the App-wide quota. Claim the row for the duration of the call so only the first
        # of the burst goes out. A cache outage falls back to the cooldown alone rather than
        # blocking the heal.
        claim_key = f"github_account_name_heal:{self._row_identity()}"
        if not safe_cache_add(claim_key, True, GITHUB_ACCOUNT_NAME_HEAL_CLAIM_TTL_SECONDS):
            return False
        try:
            return self._fetch_and_store_account_name(installation_id, now)
        finally:
            safe_cache_delete(claim_key)

    def _fetch_and_store_account_name(self, installation_id: str, now: int) -> bool:
        healed_account: dict[str, Any] | None = None
        try:
            response = self.client_request(f"installations/{installation_id}")
            if response.status_code == 200:
                account = response.json().get("account") or {}
                login = account.get("login")
                if login:
                    healed_account = {"type": account.get("type"), "name": login}
        except Exception:
            logger.warning(
                "GitHubIntegration: ensure_account_name failed",
                installation_id=installation_id,
                exc_info=True,
            )
        patch: dict[str, Any] = {ACCOUNT_NAME_HEAL_ATTEMPTED_AT_CONFIG_KEY: now}
        if healed_account is not None:
            patch["account"] = healed_account
        # `config` is one JSON column, so reading it here and writing the whole column back would drop
        # anything a concurrent token refresh or installation webhook commits in between — a window a
        # re-read narrows but never closes. Let Postgres merge the two keys this method owns into the
        # stored value instead, so every other key survives whichever write lands last.
        if not self._merge_config_keys(patch):
            return False
        return healed_account is not None

    def _merge_config_keys(self, patch: dict[str, Any]) -> bool:
        """Merge `patch` into the stored config without a read of the whole column. False when the row is gone.

        `GitHubIntegration` merges the team row through the integrations SDK, which merges under a row lock.
        """
        updated = (
            type(self.integration).objects.filter(pk=self.integration.pk).update(config=_jsonb_merge("config", patch))
        )
        if not updated:
            return False
        self.integration.config = {**self.integration.config, **patch}
        return True

    def _on_token_refresh_failed(self, response: requests.Response) -> None:
        """Called when the installation token refresh request fails.

        Override to persist error state, increment counters, etc.  The base
        implementation logs and, for a permanently-gone installation, disarms the
        every-minute proactive refresh so a dead row isn't re-minted forever.
        """
        logger.warning(
            "GitHubIntegration: installation token refresh failed",
            integration_id=self.integration.id,
            status_code=response.status_code,
        )
        self._disarm_proactive_refresh_if_installation_gone(response)

    def _on_token_refreshed(self) -> None:
        """Called after a successful token refresh, before the new token is stored.

        Override to notify workers, increment counters, etc. Add stored changes with
        :meth:`_token_refreshed_patch`.
        """
        logger.info(
            "GitHubIntegration: refreshed installation access token",
            integration_id=self.integration.id,
        )

    # --- Authenticated API helpers ---

    def _installation_authenticated_get(
        self,
        path: str,
        *,
        endpoint: str,
        params: dict[str, str | int] | None = None,
        timeout: int = 10,
    ) -> requests.Response | None:
        """GET with installation token via :meth:`api_request`; ``None`` instead of raising, for the
        success/error-dict verbs built on top."""
        try:
            return self.api_request("GET", path, endpoint=endpoint, params=params, timeout=timeout)
        except GitHubIntegrationError:
            logger.warning("GitHubIntegration: installation GET failed", path=path, exc_info=True)
            return None

    def _installation_authenticated_get_pages(
        self,
        path: str,
        *,
        endpoint: str,
        params: dict[str, str | int] | None = None,
        timeout: int = 10,
    ) -> tuple[list[requests.Response], bool]:
        """Follow GitHub's trusted ``next`` links and report whether every page was fetched."""
        responses: list[requests.Response] = []
        next_path = path
        next_params = params
        seen_paths: set[str] = set()

        while True:
            if next_path in seen_paths:
                return responses, False
            seen_paths.add(next_path)
            response = self._installation_authenticated_get(
                next_path,
                endpoint=endpoint,
                params=next_params,
                timeout=timeout,
            )
            if response is None:
                return responses, False
            responses.append(response)
            if response.status_code != 200:
                return responses, False

            links = getattr(response, "links", None)
            next_link = links.get("next") if isinstance(links, dict) else None
            if next_link is None:
                return responses, True
            next_link_url = next_link.get("url") if isinstance(next_link, dict) else None
            if not isinstance(next_link_url, str):
                return responses, False
            try:
                next_path = github_api_path(next_link_url)
            except ValueError:
                return responses, False
            next_params = None

    def _installation_authenticated_patch(
        self,
        path: str,
        *,
        endpoint: str,
        json_body: Mapping[str, object],
        timeout: int = 10,
    ) -> requests.Response | None:
        """PATCH with installation token via :meth:`api_request`; ``None`` instead of raising, for the
        success/error-dict verbs built on top."""
        try:
            return self.api_request("PATCH", path, endpoint=endpoint, json_body=json_body, timeout=timeout)
        except GitHubIntegrationError:
            logger.warning("GitHubIntegration: installation PATCH failed", path=path, exc_info=True)
            return None

    def _installation_authenticated_delete(
        self,
        path: str,
        *,
        endpoint: str,
        json_body: Mapping[str, object],
        timeout: int = 10,
    ) -> requests.Response | None:
        """DELETE with installation auth for GitHub endpoints that accept a JSON body."""
        try:
            return self.api_request("DELETE", path, endpoint=endpoint, json_body=json_body, timeout=timeout)
        except GitHubIntegrationError:
            logger.warning("GitHubIntegration: installation DELETE failed", path=path, exc_info=True)
            return None

    def _installation_authenticated_post(
        self,
        path: str,
        *,
        endpoint: str,
        json_body: Mapping[str, object],
        timeout: int = 10,
    ) -> requests.Response | None:
        """POST with installation token via :meth:`api_request`; ``None`` instead of raising, for the
        success/error-dict verbs built on top."""
        try:
            return self.api_request("POST", path, endpoint=endpoint, json_body=json_body, timeout=timeout)
        except GitHubIntegrationError:
            logger.warning("GitHubIntegration: installation POST failed", path=path, exc_info=True)
            return None

    def installation_can_access_repository(self, repository: str, *, raise_on_transient: bool = False) -> bool:
        """Whether this installation token can access the repo (``GET /repos/{owner}/{repo}`` returns 200)."""
        path = f"/repos/{repository}"
        response: requests.Response | None
        if raise_on_transient:
            response = self.api_request("GET", path, endpoint="/repos/{owner}/{repo}")
            if response.status_code >= 500:
                raise GitHubIntegrationError(
                    "GitHub repository access probe failed transiently", status_code=response.status_code
                )
        else:
            response = self._installation_authenticated_get(path, endpoint="/repos/{owner}/{repo}")
        if response is None:
            return False
        return response.status_code == 200

    def organization(self) -> str:
        name = self.integration.config.get("account", {}).get("name")
        if not isinstance(name, str):
            raise ValueError(f"GitHub integration account name is not a string: {name}")
        return name

    def list_teams(self, *, search: str = "", limit: int = 100, offset: int = 0) -> tuple[list[dict[str, Any]], bool]:
        """List GitHub teams for the integration account organization with bounded API calls."""
        account = self.integration.config.get("account", {})
        organization = account.get("name", "") if isinstance(account, dict) else ""
        if not organization:
            return [], False

        per_page = 100
        search_lower = search.lower().strip()

        if search_lower:
            # GitHub's org teams endpoint does not support server-side search.
            # Keep calls bounded and shift the fetch window by offset.
            max_pages = 10
            first_page = offset // per_page + 1
            last_page = first_page + max_pages - 1
            start = 0
            end = limit + 1
        else:
            requested = limit + 1
            first_page = offset // per_page + 1
            last_page = (offset + requested) // per_page + 1
            start = offset % per_page
            end = start + requested

        teams: list[dict[str, Any]] = []

        for page in range(first_page, last_page + 1):
            response = self._installation_authenticated_get(
                f"/orgs/{organization}/teams?page={page}&per_page={per_page}",
                endpoint="/orgs/{org}/teams",
            )
            if response is None or response.status_code != 200:
                logger.warning(
                    "GitHubIntegration: list_teams failed",
                    integration_id=self.integration.id,
                    organization=organization,
                    status_code=response.status_code if response is not None else None,
                )
                raise GitHubIntegrationError("GitHubIntegration: list_teams failed")

            body = response.json()
            if not isinstance(body, list):
                logger.warning(
                    "GitHubIntegration: list_teams invalid payload",
                    integration_id=self.integration.id,
                    organization=organization,
                )
                raise GitHubIntegrationError("GitHubIntegration: list_teams invalid payload")

            for team in body:
                if not isinstance(team, dict):
                    continue
                team_id = team.get("id")
                slug = team.get("slug")
                name = team.get("name")
                if not isinstance(team_id, int) or not isinstance(slug, str) or not isinstance(name, str):
                    continue
                teams.append({"id": team_id, "slug": slug, "name": name})

            if len(body) < per_page:
                break

        if search_lower:
            teams = [
                team for team in teams if search_lower in team["slug"].lower() or search_lower in team["name"].lower()
            ]

        window = teams[start:end]
        has_more = len(window) > limit
        return window[:limit], has_more

    # --- Repository operations ---

    def get_commit_author_info(self, repository: str, sha: str) -> GitHubCommitAuthor | None:
        """Resolve a commit SHA to author metadata via the GitHub API."""
        response = self._installation_authenticated_get(
            f"/repos/{repository}/commits/{sha}",
            endpoint="/repos/{owner}/{repo}/commits/{sha}",
        )
        if response is None:
            return None
        if response.status_code != 200:
            logger.info(
                "GitHub API non-200 for commit lookup",
                status_code=response.status_code,
                sha_prefix=sha[:8],
                repository=repository,
            )
            return None
        try:
            data = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: failed to parse commit JSON",
                repository=repository,
                sha_prefix=sha[:8],
                exc_info=True,
            )
            return None
        author = data.get("author")
        if not author or not author.get("login"):
            return None
        git_author = data.get("commit", {}).get("author", {})
        name = git_author.get("name") or author.get("login")
        commit_url = data.get("html_url", f"https://github.com/{repository}/commit/{sha}")
        files = data.get("files")
        file_paths = (
            tuple(f["filename"] for f in files if isinstance(f, dict) and isinstance(f.get("filename"), str))
            if isinstance(files, list)
            else ()
        )
        return GitHubCommitAuthor(
            login=author["login"],
            name=name,
            commit_url=commit_url,
            file_paths=file_paths,
            is_bot=author.get("type") == "Bot",
        )

    def get_author_last_commit(self, repository: str, login: str) -> GitHubAuthorLastCommit | None:
        """When ``login`` last committed to ``repository``'s default branch.

        Returns None when GitHub could not be asked or did not answer in a readable shape, so a
        caller can hold its behavior instead of acting on a failed probe. Rate limits raise
        ``GitHubRateLimitError`` (from ``api_request``).
        """
        response = self._installation_authenticated_get(
            f"/repos/{repository}/commits",
            endpoint="/repos/{owner}/{repo}/commits",
            params={"author": login, "per_page": 1},
        )
        if response is None:
            return None
        if response.status_code != 200:
            logger.info(
                "GitHub API non-200 for author last-commit lookup",
                status_code=response.status_code,
                repository=repository,
            )
            return None
        try:
            body = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: failed to parse author last-commit JSON", repository=repository, exc_info=True
            )
            return None
        if not isinstance(body, list):
            return None
        if not body:
            return GitHubAuthorLastCommit(last_commit_at=None)
        commit = body[0].get("commit") if isinstance(body[0], dict) else None
        if not isinstance(commit, dict):
            return None
        author = commit.get("author")
        committer = commit.get("committer")
        raw_date = (author.get("date") if isinstance(author, dict) else None) or (
            committer.get("date") if isinstance(committer, dict) else None
        )
        if not isinstance(raw_date, str):
            return None
        try:
            parsed = datetime.fromisoformat(raw_date)
        except ValueError:
            logger.warning(
                "GitHubIntegration: unparseable author last-commit date", repository=repository, exc_info=True
            )
            return None
        # Every GitHub commit date carries a zone; a naive one would break the caller's arithmetic.
        if parsed.tzinfo is None:
            return None
        return GitHubAuthorLastCommit(last_commit_at=parsed)

    def list_commit_attributions(
        self,
        repository: str,
        *,
        since: datetime,
        # The listing includes merge commits, so it must run deeper than the non-merge
        # git log it joins against (posthog/posthog: ~11k listed entries per 90 days).
        max_pages: int = 150,
    ) -> list[GitHubCommitAttribution]:
        """GitHub's commit→login attribution for default-branch commits since ``since``.

        The listing endpoint carries no file data — callers join on sha against their own
        source of changed paths (e.g. a local ``git log``). Commits GitHub cannot attribute
        to an account (unrecognized author emails) are skipped. The first page failing
        raises; later pages are best-effort so a long history returns what was fetched.
        Rate limits raise ``GitHubRateLimitError`` (from ``api_request``).
        """
        params: dict[str, str | int] = {
            "per_page": 100,
            "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        attributions: list[GitHubCommitAttribution] = []
        for page in range(1, max(1, max_pages) + 1):
            response = self.api_request(
                "GET",
                f"/repos/{repository}/commits",
                endpoint="/repos/{owner}/{repo}/commits",
                params={**params, "page": page},
            )
            if response.status_code != 200:
                if page == 1:
                    raise GitHubIntegrationError(
                        f"GitHubIntegration: commit listing failed for {repository}",
                        status_code=response.status_code,
                    )
                logger.info(
                    "GitHub API non-200 during commit listing pagination",
                    status_code=response.status_code,
                    repository=repository,
                    page=page,
                )
                break
            try:
                body = response.json()
                if not isinstance(body, list):
                    raise ValueError(f"expected a list, got {type(body).__name__}")
            except Exception as exc:
                # Page 1 must raise like the non-200 branch — an empty result here would
                # let callers write an empty attribution map as if it were real data.
                if page == 1:
                    raise GitHubIntegrationError(
                        f"GitHubIntegration: malformed commit listing for {repository}",
                        status_code=response.status_code,
                    ) from exc
                logger.warning(
                    "GitHubIntegration: malformed commit listing page", repository=repository, page=page, exc_info=True
                )
                break
            for entry in body:
                if not isinstance(entry, dict):
                    continue
                sha = entry.get("sha")
                author = entry.get("author")
                if not isinstance(sha, str) or not isinstance(author, dict) or not author.get("login"):
                    continue
                git_author = (entry.get("commit") or {}).get("author") or {}
                attributions.append(
                    GitHubCommitAttribution(
                        sha=sha,
                        login=author["login"],
                        is_bot=author.get("type") == "Bot",
                        name=git_author.get("name") if isinstance(git_author.get("name"), str) else None,
                    )
                )
            if len(body) < 100:
                break
        return attributions

    @staticmethod
    def _parse_repo_item_url(url: str, item_path: str) -> PullRequestRef | None:
        """Parse a ``/{owner}/{repo}/{item_path}/{number}[/...]`` GitHub URL.

        Returns ``None`` when the URL is not one. Only the first four path segments are read, so a
        caller that rebuilds an API path from the result cannot be steered by anything after them.
        """
        try:
            parsed = urlparse(url)
        except Exception:
            return None
        if parsed.netloc not in {"github.com", "www.github.com"}:
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 4 or parts[2] != item_path:
            return None
        owner, repo, _, number_str = parts[:4]
        if not number_str.isdigit():
            return None
        try:
            # ``isdigit`` is true for digits ``int`` rejects, such as a superscript.
            number = int(number_str)
        except ValueError:
            return None
        return PullRequestRef(owner=owner, repo=repo, number=number)

    @staticmethod
    def parse_pull_request_url(pr_url: str) -> PullRequestRef | None:
        """Parse a GitHub pull request URL. Returns ``None`` when the URL is not one."""
        return GitHubIntegrationBase._parse_repo_item_url(pr_url, "pull")

    @staticmethod
    def parse_issue_url(issue_url: str) -> PullRequestRef | None:
        """Parse a GitHub issue URL. Returns ``None`` when the URL is not one."""
        return GitHubIntegrationBase._parse_repo_item_url(issue_url, "issues")

    def get_pull_request(self, repository: str, pr_number: int) -> dict[str, Any]:
        """Fetch a pull request by repository (``owner/repo`` or just ``repo``) and PR number."""
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        response = self._installation_authenticated_get(
            f"/repos/{repo_path}/pulls/{pr_number}",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
        )
        if response is None:
            return {"success": False, "error": "Network error fetching pull request"}
        if response.status_code != 200:
            return {
                "success": False,
                "error": f"Failed to fetch pull request: {response.text}",
                "status_code": response.status_code,
            }
        try:
            pr = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: get_pull_request non-JSON response",
                repository=repo_path,
                pr_number=pr_number,
            )
            return {"success": False, "error": "Failed to parse pull request JSON"}

        head = pr.get("head") or {}
        base = pr.get("base") or {}
        user = pr.get("user") or {}

        return {
            "success": True,
            "number": pr.get("number"),
            "title": pr.get("title"),
            "body": pr.get("body"),
            "url": pr.get("html_url"),
            "state": pr.get("state"),
            "merged": pr.get("merged", False),
            "draft": pr.get("draft", False),
            "head_branch": head.get("ref"),
            "head_repository": (head.get("repo") or {}).get("full_name"),
            "base_branch": base.get("ref"),
            "repository_private": (base.get("repo") or {}).get("private"),
            "head_sha": head.get("sha"),
            "base_sha": base.get("sha"),
            "repository": repo_path,
            "author": user.get("login"),
            "assignees": [
                entry["login"]
                for entry in (pr.get("assignees") or [])
                if isinstance(entry, dict) and entry.get("login")
            ],
            "requested_reviewers": [
                entry["login"]
                for entry in (pr.get("requested_reviewers") or [])
                if isinstance(entry, dict) and entry.get("login")
            ],
            "requested_teams": [
                entry["slug"]
                for entry in (pr.get("requested_teams") or [])
                if isinstance(entry, dict) and entry.get("slug")
            ],
            "created_at": pr.get("created_at"),
            "updated_at": pr.get("updated_at"),
            "merged_at": pr.get("merged_at"),
            "merged_by": pr.get("merged_by"),
            "closed_at": pr.get("closed_at"),
            # REST reports `false` for a conflict and `null` while GitHub still computes it.
            "mergeable": pr.get("mergeable"),
            "comments": pr.get("comments", 0),
            "review_comments": pr.get("review_comments", 0),
            "commits": pr.get("commits", 0),
            "additions": pr.get("additions", 0),
            "deletions": pr.get("deletions", 0),
            "changed_files": pr.get("changed_files", 0),
        }

    def get_pull_request_reviews(self, repository: str, pr_number: int) -> list[dict[str, Any]]:
        if not _is_safe_github_repo_path(repository) or type(pr_number) is not int or pr_number <= 0:
            raise GitHubIntegrationError("Invalid pull request identity")
        responses, complete = self._installation_authenticated_get_pages(
            f"/repos/{repository}/pulls/{pr_number}/reviews",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/reviews",
            params={"per_page": 100},
        )
        if not complete:
            raise GitHubIntegrationError("Could not fetch all pull request reviews")
        reviews: list[dict[str, Any]] = []
        for response in responses:
            try:
                page = response.json()
            except ValueError as error:
                raise GitHubIntegrationError("Could not parse pull request reviews") from error
            if not isinstance(page, list) or any(not isinstance(review, dict) for review in page):
                raise GitHubIntegrationError("Invalid pull request reviews")
            reviews.extend(page)
        return reviews

    def get_pull_request_from_url(self, pr_url: str) -> dict[str, Any]:
        """Fetch a pull request by its HTML URL (e.g. ``https://github.com/owner/repo/pull/123``)."""
        parsed = self.parse_pull_request_url(pr_url)
        if parsed is None:
            return {"success": False, "error": f"Invalid GitHub pull request URL: {pr_url}"}
        return self.get_pull_request(parsed.repository, parsed.number)

    def close_pull_request(self, repository: str, pr_number: int) -> dict[str, Any]:
        """Close a pull request (``PATCH`` state=closed). ``repository`` is ``owner/repo`` or a bare repo.

        Idempotent: an already-closed or merged PR reports success without reopening it (GitHub
        ignores a closed→closed transition, and closing a merged PR is a no-op).
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        response = self._installation_authenticated_patch(
            f"/repos/{repo_path}/pulls/{pr_number}",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
            json_body={"state": "closed"},
        )
        if response is None:
            return {"success": False, "error": "Network error closing pull request"}
        if response.status_code != 200:
            return {
                "success": False,
                "error": f"Failed to close pull request: {response.text}",
                "status_code": response.status_code,
            }

        try:
            pr = response.json()
        except Exception:
            pr = {}

        return {"success": True, "number": pr.get("number", pr_number), "state": pr.get("state")}

    def update_pull_request_body(self, repository: str, pr_number: int, body: str) -> dict[str, Any]:
        """Replace a pull request's description. ``repository`` is ``owner/repo`` or a bare repo.

        GitHub rejects ``If-Match`` on this endpoint with a 400, so the write cannot be conditional.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        response = self._installation_authenticated_patch(
            f"/repos/{repo_path}/pulls/{pr_number}",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
            json_body={"body": body},
        )
        if response is None:
            return {"success": False, "error": "Network error updating pull request"}
        if response.status_code != 200:
            return {
                "success": False,
                "error": f"Failed to update pull request: {response.text}",
                "status_code": response.status_code,
            }
        return {"success": True, "number": pr_number}

    def close_pull_request_from_url(self, pr_url: str) -> dict[str, Any]:
        """Close a pull request by its HTML URL (e.g. ``https://github.com/owner/repo/pull/123``)."""
        parsed = self.parse_pull_request_url(pr_url)
        if parsed is None:
            return {"success": False, "error": f"Invalid GitHub pull request URL: {pr_url}"}
        return self.close_pull_request(parsed.repository, parsed.number)

    def _post_comment(self, repository: str, number: int, body: str, *, subject: str) -> dict[str, Any]:
        """Comment through the issue-comments endpoint, which serves issues and pull requests alike.

        The endpoint cannot tell the caller which of the two it wrote to, and a GET to find out
        would cost a request per comment. So the caller names the subject, and an error says
        "issue" or "pull request" as the caller knows it to be.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        response = self._installation_authenticated_post(
            f"/repos/{repo_path}/issues/{number}/comments",
            endpoint="/repos/{owner}/{repo}/issues/{issue_number}/comments",
            json_body={"body": body},
        )
        if response is None:
            return {"success": False, "error": f"Network error commenting on {subject}"}
        if response.status_code != 201:
            return {
                "success": False,
                "error": f"Failed to comment on {subject}: {response.text}",
                "status_code": response.status_code,
            }
        return {"success": True}

    def comment_on_issue(self, repository: str, issue_number: int, body: str) -> dict[str, Any]:
        """Post a comment on an issue. ``repository`` is ``owner/repo`` or a bare repo."""
        return self._post_comment(repository, issue_number, body, subject="issue")

    def comment_on_pull_request(self, repository: str, pr_number: int, body: str) -> dict[str, Any]:
        """Post a comment on a pull request. ``repository`` is ``owner/repo`` or a bare repo.

        PR comments use the issues endpoint (a PR is an issue for commenting purposes).
        """
        return self._post_comment(repository, pr_number, body, subject="pull request")

    def comment_on_pull_request_from_url(self, pr_url: str, body: str) -> dict[str, Any]:
        """Post a comment on a pull request by its HTML URL."""
        parsed = self.parse_pull_request_url(pr_url)
        if parsed is None:
            return {"success": False, "error": f"Invalid GitHub pull request URL: {pr_url}"}
        return self.comment_on_pull_request(parsed.repository, parsed.number, body)

    def add_pull_request_assignees(self, repository: str, pr_number: int, assignees: Iterable[str]) -> dict[str, Any]:
        """Add assignees to a pull request. ``repository`` is ``owner/repo`` or a bare repo.

        Additive only. GitHub's add-assignees endpoint never removes an assignee, so a caller
        cannot unassign anybody by leaving them out of ``assignees``, and calling it again with a
        login that is already assigned changes nothing. GitHub also drops a login without push
        access to the repository instead of failing the request, so the returned ``assignees``
        list reports who is on the pull request rather than who was asked for.

        Assignees use the issues endpoint (a PR is an issue for assignment purposes).
        """
        wanted = list(dict.fromkeys(login for login in assignees if login))[:MAX_PR_ASSIGNEES]
        if not wanted:
            return {"success": True, "assignees": []}

        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        response = self._installation_authenticated_post(
            f"/repos/{repo_path}/issues/{pr_number}/assignees",
            endpoint="/repos/{owner}/{repo}/issues/{issue_number}/assignees",
            json_body={"assignees": wanted},
        )
        if response is None:
            return {"success": False, "error": "Network error assigning pull request"}
        if response.status_code != 201:
            return {
                "success": False,
                "error": f"Failed to assign pull request: {response.text}",
                "status_code": response.status_code,
            }
        try:
            issue = response.json()
        except Exception:
            issue = {}
        assigned = [
            entry["login"] for entry in (issue.get("assignees") or []) if isinstance(entry, dict) and entry.get("login")
        ]
        return {"success": True, "assignees": assigned}

    def remove_pull_request_assignees(
        self, repository: str, pr_number: int, assignees: Iterable[str]
    ) -> dict[str, Any]:
        """Remove named assignees from a pull request and return the remaining assignees."""
        unwanted = list(dict.fromkeys(login for login in assignees if login))[:MAX_PR_ASSIGNEES]
        if not unwanted:
            return {"success": True, "assignees": []}

        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        response = self._installation_authenticated_delete(
            f"/repos/{repo_path}/issues/{pr_number}/assignees",
            endpoint="/repos/{owner}/{repo}/issues/{issue_number}/assignees",
            json_body={"assignees": unwanted},
        )
        if response is None:
            return {"success": False, "error": "Network error unassigning pull request"}
        if response.status_code != 200:
            return {
                "success": False,
                "error": f"Failed to unassign pull request: {response.text}",
                "status_code": response.status_code,
            }
        try:
            issue = response.json()
        except Exception:
            issue = {}
        remaining = [
            entry["login"] for entry in (issue.get("assignees") or []) if isinstance(entry, dict) and entry.get("login")
        ]
        return {"success": True, "assignees": remaining}

    def request_pull_request_reviews(self, repository: str, pr_number: int, reviewers: Iterable[str]) -> dict[str, Any]:
        """Request reviews from GitHub users on a pull request."""
        wanted = list(dict.fromkeys(login for login in reviewers if login))
        if not wanted:
            return {"success": True, "requested_reviewers": []}

        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        requested_reviewers: list[str] = []
        batches = deque(
            wanted[offset : offset + MAX_PR_REVIEWERS] for offset in range(0, len(wanted), MAX_PR_REVIEWERS)
        )
        rejected = 0
        while batches:
            batch = batches.popleft()
            response = self._installation_authenticated_post(
                f"/repos/{repo_path}/pulls/{pr_number}/requested_reviewers",
                endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/requested_reviewers",
                json_body={"reviewers": batch},
            )
            if response is None:
                return {"success": False, "error": "Network error requesting pull request reviews"}
            try:
                details = response.json() if response.status_code == 422 else {}
            except Exception:
                details = {}
            errors = details.get("errors") if isinstance(details, dict) else None
            reviewer_validation_failed = any(
                isinstance(error, dict) and error.get("field") == "reviewers"
                for error in (errors if isinstance(errors, list) else [])
            )
            if response.status_code == 422 and reviewer_validation_failed:
                if len(batch) == 1:
                    rejected += 1
                else:
                    midpoint = len(batch) // 2
                    batches.appendleft(batch[midpoint:])
                    batches.appendleft(batch[:midpoint])
                continue
            if response.status_code != 201:
                return {
                    "success": False,
                    "error": f"Failed to request pull request reviews: {response.text}",
                    "status_code": response.status_code,
                }
            try:
                pull_request = response.json()
            except Exception:
                pull_request = {}
            requested_reviewers.extend(
                entry["login"]
                for entry in (pull_request.get("requested_reviewers") or [])
                if isinstance(entry, dict) and entry.get("login")
            )
        if rejected:
            logger.warning(
                "GitHubIntegration: review requests rejected",
                repository=repo_path,
                pr_number=pr_number,
                rejected=rejected,
            )
        return {"success": True, "requested_reviewers": list(dict.fromkeys(requested_reviewers))}

    def get_removed_pull_request_reviewers(self, repository: str, pr_number: int) -> set[str] | None:
        """Return removed review recipients, or None when the history is incomplete."""
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        responses, complete = self._installation_authenticated_get_pages(
            f"/repos/{repo_path}/issues/{pr_number}/timeline",
            endpoint="/repos/{owner}/{repo}/issues/{issue_number}/timeline",
            params={"per_page": 100},
        )
        if not complete:
            return None

        removed: set[str] = set()
        for response in responses:
            try:
                events = response.json()
            except Exception:
                return None
            if not isinstance(events, list):
                return None
            for event in events:
                if not isinstance(event, dict) or event.get("event") != "review_request_removed":
                    continue
                reviewer = event.get("requested_reviewer")
                if isinstance(reviewer, dict) and isinstance(reviewer.get("login"), str):
                    removed.add(reviewer["login"].lower())
        return removed

    def list_submitted_pull_request_reviewers(self, repository: str, pr_number: int) -> dict[str, Any]:
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        responses, complete = self._installation_authenticated_get_pages(
            f"/repos/{repo_path}/pulls/{pr_number}/reviews",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/reviews",
            params={"per_page": 100},
        )
        if not complete:
            return {"success": False, "error": "Failed to list pull request reviews"}

        reviewed_by: list[str] = []
        for response in responses:
            try:
                reviews = response.json()
            except Exception:
                return {"success": False, "error": "Failed to parse pull request reviews JSON"}
            if not isinstance(reviews, list):
                return {"success": False, "error": "Pull request reviews JSON is not a list"}
            for review in reviews:
                if not isinstance(review, dict) or review.get("state") not in {
                    "APPROVED",
                    "CHANGES_REQUESTED",
                    "COMMENTED",
                    "DISMISSED",
                }:
                    continue
                user = review.get("user")
                if isinstance(user, dict) and isinstance(user.get("login"), str):
                    reviewed_by.append(user["login"])
        return {"success": True, "reviewed_by": reviewed_by}

    def add_pull_request_labels(self, repository: str, pr_number: int, labels: Iterable[str]) -> dict[str, Any]:
        """Add labels to a pull request. ``repository`` is ``owner/repo`` or a bare repo.

        Additive only. GitHub's add-labels endpoint never removes a label, so a caller cannot clear
        one by leaving it out of ``labels``, and adding a label the pull request already carries
        changes nothing. A name the repository does not define yet is created first, because GitHub
        refuses the whole call otherwise.

        Labels use the issues endpoint (a PR is an issue for labelling purposes).
        """
        wanted = list(dict.fromkeys(name.strip() for name in labels if name and name.strip()))[:MAX_PR_LABELS]
        if not wanted or any(len(name) > MAX_LABEL_NAME_LENGTH for name in wanted):
            return {"success": True, "labels": []}

        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        path = f"/repos/{repo_path}/issues/{pr_number}/labels"
        endpoint = "/repos/{owner}/{repo}/issues/{issue_number}/labels"

        response = self._installation_authenticated_post(path, endpoint=endpoint, json_body={"labels": wanted})
        if response is not None and response.status_code == 422:
            # 422 is what an undefined label name reads as, so create the names and try once more.
            # A name that already exists costs one refused create, never a lost label.
            for name in wanted:
                self._create_repository_label(repo_path, name)
            response = self._installation_authenticated_post(path, endpoint=endpoint, json_body={"labels": wanted})
        if response is None:
            return {"success": False, "error": "Network error labelling pull request"}
        if response.status_code != 200:
            return {
                "success": False,
                "error": f"Failed to label pull request: {response.text}",
                "status_code": response.status_code,
            }
        try:
            body = response.json()
        except Exception:
            body = []
        applied = [entry["name"] for entry in body if isinstance(entry, dict) and entry.get("name")]
        return {"success": True, "labels": applied}

    def _create_repository_label(self, repo_path: str, name: str) -> bool:
        """Define ``name`` as a label in the repository. Returns whether it exists afterwards.

        No color is chosen, so GitHub picks one and the team can restyle the label without this
        ever writing over their choice. A label somebody created in between answers 422, which
        counts as existing.
        """
        response = self._installation_authenticated_post(
            f"/repos/{repo_path}/labels",
            endpoint="/repos/{owner}/{repo}/labels",
            json_body={"name": name},
        )
        if response is None:
            return False
        return response.status_code in (201, 422)

    def is_assignable(self, repository: str, login: str) -> dict[str, Any]:
        """Whether ``login`` can be assigned to issues and pull requests in ``repository``.

        The add-assignees endpoint drops a login it cannot assign instead of failing, so a caller
        that must know whether one specific person lands checks here first.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        if not _is_safe_github_repo_path(repo_path) or "/" in login or ".." in login:
            return {"success": False, "error": "Unsafe repository or login for an assignee check"}

        response = self._installation_authenticated_get(
            f"/repos/{repo_path}/assignees/{login}",
            endpoint="/repos/{owner}/{repo}/assignees/{assignee}",
        )
        if response is None:
            return {"success": False, "error": "Network error checking assignee"}
        if response.status_code == 204:
            return {"success": True, "assignable": True}
        if response.status_code == 404:
            return {"success": True, "assignable": False}
        return {
            "success": False,
            "error": f"Failed to check assignee: {response.text}",
            "status_code": response.status_code,
        }

    def list_pull_request_files(self, repository: str, pr_number: int) -> dict[str, Any]:
        """The paths of the first page of files a pull request changes, at most 100.

        One page only, so a very large pull request costs one read. Callers that need every path
        must not use this.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        response = self._installation_authenticated_get(
            f"/repos/{repo_path}/pulls/{pr_number}/files",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/files",
            params={"per_page": 100},
        )
        if response is None:
            return {"success": False, "error": "Network error listing pull request files"}
        if response.status_code != 200:
            return {
                "success": False,
                "error": f"Failed to list pull request files: {response.text}",
                "status_code": response.status_code,
            }
        try:
            files = response.json()
        except Exception:
            return {"success": False, "error": "Failed to parse pull request files JSON"}
        paths = [
            entry["filename"]
            for entry in (files if isinstance(files, list) else [])
            if isinstance(entry, dict) and isinstance(entry.get("filename"), str)
        ]
        return {"success": True, "paths": paths}

    def was_ever_unassigned(self, repository: str, issue_number: int) -> dict[str, Any]:
        """Whether anybody ever removed an assignee from an issue or pull request.

        Reads every page of the issue events, so a failed page comes back as a failure rather than as
        "never unassigned".
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        responses, complete = self._installation_authenticated_get_pages(
            f"/repos/{repo_path}/issues/{issue_number}/events",
            endpoint="/repos/{owner}/{repo}/issues/{issue_number}/events",
            params={"per_page": 100},
        )
        if not complete:
            last = responses[-1] if responses else None
            return {
                "success": False,
                "error": f"Failed to list issue events: {last.text if last is not None else 'network error'}",
                "status_code": last.status_code if last is not None else None,
            }
        for response in responses:
            try:
                events = response.json()
            except Exception:
                return {"success": False, "error": "Failed to parse issue events JSON"}
            if not isinstance(events, list):
                return {"success": False, "error": "Issue events JSON is not a list"}
            if any(isinstance(event, dict) and event.get("event") == "unassigned" for event in events):
                return {"success": True, "unassigned": True}
        return {"success": True, "unassigned": False}

    def list_team_members(self, org: str, team_slug: str) -> dict[str, Any]:
        """The logins of every member of a GitHub team, including members of its child teams.

        Needs the app's organization members read permission. Without it GitHub answers 403, which
        comes back as a failure.
        """
        responses, complete = self._installation_authenticated_get_pages(
            f"/orgs/{org}/teams/{team_slug}/members",
            endpoint="/orgs/{org}/teams/{team_slug}/members",
            params={"per_page": 100},
        )
        if not complete:
            last = responses[-1] if responses else None
            return {
                "success": False,
                "error": f"Failed to list team members: {last.text if last is not None else 'network error'}",
                "status_code": last.status_code if last is not None else None,
            }
        logins: list[str] = []
        for response in responses:
            try:
                members = response.json()
            except Exception:
                return {"success": False, "error": "Failed to parse team members JSON"}
            logins.extend(
                entry["login"]
                for entry in (members if isinstance(members, list) else [])
                if isinstance(entry, dict) and isinstance(entry.get("login"), str)
            )
        return {"success": True, "logins": logins}

    def add_pull_request_assignees_from_url(self, pr_url: str, assignees: Iterable[str]) -> dict[str, Any]:
        """Add assignees to a pull request by its HTML URL."""
        parsed = self.parse_pull_request_url(pr_url)
        if parsed is None:
            return {"success": False, "error": f"Invalid GitHub pull request URL: {pr_url}"}
        return self.add_pull_request_assignees(parsed.repository, parsed.number, assignees)

    def get_pull_request_checks(self, repository: str, pr_number: int) -> dict[str, Any]:
        """Fetch the CI status for a PR — GitHub Actions check runs plus commit statuses from external
        CI and GitHub Apps, merged into one normalized list (mirrors the checks GitHub shows on the PR page).

        Returns ``{"success": True, "checks": [...], "has_conflict": bool}`` on success, or
        ``{"success": False, "error": ...}`` on a handled failure. ``has_conflict`` comes from the pull
        request this already reads, so it costs no extra call. Rate limits raise :class:`GitHubRateLimitError`.
        """
        pr = self.get_pull_request(repository, pr_number)
        if not pr.get("success"):
            return {"success": False, "error": pr.get("error", "Failed to fetch pull request")}
        head_sha = pr.get("head_sha")
        if not head_sha:
            return {"success": False, "error": "Pull request has no head commit"}

        permissions = self.integration.config.get("permissions")
        if isinstance(permissions, dict) and permissions and permissions.get("checks") not in {"read", "write"}:
            return {
                "success": False,
                "error": "GitHub App is missing permission to read check runs",
                "error_code": "github_checks_permission_missing",
            }

        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        checks: list[dict[str, Any]] = []

        # GitHub Actions (and any Checks-API app) — the primary source for a modern repo.
        runs_responses, runs_complete = self._installation_authenticated_get_pages(
            f"/repos/{repo_path}/commits/{head_sha}/check-runs",
            endpoint="/repos/{owner}/{repo}/commits/{ref}/check-runs",
            params={"per_page": 100},
        )
        if not runs_complete:
            return {"success": False, "error": "GitHub could not return every check run"}
        for runs_response in runs_responses:
            try:
                runs_body = runs_response.json()
            except Exception:
                logger.warning("GitHubIntegration: check-runs non-JSON response", repository=repo_path)
                runs_body = {}
            for run in (runs_body.get("check_runs") if isinstance(runs_body, dict) else None) or []:
                if not isinstance(run, dict):
                    continue
                checks.append(
                    {
                        "name": run.get("name") or "check",
                        "status": run.get("status"),
                        "conclusion": run.get("conclusion"),
                        "url": run.get("html_url") or run.get("details_url"),
                    }
                )

        # Commit statuses remain the mechanism used by external CI and GitHub Apps, including our Visual
        # Review integration. The Statuses API returns them separately from Checks-API check runs.
        status_responses, statuses_complete = self._installation_authenticated_get_pages(
            f"/repos/{repo_path}/commits/{head_sha}/status",
            endpoint="/repos/{owner}/{repo}/commits/{ref}/status",
            params={"per_page": 100},
        )
        if not statuses_complete:
            return {"success": False, "error": "GitHub could not return every commit status"}
        for status_response in status_responses:
            try:
                status_body = status_response.json()
            except Exception:
                logger.warning("GitHubIntegration: commit-status non-JSON response", repository=repo_path)
                status_body = {}
            for st in (status_body.get("statuses") if isinstance(status_body, dict) else None) or []:
                if not isinstance(st, dict):
                    continue
                mapped_status, mapped_conclusion = self._map_commit_status_state(st.get("state"))
                checks.append(
                    {
                        "name": st.get("context") or "status",
                        "status": mapped_status,
                        "conclusion": mapped_conclusion,
                        "url": st.get("target_url"),
                    }
                )

        return {"success": True, "checks": checks, "has_conflict": pr.get("mergeable") is False}

    @staticmethod
    def _map_commit_status_state(state: str | None) -> tuple[str, str | None]:
        """Map a commit-status ``state`` onto the check-run ``(status, conclusion)`` shape."""
        if state == "success":
            return "completed", "success"
        if state in ("failure", "error"):
            return "completed", "failure"
        return "in_progress", None

    @staticmethod
    def normalize_pr_comment(raw: object, comment_type: str) -> NormalizedPRComment | None:
        """Shape a raw GitHub comment into the wire contract shared by the read path and the write
        endpoints. ``reactions`` is left empty; the read path fills it for review comments that have any."""
        if not isinstance(raw, dict):
            return None
        user = raw.get("user") or {}
        is_review = comment_type == "review"
        return {
            # Direct access on the primary key: a GitHub comment always carries an `id`, and
            # coercing a missing one to the string "None" would collide as a React key downstream.
            "id": str(raw["id"]),
            "author": user.get("login"),
            "author_avatar_url": user.get("avatar_url"),
            "body": raw.get("body") or "",
            "created_at": raw.get("created_at"),
            "url": raw.get("html_url"),
            "comment_type": comment_type,
            # Only review comments are anchored to a file position in the diff.
            "path": raw.get("path") if is_review else None,
            "line": raw.get("line") if is_review else None,
            "start_line": raw.get("start_line") if is_review else None,
            "side": raw.get("side") if is_review else None,
            "diff_hunk": raw.get("diff_hunk") if is_review else None,
            "in_reply_to_id": str(raw["in_reply_to_id"]) if is_review and raw.get("in_reply_to_id") else None,
            "commit_id": raw.get("commit_id") if is_review else None,
            "reactions": [],
        }

    def _get_issue_comment_pages(self, repository: str, pr_number: int) -> tuple[list[requests.Response], bool]:
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        return self._installation_authenticated_get_pages(
            f"/repos/{repo_path}/issues/{pr_number}/comments",
            endpoint="/repos/{owner}/{repo}/issues/{issue_number}/comments",
            params={"per_page": 100},
        )

    def has_pull_request_comment(self, repository: str, pr_number: int, marker: str) -> bool | None:
        """Return None when an incomplete read cannot prove the marker is absent."""
        responses, complete = self._get_issue_comment_pages(repository, pr_number)
        for response in responses:
            if response.status_code != 200:
                return None
            try:
                comments = response.json()
            except ValueError:
                return None
            if not isinstance(comments, list):
                return None
            for comment in comments:
                if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
                    return None
                if marker in comment["body"]:
                    return True
        return False if complete else None

    def get_pull_request_merge_queue_state(self, repository: str, pr_number: int) -> MergeQueueState | None:
        """Read the Trunk merge queue state off the pull request's comments; None when Trunk does not manage it.

        Raises GitHubIntegrationError on an incomplete read, because a missed Trunk comment reads as
        "not in the queue" and lets a caller push into it.
        """
        if not _is_safe_github_repo_path(repository):
            raise GitHubIntegrationError(f"Unsafe repository path: {repository!r}")
        responses, complete = self._get_issue_comment_pages(repository, pr_number)
        comments: list[Mapping[str, Any]] = []
        for response in responses:
            try:
                page = response.json() if response.status_code == 200 else None
            except ValueError:
                page = None
            if not isinstance(page, list):
                raise GitHubIntegrationError(
                    f"Could not read the comments of {repository}#{pr_number}", status_code=response.status_code
                )
            comments.extend(comment for comment in page if isinstance(comment, dict))
        if not complete:
            raise GitHubIntegrationError(f"Could not read every comment of {repository}#{pr_number}")
        return MergeQueueState.from_comments(comments)

    def get_pull_request_comments(self, repository: str, pr_number: int) -> dict[str, Any]:
        """Fetch a PR's conversation comments and inline review comments, merged chronologically.

        Returns ``{"success": True, "comments": [...]}`` on success, or ``{"success": False, "error": ...}``
        on a handled failure. Rate limits raise :class:`GitHubRateLimitError`. Best-effort per source:
        a failure fetching one comment kind still returns whatever the other kind yielded.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"

        comments: list[NormalizedPRComment] = []
        hydrated_reactions = 0
        for path, comment_type, endpoint in (
            (f"issues/{pr_number}/comments", "conversation", "/repos/{owner}/{repo}/issues/{issue_number}/comments"),
            (f"pulls/{pr_number}/comments", "review", "/repos/{owner}/{repo}/pulls/{pull_number}/comments"),
        ):
            responses, _complete = self._installation_authenticated_get_pages(
                f"/repos/{repo_path}/{path}",
                endpoint=endpoint,
                params={"per_page": 100},
            )
            for response in responses:
                if response.status_code != 200:
                    continue
                try:
                    body = response.json()
                except Exception:
                    logger.warning(
                        "GitHubIntegration: get_pull_request_comments non-JSON response", repository=repo_path
                    )
                    continue
                if not isinstance(body, list):
                    continue
                for raw in body:
                    normalized = self.normalize_pr_comment(raw, comment_type)
                    if normalized is None:
                        continue
                    if comment_type == "review" and hydrated_reactions < MAX_REACTION_HYDRATIONS:
                        reaction_summary = raw.get("reactions") or {}
                        if isinstance(reaction_summary, dict) and reaction_summary.get("total_count"):
                            normalized["reactions"] = self._get_review_comment_reactions(repo_path, str(raw["id"]))
                            hydrated_reactions += 1
                    comments.append(normalized)

        # Merge both streams into a single chronological thread; entries without a timestamp sort last.
        comments.sort(key=lambda c: c.get("created_at") or "")
        return {"success": True, "comments": comments}

    def _get_review_comment_reactions(self, repo_path: str, comment_id: str) -> list[dict[str, Any]]:
        """Fetch a review comment's reactions, each with its id, content, and reactor login.

        Returned per-reactor (not just counts) so the frontend can group them, highlight the viewer's
        own, and delete them by id. Best-effort: returns [] on any non-200 / parse failure.
        """
        try:
            # One page only: a comment past 100 reactions isn't worth extra round trips here.
            response = self._installation_authenticated_get(
                f"/repos/{repo_path}/pulls/comments/{comment_id}/reactions",
                endpoint="/repos/{owner}/{repo}/pulls/comments/{comment_id}/reactions",
                params={"per_page": 100},
            )
        except Exception:
            logger.warning("GitHubIntegration: reactions fetch failed", repository=repo_path, comment_id=comment_id)
            return []
        if response is None or response.status_code != 200:
            return []
        try:
            body = response.json()
        except Exception:
            return []
        if not isinstance(body, list):
            return []
        out: list[dict[str, Any]] = []
        for reaction in body:
            if isinstance(reaction, dict) and reaction.get("content") and reaction.get("id") is not None:
                out.append(
                    {
                        "id": str(reaction["id"]),
                        "content": reaction["content"],
                        "user_login": (reaction.get("user") or {}).get("login"),
                    }
                )
        return out

    def find_pull_request_urls_for_branch(self, repository: str, branch: str) -> list[str]:
        """Return the HTML URLs of open or closed PRs whose head is ``branch`` in ``repository``.

        ``repository`` is ``owner/repo`` (or a bare repo, resolved against the org). Results come
        from the installation token's own API call, so they are inherently trusted — not
        user-supplied like ``output.pr_url``. Best-effort: returns [] on a bad repo, non-200, or
        error — except rate limits (``GitHubRateLimitError``) and, on a sheddable instance, budget
        denial (``GitHubEgressBudgetExhausted``), which raise so callers can defer the sweep.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        owner = repo_path.split("/", 1)[0]
        response = self._installation_authenticated_get(
            f"/repos/{repo_path}/pulls",
            endpoint="/repos/{owner}/{repo}/pulls",
            params={"head": f"{owner}:{branch}", "state": "all", "per_page": 10},
        )
        if response is None or response.status_code != 200:
            return []
        try:
            pulls = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: find_pull_request_urls_for_branch non-JSON response", repository=repo_path
            )
            return []
        if not isinstance(pulls, list):
            return []
        return [pr["html_url"] for pr in pulls if isinstance(pr, dict) and isinstance(pr.get("html_url"), str)]

    def has_open_pull_request_with_base(self, repository: str, branch: str) -> bool:
        """Whether an open pull request from the same repository uses ``branch`` as its base, which means pull requests are stacked on it.

        Fork pull requests do not count, because anyone can open one against any branch.
        Raises GitHubIntegrationError on a failed read, because a missed stacked pull request lets a
        caller commit under it.
        """
        if not _is_safe_github_repo_path(repository):
            raise GitHubIntegrationError(f"Unsafe repository path: {repository!r}")
        responses, complete = self._installation_authenticated_get_pages(
            f"/repos/{repository}/pulls",
            endpoint="/repos/{owner}/{repo}/pulls",
            params={"base": branch, "state": "open", "per_page": 100},
        )
        for response in responses:
            try:
                pulls = response.json() if response.status_code == 200 else None
            except ValueError:
                pulls = None
            if not isinstance(pulls, list):
                raise GitHubIntegrationError(
                    f"Could not list the pull requests based on {repository}:{branch}", status_code=response.status_code
                )
            for pull in pulls:
                head_repo = ((pull.get("head") or {}).get("repo") or {}) if isinstance(pull, dict) else {}
                if str(head_repo.get("full_name", "")).lower() == repository.lower():
                    return True
        if not complete:
            raise GitHubIntegrationError(f"Could not list every pull request based on {repository}:{branch}")
        return False

    def get_open_pull_request_for_head(self, repository: str, branch: str) -> dict[str, Any] | None:
        """Return the OPEN pull request whose head is ``branch`` — its number, HTML url, and base ref.

        ``repository`` is ``owner/repo`` (or a bare repo, resolved against the org). Lets a caller
        that owns a deterministic branch name find the PR it already opened, instead of opening a
        second one. Best-effort: returns None on a bad repo, non-200, no open PR, or any error.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        owner = repo_path.split("/", 1)[0]
        response = self._installation_authenticated_get(
            f"/repos/{repo_path}/pulls",
            endpoint="/repos/{owner}/{repo}/pulls",
            params={"head": f"{owner}:{branch}", "state": "open", "per_page": 1},
        )
        if response is None or response.status_code != 200:
            return None
        try:
            pulls = response.json()
        except Exception:
            logger.warning("GitHubIntegration: get_open_pull_request_for_head non-JSON response", repository=repo_path)
            return None
        if not isinstance(pulls, list) or not pulls or not isinstance(pulls[0], dict):
            return None
        pull = pulls[0]
        number = pull.get("number")
        if not isinstance(number, int):
            return None
        base = (pull.get("base") or {}).get("ref")
        return {
            "number": number,
            "url": pull.get("html_url") if isinstance(pull.get("html_url"), str) else None,
            "base": base if isinstance(base, str) and base else None,
        }

    def get_open_pr_base_for_head(self, repository: str, branch: str) -> str | None:
        """Return the base branch of an OPEN pull request whose head is ``branch``, if one exists.

        Distinguishes a branch that *heads* an open PR (work continues on it) from a branch used as
        a PR *base*. Best-effort: returns None on a bad repo, non-200, no open PR, or any error.
        """
        pull = self.get_open_pull_request_for_head(repository, branch)
        return pull.get("base") if pull else None

    _PR_SNAPSHOT_QUERY = """
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          number title url state isDraft mergeable updatedAt headRefName headRefOid
          author { login }
          reviewDecision
          reviewRequests(first: 50) {
            nodes { requestedReviewer { __typename ... on User { login } ... on Team { slug } } }
          }
          reviewThreads(first: 100) { nodes { isResolved } }
          commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
        }
      }
    }
    """

    # GitHub surfaces its own transient server errors not as a 5xx but as an HTTP 200 with
    # ``data: null`` and an ``errors`` body — the documented "Something went wrong while
    # executing your query" class, plus ``SERVICE_UNAVAILABLE``/timeout errors. Because the
    # HTTP status is 200, :meth:`api_request`'s status-code retry never sees them, so we detect
    # and retry them here. They are safe to repeat (GraphQL reads are idempotent and the query
    # never executed); deterministic field-level errors (permissions, validation) are not.
    _TRANSIENT_GRAPHQL_ERROR_TYPES = frozenset({"SERVICE_UNAVAILABLE"})
    _TRANSIENT_GRAPHQL_ERROR_MESSAGES = ("something went wrong while executing your query",)
    # Total GraphQL attempts (initial + retries) when GitHub returns a transient body error.
    _GRAPHQL_TRANSIENT_ATTEMPTS = 3
    # GitHub reports its GraphQL point limit as a 200 whose ``errors`` carry one of these types.
    _GRAPHQL_RATE_LIMIT_ERROR_TYPES = frozenset({"RATE_LIMITED", "RATE_LIMIT"})
    # The GraphQL point limit resets hourly, so a response without a reset header waits this long.
    _GRAPHQL_RATE_LIMIT_DEFAULT_RETRY_SECONDS = 60

    @classmethod
    def _graphql_errors_are_transient(cls, errors: list) -> bool:
        """True when the GraphQL ``errors`` body is one of GitHub's retryable server-side failures.

        Conservative: any single error that isn't a known transient class (e.g. a field-level
        permission or validation error) makes the whole response non-retryable, so we never
        loop on a deterministic failure.
        """
        if not errors:
            return False
        for error in errors:
            if not isinstance(error, dict):
                return False
            if error.get("type") in cls._TRANSIENT_GRAPHQL_ERROR_TYPES:
                continue
            message = str(error.get("message", "")).lower()
            if any(marker in message for marker in cls._TRANSIENT_GRAPHQL_ERROR_MESSAGES):
                continue
            return False
        return True

    @classmethod
    def _graphql_errors_are_rate_limited(cls, errors: Any) -> bool:
        if not isinstance(errors, list):
            return False
        for error in errors:
            if not isinstance(error, dict):
                continue
            extensions = error.get("extensions")
            types = {error.get("type")}
            if isinstance(extensions, dict):
                types |= {extensions.get("type"), extensions.get("code")}
            if types & cls._GRAPHQL_RATE_LIMIT_ERROR_TYPES:
                return True
        return False

    def _gh_graphql(
        self,
        query: str,
        variables: dict[str, Any],
        *,
        endpoint: str,
        timeout: float = 10,
        retry_transient: bool = True,
        priority: Priority | None = None,
        raise_rate_limit: bool = False,
        deadline: float | None = None,
    ) -> dict:
        """Authenticated POST to the GitHub GraphQL API. Returns the ``data`` object.

        GraphQL queries are read-only, so a POST retry on transient failures is safe —
        hence ``retry_transient=True`` on the shared :meth:`api_request` lifecycle, plus an
        extra retry loop here for GitHub's 200-with-``errors`` transient server errors that
        the status-code retry can't catch. A mutation passes ``retry_transient=False``: a
        network error can arrive after GitHub already ran the write, so a repeat is the
        caller's decision to make, not this method's.

        GitHub answers an exhausted GraphQL point budget with a 200 and rate-limit errors, which
        raises ``GitHubIntegrationError`` like any other GraphQL error. ``raise_rate_limit=True``
        raises ``GitHubRateLimitError`` for it instead, so a caller that sends many queries can stop.

        ``deadline`` is a ``time.monotonic()`` value that bounds every attempt together, as on :meth:`api_request`.
        """
        errors: Any = None
        attempts = self._GRAPHQL_TRANSIENT_ATTEMPTS if retry_transient else 1
        for attempt in range(attempts):
            response = self.api_request(
                "POST",
                "/graphql",
                endpoint=endpoint,
                json_body={"query": query, "variables": variables},
                timeout=timeout,
                retry_transient=retry_transient,
                priority=priority,
                deadline=deadline,
            )
            if response.status_code != 200:
                raise GitHubIntegrationError(
                    f"GitHubIntegration: _gh_graphql {response.status_code} on {endpoint}: {response.text[:300]}",
                    status_code=response.status_code,
                )
            body = response.json()
            data = body.get("data")
            errors = body.get("errors")
            if not errors:
                return data or {}
            if raise_rate_limit and self._graphql_errors_are_rate_limited(errors):
                try:
                    reset_at = int(response.headers.get("x-ratelimit-reset", ""))
                    retry_after = max(1, reset_at - int(time.time()))
                except (TypeError, ValueError):
                    retry_after = self._GRAPHQL_RATE_LIMIT_DEFAULT_RETRY_SECONDS
                raise GitHubRateLimitError(
                    f"GitHubIntegration: GraphQL rate limited on {endpoint}", retry_after=retry_after
                )
            if data:
                # GitHub can return useful partial data with field-level permission errors.
                logger.warning("GitHubIntegration: GraphQL partial errors", endpoint=endpoint, errors=errors)
                return data
            # No data — a hard failure. Retry GitHub's transient server errors; raise the rest.
            if not self._graphql_errors_are_transient(errors):
                break
            if attempt < attempts - 1:
                logger.info(
                    "GitHubIntegration: retrying transient GraphQL error",
                    endpoint=endpoint,
                    attempt=attempt,
                    errors=errors,
                )
        raise GitHubIntegrationError(f"GitHubIntegration: GraphQL errors on {endpoint}: {errors}")

    @staticmethod
    def _map_pr_state(gql_state: str | None, is_draft: bool) -> str:
        if gql_state == "MERGED":
            return "merged"
        if gql_state == "CLOSED":
            return "closed"
        if is_draft:
            return "draft"
        return "open"

    @staticmethod
    def _map_ci_status(rollup_state: str | None) -> str:
        if rollup_state == "SUCCESS":
            return "passing"
        if rollup_state in ("FAILURE", "ERROR"):
            return "failing"
        if rollup_state in ("PENDING", "EXPECTED"):
            return "pending"
        return "none"

    @staticmethod
    def _map_mergeable(gql_mergeable: str | None) -> bool | None:
        if gql_mergeable == "MERGEABLE":
            return True
        if gql_mergeable == "CONFLICTING":
            return False
        return None

    def get_pull_request_snapshot(self, pr_url: str) -> dict[str, Any]:
        """Fetch the classification-relevant PR signals in one GraphQL call.

        On any handled failure returns ``{"success": False, "error": ...}``; unexpected errors
        raise ``GitHubIntegrationError``. GitHub rate limits raise ``GitHubRateLimitError``, and on
        a sheddable instance (``priority=NORMAL/BATCH``) a denied budget raises
        ``GitHubEgressBudgetExhausted`` — callers own the back-off for both.
        """
        parsed = self.parse_pull_request_url(pr_url)
        if parsed is None:
            return {"success": False, "error": f"Invalid GitHub pull request URL: {pr_url}"}

        data = self._gh_graphql(
            self._PR_SNAPSHOT_QUERY,
            {"owner": parsed.owner, "repo": parsed.repo, "number": parsed.number},
            endpoint="/graphql:pullRequestSnapshot",
        )
        pr = ((data or {}).get("repository") or {}).get("pullRequest")
        if not pr:
            return {"success": False, "error": f"Pull request not found: {pr_url}"}

        rollup_nodes = ((pr.get("commits") or {}).get("nodes")) or []
        rollup_state = None
        if rollup_nodes:
            rollup_state = ((rollup_nodes[0].get("commit") or {}).get("statusCheckRollup") or {}).get("state")

        thread_nodes = ((pr.get("reviewThreads") or {}).get("nodes")) or []
        unresolved_threads = sum(1 for t in thread_nodes if t and t.get("isResolved") is False)

        reviewer_logins: list[str] = []
        for node in ((pr.get("reviewRequests") or {}).get("nodes")) or []:
            reviewer = (node or {}).get("requestedReviewer") or {}
            login = reviewer.get("login") or reviewer.get("slug")
            if login:
                reviewer_logins.append(login)

        review_decision = pr.get("reviewDecision")
        author = (pr.get("author") or {}).get("login")

        return {
            "success": True,
            "number": pr.get("number"),
            "title": pr.get("title") or "",
            "url": pr.get("url") or pr_url,
            "state": self._map_pr_state(pr.get("state"), bool(pr.get("isDraft"))),
            "ci_status": self._map_ci_status(rollup_state),
            "review_decision": review_decision.lower() if isinstance(review_decision, str) else None,
            "unresolved_threads": unresolved_threads,
            "mergeable": self._map_mergeable(pr.get("mergeable")),
            "author_login": author,
            "head_branch": pr.get("headRefName"),
            "head_sha": pr.get("headRefOid"),
            "requested_reviewer_logins": reviewer_logins,
            "updated_at": pr.get("updatedAt"),
        }

    # Labels are read alongside the draft state so one round trip answers both "is there anything to
    # do" and "is the caller allowed to do it", instead of a second call between the read and the write.
    _PR_READY_STATE_QUERY = """
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          id
          isDraft
          state
          headRefOid
          labels(first: 100) { nodes { name } }
          timelineItems(itemTypes: [READY_FOR_REVIEW_EVENT, CONVERT_TO_DRAFT_EVENT], first: 1) {
            nodes { __typename }
          }
        }
      }
    }
    """

    _MARK_PR_READY_MUTATION = """
    mutation($pullRequestId: ID!) {
      markPullRequestReadyForReview(input: { pullRequestId: $pullRequestId }) {
        pullRequest { isDraft }
      }
    }
    """

    def mark_pull_request_ready_for_review(
        self,
        repository: str,
        pr_number: int,
        *,
        skip_labels: Collection[str] = (),
        expected_head_sha: str | None = None,
    ) -> dict[str, Any]:
        """Take a draft pull request out of draft. ``repository`` is ``owner/repo`` or a bare repo.

        GraphQL rather than REST because REST cannot do it: ``PATCH /repos/{owner}/{repo}/pulls/{n}``
        ignores ``draft``, and ``markPullRequestReadyForReview`` is the only endpoint that undrafts.

        Only ever moves a pull request that has never left the draft state it opened in. A pull
        request somebody already marked ready, or put back into draft, keeps whatever they chose,
        however long the caller took to get here.

        Returns ``{"success": True, "changed": ...}``. ``changed`` is False when there was nothing
        to do, with ``reason`` naming which of the guards stopped it: ``not_draft`` for a pull
        request already ready, ``closed`` for one that is closed or merged, ``draft_state_decided``
        for one whose draft state a person has already moved, or ``label`` when it carries one of
        ``skip_labels`` (matched case-insensitively). A pull request GitHub would not
        return, and a mutation it rejected, come back as ``{"success": False, "error": ...}``;
        transport failures raise :class:`GitHubIntegrationError`, and rate limits and a denied egress
        budget raise, as everywhere else on this client.
        """
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        owner, _, repo = repo_path.partition("/")

        data = self._gh_graphql(
            self._PR_READY_STATE_QUERY,
            {"owner": owner, "repo": repo, "number": pr_number},
            endpoint="/graphql:pullRequestReadyState",
        )
        pr = ((data or {}).get("repository") or {}).get("pullRequest")
        if not pr:
            return {"success": False, "error": f"Pull request not found: {repo_path}#{pr_number}"}
        if pr.get("state") != "OPEN":
            return {"success": True, "changed": False, "reason": "closed"}
        if not pr.get("isDraft"):
            return {"success": True, "changed": False, "reason": "not_draft"}
        if expected_head_sha is not None and pr.get("headRefOid") != expected_head_sha:
            return {"success": True, "changed": False, "reason": "head_changed"}
        # Somebody already moved this pull request between draft and ready, so its current draft
        # state is a decision rather than the state it opened in. Reading the timeline is what makes
        # that durable: a caller that queues this work cannot otherwise tell a pull request that was
        # always a draft from one a person put back into draft while the call waited.
        # Count the returned nodes, never `totalCount`: GitHub ignores the `itemTypes` filter when it
        # computes that field, so it reports every timeline item and would match any busy pull request.
        if (pr.get("timelineItems") or {}).get("nodes") or []:
            return {"success": True, "changed": False, "reason": "draft_state_decided"}

        unwanted = {label.casefold() for label in skip_labels}
        if unwanted:
            names = {
                node["name"].casefold()
                for node in ((pr.get("labels") or {}).get("nodes") or [])
                if isinstance(node, dict) and isinstance(node.get("name"), str)
            }
            if names & unwanted:
                return {"success": True, "changed": False, "reason": "label"}

        node_id = pr.get("id")
        if not isinstance(node_id, str):
            return {"success": False, "error": f"Pull request has no node id: {repo_path}#{pr_number}"}

        # No transient retry: a network error can land after GitHub already undrafted the pull
        # request, and a repeat would then fight a reviewer who redrafted it in between.
        result = self._gh_graphql(
            self._MARK_PR_READY_MUTATION,
            {"pullRequestId": node_id},
            endpoint="/graphql:markPullRequestReadyForReview",
            retry_transient=False,
        )
        marked = ((result or {}).get("markPullRequestReadyForReview") or {}).get("pullRequest")
        if not marked:
            return {"success": False, "error": f"Failed to mark pull request ready: {repo_path}#{pr_number}"}
        return {"success": True, "changed": True}

    # Pull requests per aliased CI-rollup query. Each alias reads one PR and the check rollup of its
    # head commit, so a batch this size stays well inside GitHub's GraphQL node limit. A longer list
    # is split across several calls, and a failure in any of them raises without the batches that
    # already landed, so a caller that must keep those feeds this method one batch at a time.
    PR_CI_STATUS_BATCH_SIZE = 25

    def get_pull_request_ci_statuses(
        self, references: Iterable[PullRequestRef]
    ) -> dict[PullRequestRef, PullRequestCiStatus]:
        """The coarse CI rollup and the conflict state of many pull requests, keyed by reference.

        ``ci_status`` uses the same vocabulary as :meth:`get_pull_request_snapshot`'s ``ci_status``
        (``passing`` / ``failing`` / ``pending`` / ``none``). One GraphQL call covers up to
        ``PR_CI_STATUS_BATCH_SIZE`` pull requests, which is what makes this affordable for a list of
        pull requests rather than a single one.

        A pull request this installation cannot read is left out of the result instead of raising, so
        one unreachable repository still lets the rest of the batch resolve. Rate limits raise
        :class:`GitHubRateLimitError`, a denied egress budget raises ``GitHubEgressBudgetExhausted``,
        and other failures raise ``GitHubIntegrationError``. Callers own the back-off for all three.
        """
        unique = list(dict.fromkeys(references))
        statuses: dict[PullRequestRef, PullRequestCiStatus] = {}
        for start in range(0, len(unique), self.PR_CI_STATUS_BATCH_SIZE):
            batch = unique[start : start + self.PR_CI_STATUS_BATCH_SIZE]
            declarations = ", ".join(
                f"$owner{i}: String!, $repo{i}: String!, $number{i}: Int!" for i in range(len(batch))
            )
            selections = "\n".join(
                f"  pr{i}: repository(owner: $owner{i}, name: $repo{i}) {{"
                f" pullRequest(number: $number{i}) {{ mergeable commits(last: 1) {{ nodes {{ commit {{"
                f" statusCheckRollup {{ state }} }} }} }} }} }}"
                for i in range(len(batch))
            )
            variables: dict[str, Any] = {}
            for i, reference in enumerate(batch):
                variables[f"owner{i}"] = reference.owner
                variables[f"repo{i}"] = reference.repo
                variables[f"number{i}"] = reference.number

            data = self._gh_graphql(
                f"query({declarations}) {{\n{selections}\n}}",
                variables,
                endpoint="/graphql:pullRequestCiStatuses",
            )
            for i, reference in enumerate(batch):
                pull_request = ((data or {}).get(f"pr{i}") or {}).get("pullRequest")
                if not pull_request:
                    continue
                rollup_nodes = ((pull_request.get("commits") or {}).get("nodes")) or []
                rollup_state = None
                if rollup_nodes:
                    rollup_state = ((rollup_nodes[0].get("commit") or {}).get("statusCheckRollup") or {}).get("state")
                statuses[reference] = PullRequestCiStatus(
                    ci_status=self._map_ci_status(rollup_state),
                    has_conflict=self._map_mergeable(pull_request.get("mergeable")) is False,
                )
        return statuses

    _PR_BABYSIT_SNAPSHOT_QUERY = """
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          url state isDraft mergeable headRefOid headRefName reviewDecision
          author { login }
          reviewThreads(first: 100) {
            pageInfo { hasNextPage }
            nodes {
              id isResolved path
              comments(last: 1) {
                nodes { id url body author { login __typename } authorAssociation }
              }
            }
          }
          comments(last: 30) {
            nodes { id url body author { login __typename } authorAssociation }
          }
          reviews(last: 10) {
            nodes { id url body author { login __typename } authorAssociation }
          }
          commits(last: 1) {
            nodes {
              commit {
                statusCheckRollup {
                  state
                  contexts(first: 100) {
                    nodes {
                      __typename
                      ... on CheckRun {
                        name conclusion detailsUrl
                        checkSuite { workflowRun { workflow { name } } }
                      }
                      ... on StatusContext { context state targetUrl }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
    """

    # Every completed conclusion GitHub does not accept for merging. CANCELLED and STALE
    # leave a required check unsatisfied with no FAILURE beside it (a stopped run, or a
    # sibling cancelled by matrix fail-fast), so the loop must still name them.
    _FAILING_CHECK_RUN_CONCLUSIONS = frozenset(
        {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "CANCELLED", "STALE"}
    )
    _FAILING_STATUS_CONTEXT_STATES = frozenset({"FAILURE", "ERROR"})
    _FAILING_ROLLUP_STATES = frozenset({"FAILURE", "ERROR"})
    _ROLLUP_FAILING_CHECK_KEY = "ci-rollup-failing"

    @classmethod
    def _extract_failing_checks(cls, rollup: dict[str, Any] | None) -> list[dict[str, Any]]:
        failing: list[dict[str, Any]] = []
        for node in ((rollup or {}).get("contexts") or {}).get("nodes") or []:
            if not isinstance(node, dict):
                continue
            if node.get("__typename") == "CheckRun":
                if node.get("conclusion") not in cls._FAILING_CHECK_RUN_CONCLUSIONS:
                    continue
                workflow = (((node.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}).get("name")
                name = node.get("name") or "unnamed check"
                failing.append(
                    {"key": f"{workflow}/{name}" if workflow else name, "details_url": node.get("detailsUrl")}
                )
            elif node.get("__typename") == "StatusContext":
                if node.get("state") not in cls._FAILING_STATUS_CONTEXT_STATES:
                    continue
                failing.append({"key": node.get("context") or "unnamed status", "details_url": node.get("targetUrl")})
        return failing

    @staticmethod
    def _feedback_item(node: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": node.get("id"),
            "author": (node.get("author") or {}).get("login"),
            "author_association": node.get("authorAssociation"),
            "body": node.get("body") or "",
            "url": node.get("url"),
        }

    @staticmethod
    def _is_bot_author(node: dict[str, Any]) -> bool:
        # GraphQL drops the `[bot]` login suffix REST adds, and authorAssociation says
        # nothing about whether an author is automated.
        return ((node.get("author") or {}).get("__typename")) == "Bot"

    def get_pull_request_babysit_snapshot(self, pr_url: str) -> dict[str, Any]:
        """Fetch the per-item PR state the babysit loop dispatches on: every unresolved
        review thread with its latest comment, top-level comments and review bodies,
        each failing check with its details URL, and the merge-conflict state."""
        parsed = self.parse_pull_request_url(pr_url)
        if parsed is None:
            return {"success": False, "error": f"Invalid GitHub pull request URL: {pr_url}"}

        data = self._gh_graphql(
            self._PR_BABYSIT_SNAPSHOT_QUERY,
            {"owner": parsed.owner, "repo": parsed.repo, "number": parsed.number},
            endpoint="/graphql:pullRequestBabysitSnapshot",
        )
        pr = ((data or {}).get("repository") or {}).get("pullRequest")
        if not pr:
            return {"success": False, "error": f"Pull request not found: {pr_url}"}

        author_login = (pr.get("author") or {}).get("login")

        unresolved_threads: list[dict[str, Any]] = []
        for node in ((pr.get("reviewThreads") or {}).get("nodes")) or []:
            if not isinstance(node, dict) or node.get("isResolved") is not False:
                continue
            comment_nodes = ((node.get("comments") or {}).get("nodes")) or []
            item = self._feedback_item(comment_nodes[-1] if comment_nodes else {})
            unresolved_threads.append(
                {**item, "id": node.get("id"), "path": node.get("path"), "last_comment_id": item["id"] or ""}
            )

        feedback: list[dict[str, Any]] = []
        for connection in ("comments", "reviews"):
            for node in ((pr.get(connection) or {}).get("nodes")) or []:
                if not isinstance(node, dict):
                    continue
                item = self._feedback_item(node)
                if not (item["id"] and item["body"].strip() and item["author"] != author_login):
                    continue
                # A bot review is code feedback. A bot comment is merge-queue and CI chatter,
                # and waking on it makes the agent push the PR out of the queue (#96393).
                if connection == "comments" and self._is_bot_author(node):
                    continue
                feedback.append(item)

        rollup_nodes = ((pr.get("commits") or {}).get("nodes")) or []
        rollup = ((rollup_nodes[0] or {}).get("commit") or {}).get("statusCheckRollup") if rollup_nodes else None

        html_url = pr.get("url") or pr_url
        failing_checks = self._extract_failing_checks(rollup)
        if not failing_checks and (rollup or {}).get("state") in self._FAILING_ROLLUP_STATES:
            failing_checks.append({"key": self._ROLLUP_FAILING_CHECK_KEY, "details_url": f"{html_url}/checks"})
        mergeable = self._map_mergeable(pr.get("mergeable"))

        return {
            "success": True,
            "url": html_url,
            "state": self._map_pr_state(pr.get("state"), bool(pr.get("isDraft"))),
            "head_sha": pr.get("headRefOid") or "",
            "has_conflict": mergeable is False,
            "mergeable": mergeable is True,
            "ci_status": self._map_ci_status((rollup or {}).get("state")),
            "review_decision": pr.get("reviewDecision"),
            "review_threads_complete": ((pr.get("reviewThreads") or {}).get("pageInfo") or {}).get("hasNextPage")
            is False,
            "head_ref": pr.get("headRefName"),
            "author_login": author_login,
            "failing_checks": failing_checks,
            "unresolved_threads": unresolved_threads,
            "comments": feedback,
        }

    def list_repositories(
        self, *, page: int = 1, per_page: int = 100, priority: Priority | None = None
    ) -> tuple[list[dict], bool]:
        """List one page of installation repositories from the GitHub API.

        Uses GitHub's ``page`` and ``per_page`` query parameters
        (``per_page`` is clamped to 1–100, the API maximum). Returns
        ``(repositories, has_more)`` where *has_more* is true when the page is
        full, so another page may exist.
        """
        page = max(1, page)
        per_page = max(1, min(100, per_page))

        def extract_repos(body: dict) -> list[dict]:
            repositories = body.get("repositories")
            if not isinstance(repositories, list):
                logger.warning(
                    "GitHubIntegration: list_repositories invalid payload",
                    integration_id=self.integration.id,
                    payload_keys=sorted(body.keys()),
                )
                raise GitHubIntegrationError("GitHubIntegration: list_repositories invalid payload")
            return [
                {
                    "id": repo["id"],
                    "name": repo["name"],
                    "full_name": repo["full_name"],
                    **_github_repo_optional_fields(repo),
                }
                for repo in repositories
                if isinstance(repo, dict)
                and isinstance(repo.get("id"), int)
                and isinstance(repo.get("name"), str)
                and isinstance(repo.get("full_name"), str)
            ]

        response = self.api_request(
            "GET",
            f"/installation/repositories?page={page}&per_page={per_page}",
            endpoint="/installation/repositories",
            priority=priority,
        )
        try:
            body = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: list_repositories non-JSON response",
                integration_id=self.integration.id,
                status_code=response.status_code,
            )
            raise GitHubIntegrationError(
                "GitHubIntegration: list_repositories non-JSON response", status_code=response.status_code
            )
        if response.status_code == 200 and isinstance(body, dict):
            page_repos = extract_repos(body)
            has_more = len(page_repos) == per_page
            return page_repos, has_more
        logger.warning(
            "GitHubIntegration: failed to list repositories",
            integration_id=self.integration.id,
            status_code=response.status_code,
            error=body if isinstance(body, dict) else None,
        )
        raise GitHubIntegrationError("GitHubIntegration: failed to list repositories", status_code=response.status_code)

    def list_all_repositories(self, *, priority: Priority | None = None) -> list[dict]:
        """Fetch all accessible repositories, paginating through GitHub's API. ``priority`` overrides the client's lane."""
        all_repositories: list[dict] = []
        page = 1
        per_page = 100

        while True:
            repositories, has_more = self.list_repositories(page=page, per_page=per_page, priority=priority)
            all_repositories.extend(repositories)

            if not has_more or not repositories:
                return all_repositories

            page += 1

    def list_branches(self, repo: str, *, limit: int = 100, offset: int = 0) -> tuple[list[str], bool]:
        """List branches for a given repository via the GitHub API.

        Fetches only the GitHub pages needed to satisfy the requested
        ``[offset, offset+limit)`` window. Returns a tuple of
        ``(branch_names, has_more)`` where *has_more* indicates whether
        additional branches exist beyond the returned window.
        """
        GITHUB_PER_PAGE = 100

        def fetch(page: int) -> requests.Response:
            return self.api_request(
                "GET",
                f"/repos/{repo}/branches?per_page={GITHUB_PER_PAGE}&page={page}",
                endpoint="/repos/{owner}/{repo}/branches",
            )

        def extract_names(data: list) -> list[str]:
            return [
                branch["name"] for branch in data if isinstance(branch, dict) and isinstance(branch.get("name"), str)
            ]

        # Work out which GitHub pages cover the requested window.
        first_page = offset // GITHUB_PER_PAGE + 1
        skip = offset % GITHUB_PER_PAGE
        needed = skip + limit

        # Fetch the first required page.
        current_page = first_page
        try:
            response = fetch(current_page)
        except GitHubIntegrationError:
            logger.warning("GitHubIntegration: list_branches request failed", repo=repo, exc_info=True)
            return [], False

        if response.status_code != 200:
            logger.warning(
                "GitHubIntegration: failed to list branches",
                status_code=response.status_code,
                repo=repo,
            )
            return [], False

        try:
            body = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: list_branches non-JSON response",
                status_code=response.status_code,
            )
            return [], False

        if not isinstance(body, list):
            return [], False

        all_fetched = extract_names(body)
        has_next_page = 'rel="next"' in response.headers.get("Link", "")

        # Fetch subsequent pages until we have enough items.
        while len(all_fetched) < needed and has_next_page:
            current_page += 1
            try:
                response = fetch(current_page)
            except GitHubIntegrationError:
                break
            if response.status_code != 200:
                logger.warning(
                    "GitHubIntegration.list_branches pagination stopped",
                    status_code=response.status_code,
                    page=current_page,
                    repo=repo,
                )
                break
            try:
                body = response.json()
            except Exception:
                break
            if not isinstance(body, list):
                break
            all_fetched.extend(extract_names(body))
            has_next_page = 'rel="next"' in response.headers.get("Link", "")

        result = all_fetched[skip : skip + limit]
        has_more = has_next_page or (skip + limit < len(all_fetched))

        return result, has_more

    def list_all_branches(self, repo: str, *, before_page: Callable[[], None] | None = None) -> list[str]:
        """Fetch all branches for a repository, paginating through GitHub's API.

        A large repository takes hundreds of pages. ``before_page`` runs before each one, so a
        background refresh can wait for room in the installation's budget and keep its lock alive.
        """
        all_branches: list[str] = []
        offset = 0
        page_size = 100

        while True:
            if before_page is not None:
                before_page()
            branches, has_more = self.list_branches(repo, limit=page_size, offset=offset)
            all_branches.extend(branches)

            if not has_more or not branches:
                return all_branches

            offset += len(branches)

    def get_top_starred_repository(self) -> str | None:
        """Get the repository with the most stars from the GitHub integration.

        Returns the full repository name in format 'org/repo', or None if no repos available.
        """
        try:
            response = self.api_request(
                "GET", "/installation/repositories?page=1&per_page=100", endpoint="/installation/repositories"
            )
        except GitHubIntegrationError:
            logger.warning("GitHubIntegration: get_top_starred_repository request failed", exc_info=True)
            return None

        try:
            body = response.json()
        except Exception:
            logger.warning(
                "GitHubIntegration: get_top_starred_repository non-JSON response",
                status_code=response.status_code,
            )
            return None

        repositories = body.get("repositories")
        if response.status_code != 200 or not isinstance(repositories, list) or not repositories:
            return None

        top_repo = max(repositories, key=lambda r: r.get("stargazers_count", 0) if isinstance(r, dict) else 0)
        if not isinstance(top_repo, dict):
            return None

        full_name = top_repo.get("full_name")
        if isinstance(full_name, str):
            return full_name.lower()

        return None

    def get_default_branch(self, repository: str) -> str:
        """Get the default branch for a repository."""
        repo_path = repository if "/" in repository else f"{self.organization()}/{repository}"
        cache_key = f"github_integration:default_branch:{self._installation_cache_scope()}:{repo_path}"

        cached = cache.get(cache_key)
        if isinstance(cached, str):
            return cached

        response = self.api_request("GET", f"/repos/{repo_path}", endpoint="/repos/{owner}/{repo}")

        if response.status_code == 200:
            repo_data = response.json()
            default_branch = repo_data.get("default_branch", "main")
            cache.set(cache_key, default_branch, timeout=60 * 60 * 24)
            return default_branch
        else:
            raise Exception(f"Failed to get default branch: HTTP {response.status_code}")

    # --- Cached repository operations ---

    def _repository_cache(self) -> RepositoryCache:
        """The repository list stored for the row. This base reads the `UserIntegration` row.

        `GitHubIntegration` reads the team row through the integrations SDK.
        """
        return RepositoryCache(
            repositories=self.integration.repository_cache,
            updated_at=self.integration.repository_cache_updated_at,
        )

    def _store_repository_cache(self, repositories: list[dict] | None, updated_at: datetime) -> None:
        """Store a repository list fetch. `repositories=None` keeps the stored list."""
        update_fields = ["repository_cache_updated_at"]
        if repositories is not None:
            self.integration.repository_cache = repositories
            update_fields.insert(0, "repository_cache")
        self.integration.repository_cache_updated_at = updated_at
        self.integration.save(update_fields=update_fields)

    def _get_stored_repository_list(self) -> list[dict] | None:
        """Repositories persisted on the integration row."""
        cached = self._repository_cache().repositories
        if not isinstance(cached, list):
            return None
        return [
            {
                "id": repo["id"],
                "name": repo["name"],
                "full_name": repo["full_name"],
                **_github_repo_optional_fields(repo),
            }
            for repo in cached
            if isinstance(repo, dict)
            and isinstance(repo.get("id"), int)
            and isinstance(repo.get("name"), str)
            and isinstance(repo.get("full_name"), str)
        ]

    def repository_cache_confirmed_empty(self) -> bool:
        """True when a fetched repository list holds no repository."""
        cache = self._repository_cache()
        return cache.updated_at is not None and cache.repositories == []

    def repository_cache_is_stale(self) -> bool:
        updated_at = self._repository_cache().updated_at
        if updated_at is None:
            return True
        return (timezone.now() - updated_at).total_seconds() >= GITHUB_REPOSITORY_CACHE_TTL_SECONDS

    def sync_repository_cache(
        self, min_refresh_interval_seconds: int | None = None, *, priority: Priority | None = None
    ) -> list[dict]:
        cached_repositories = self._get_stored_repository_list()
        updated_at = self._repository_cache().updated_at
        if (
            min_refresh_interval_seconds is not None
            and cached_repositories is not None
            and updated_at is not None
            and (timezone.now() - updated_at).total_seconds() < min_refresh_interval_seconds
        ):
            return cached_repositories

        repositories = self.list_all_repositories(priority=priority)
        self._store_repository_cache(repositories if repositories != cached_repositories else None, timezone.now())
        return repositories

    def _filter_cached_repositories(self, repositories: list[dict], search: str) -> list[dict]:
        search_query = search.strip().casefold()
        if not search_query:
            return repositories
        return [
            repository for repository in repositories if search_query in str(repository.get("full_name", "")).casefold()
        ]

    def list_cached_repositories(
        self, *, search: str = "", limit: int = 100, offset: int = 0
    ) -> tuple[list[dict], bool]:
        cached_repositories = self._get_stored_repository_list()
        has_cached_snapshot = self._repository_cache().updated_at is not None
        should_refresh = cached_repositories is None or self.repository_cache_is_stale()
        self._record_github_cache_access("repositories", "miss" if should_refresh else "hit", "__all__")

        if should_refresh:
            try:
                cached_repositories = self.sync_repository_cache()
            except ReauthorizationRequired:
                raise
            except Exception:
                logger.warning(
                    "GitHubIntegration: failed to refresh repository cache",
                    integration_id=self.integration.id,
                    exc_info=True,
                )
                if not has_cached_snapshot:
                    raise

        if cached_repositories is None:
            cached_repositories = []

        filtered = self._filter_cached_repositories(cached_repositories, search)
        result = filtered[offset : offset + limit]
        has_more = offset + limit < len(filtered)
        return result, has_more

    def count_cached_repositories(self, *, search: str = "") -> int:
        """Size of the filtered set ``list_cached_repositories`` pages over. Call it right after
        ``list_cached_repositories`` on the same instance so it reads the just-synced in-memory
        cache rather than triggering a second sync."""
        cached_repositories = self._get_stored_repository_list() or []
        return len(self._filter_cached_repositories(cached_repositories, search))

    def list_all_cached_repositories(self, max_repos: int | None = None, *, allow_refresh: bool = True) -> list[dict]:
        cached_repositories = self._get_stored_repository_list()
        has_cached_snapshot = self._repository_cache().updated_at is not None
        # `allow_refresh=False` keeps this a pure cache read — no live GitHub sync, no token refresh,
        # no DB write — for callers on a latency-sensitive path that accept a stale snapshot.
        should_refresh = allow_refresh and (cached_repositories is None or self.repository_cache_is_stale())
        self._record_github_cache_access("repositories", "miss" if should_refresh else "hit", "__all__")

        if should_refresh:
            try:
                cached_repositories = self.sync_repository_cache()
            except Exception:
                logger.warning(
                    "GitHubIntegration: failed to refresh repository cache",
                    integration_id=self.integration.id,
                    exc_info=True,
                )
                if not has_cached_snapshot:
                    raise

        if cached_repositories is None:
            cached_repositories = []

        if max_repos is not None:
            return cached_repositories[:max_repos]
        return cached_repositories

    # --- Cached branch operations ---

    def _get_branch_cache_key(self, repo: str) -> str:
        return f"github_integration:branches:{self._installation_cache_scope()}:{repo.lower()}"

    def _get_branch_cache(self, repo: str) -> dict[str, Any] | None:
        cached = cache.get(self._get_branch_cache_key(repo))
        if not isinstance(cached, dict):
            return None

        branches = cached.get("branches")
        default_branch = cached.get("default_branch")
        updated_at = cached.get("updated_at")
        if not isinstance(branches, list) or not all(isinstance(branch, str) for branch in branches):
            return None
        if default_branch is not None and not isinstance(default_branch, str):
            return None
        if not isinstance(updated_at, (int, float)):
            return None

        return {
            "branches": branches,
            "default_branch": default_branch,
            "updated_at": updated_at,
        }

    def branch_cache_is_stale(self, repo: str) -> bool:
        cached = self._get_branch_cache(repo)
        if cached is None:
            return True
        return time.time() - float(cached["updated_at"]) >= GITHUB_BRANCH_CACHE_TTL_SECONDS

    def _wait_for_budget(self) -> None:
        installation_id = self.github_installation_id
        if not installation_id:
            return
        pace = github_installation_pace_seconds(installation_id, priority=self.priority)
        if pace > 0:
            time.sleep(min(pace, GITHUB_BRANCH_REFRESH_MAX_WAIT_SECONDS))

    def sync_branch_cache(
        self, repo: str, *, before_page: Callable[[], None] | None = None
    ) -> tuple[list[str], str | None]:
        branches = self.list_all_branches(repo, before_page=before_page)
        cached = self._get_branch_cache(repo)
        cached_default_branch = None if cached is None else cast(str | None, cached.get("default_branch"))

        default_branch: str | None
        try:
            default_branch = self.get_default_branch(repo)
        except Exception:
            logger.warning(
                "GitHubIntegration: failed to refresh default branch",
                integration_id=self.integration.id,
                repo=repo,
                exc_info=True,
            )
            default_branch = cached_default_branch if cached_default_branch in branches else None

        if default_branch and default_branch in branches:
            branches = [branch for branch in branches if branch != default_branch]
            branches.insert(0, default_branch)

        cache.set(
            self._get_branch_cache_key(repo),
            {
                "branches": branches,
                "default_branch": default_branch,
                "updated_at": time.time(),
            },
            timeout=GITHUB_BRANCH_CACHE_TIMEOUT_SECONDS,
        )

        return branches, default_branch

    def _branch_refresh_lock_key(self, repo: str) -> str:
        return f"{self._get_branch_cache_key(repo)}:refreshing"

    def _schedule_branch_cache_refresh(self, repo: str) -> None:
        lock_token = uuid.uuid4().hex
        try:
            acquired = get_redis_client().set(
                self._branch_refresh_lock_key(repo), lock_token, nx=True, ex=GITHUB_BRANCH_REFRESH_LOCK_SECONDS
            )
        except Exception:
            # The person still gets the cached list; the next picker view tries the refresh again.
            logger.warning(
                "GitHubIntegration: failed to take the branch refresh lock",
                integration_id=self.integration.id,
                repo=repo,
                exc_info=True,
            )
            return
        if not acquired:
            return
        # The tasks module imports the integration models, so a module-level import is circular.
        from posthog.tasks.integrations import refresh_github_branch_cache  # noqa: PLC0415

        try:
            refresh_github_branch_cache.delay(
                str(self.integration.id),
                repo,
                self.is_user_integration,
                lock_token,
                None if self.is_user_integration else self.integration.team_id,
            )
        except Exception:
            self.release_branch_refresh_lock(repo, lock_token)
            logger.warning(
                "GitHubIntegration: failed to schedule branch cache refresh",
                integration_id=self.integration.id,
                repo=repo,
                exc_info=True,
            )

    def release_branch_refresh_lock(self, repo: str, lock_token: str) -> None:
        # Only the owner releases, and atomically, so a refresh cannot free a newer refresh's lock.
        get_redis_client().eval(_RELEASE_OWNED_LOCK_SCRIPT, 1, self._branch_refresh_lock_key(repo), lock_token)

    def refresh_branch_cache(self, repo: str, lock_token: str) -> None:
        """List the branches at the budget's pace and store them, for the background refresh."""
        lock_key = self._branch_refresh_lock_key(repo)

        def before_page() -> None:
            self._wait_for_budget()
            # A paced refresh of a large repository can outlast the lock, so each page renews it.
            get_redis_client().eval(
                _RENEW_OWNED_LOCK_SCRIPT, 1, lock_key, lock_token, str(GITHUB_BRANCH_REFRESH_LOCK_SECONDS)
            )

        self.sync_branch_cache(repo, before_page=before_page)

    def list_cached_branches(
        self, repo: str, *, search: str = "", limit: int = 100, offset: int = 0
    ) -> tuple[list[str], str | None, bool]:
        cached = self._get_branch_cache(repo)
        should_refresh = cached is None or self.branch_cache_is_stale(repo)
        self._record_github_cache_access("branches", "miss" if should_refresh else "hit", repo)

        if cached is None:
            try:
                branches, default_branch = self.sync_branch_cache(repo)
            except Exception:
                logger.warning(
                    "GitHubIntegration: failed to refresh branch cache",
                    integration_id=self.integration.id,
                    repo=repo,
                    exc_info=True,
                )
                raise
            cached = {
                "branches": branches,
                "default_branch": default_branch,
            }
        elif should_refresh:
            # A large repository takes hundreds of pages to list. The person gets the cached list now,
            # and a background task refreshes it.
            self._schedule_branch_cache_refresh(repo)

        branches = cast(list[str], cached["branches"])
        default_branch = cast(str | None, cached.get("default_branch"))

        normalized_search = search.strip().casefold()
        filtered_branches = (
            [branch for branch in branches if normalized_search in branch.casefold()] if normalized_search else branches
        )

        result = filtered_branches[offset : offset + limit]
        has_more = offset + limit < len(filtered_branches)
        return result, default_branch, has_more

    def get_access_token(self) -> str:
        """Return a valid installation access token, refreshing it past the half-life threshold."""
        if self.access_token_expired():
            try:
                self.refresh_access_token()
            except Exception:
                # The refresh threshold is the token's half-life, so the stored token is typically
                # still valid — use it rather than failing the request on a transient App-endpoint
                # error; a genuinely dead token gets the 401 refresh-retry as the backstop.
                logger.warning("GitHubIntegration: proactive token refresh failed, using stored token", exc_info=True)
        token = (self.integration.sensitive_config or {}).get("access_token")
        if not token:
            raise GitHubIntegrationError("Access token unavailable after refresh")
        return token

    def api_request(
        self,
        method: str,
        path: str,
        *,
        endpoint: str | None = None,
        params: dict[str, str | int] | None = None,
        json_body: Mapping[str, object] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10,
        retry_transient: bool | None = None,
        priority: Priority | None = None,
        stream: bool = False,
        deadline: float | None = None,
    ) -> requests.Response:
        """Authenticated request to the GitHub API path ``path``, returning the raw response.

        Owns the shared token lifecycle — proactive refresh, one refresh-retry on 401, and one retry
        on a transient network error or 5xx where a repeat is safe (``retry_transient`` defaults to
        GET only; read-only POSTs like GraphQL opt in). Raises :class:`GitHubRateLimitError` when
        GitHub rate-limits the call; every other response is returned as-is for the caller's
        status-driven handling. ``_gh_api_get`` layers JSON parsing and non-2xx raising on top for
        callers that want dict-or-raise semantics.

        ``endpoint`` is the normalized label for egress telemetry; leave it ``None`` to let the
        recorder template the raw URL. Attribution uses ``self.source``; the limiter lane defaults
        to ``self.priority`` — on a sheddable lane (NORMAL/BATCH) a denied call raises
        ``GitHubEgressBudgetExhausted`` instead of being sent, and the caller owns the deferral.

        ``deadline`` is a ``time.monotonic()`` value. Each attempt gets the time left as its timeout, at most
        ``timeout``, and no attempt starts after it, so a retry cannot keep a waiting person past it.
        """
        if not path.startswith("/"):
            raise ValueError(f"api_request path must start with '/', got {path!r}")
        transient_status_codes = {502, 503, 504}
        if retry_transient is None:
            retry_transient = method.upper() == "GET"
        # Proactively refresh expiring tokens (failure here is non-fatal — the loop retries on 401).
        try:
            if self.access_token_expired():
                self.refresh_access_token()
        except Exception:
            logger.warning("GitHubIntegration: token refresh pre-check failed", exc_info=True)

        for attempt in range(2):
            # Outside the try: a failing token refresh must fail fast, not be retried as a
            # transient network error.
            token = self.get_access_token()
            attempt_timeout = timeout
            if deadline is not None:
                attempt_timeout = min(timeout, deadline - monotonic())
                if attempt_timeout <= 0:
                    raise GitHubIntegrationError(f"GitHubIntegration: api_request ran out of time on {path}")
            try:
                response = github_request(
                    method,
                    path,
                    source=self.source,
                    # Token last: a caller-supplied Authorization must not bypass the managed lifecycle.
                    headers={**(headers or {}), "Authorization": f"Bearer {token}"},
                    installation_id=self.github_installation_id,
                    priority=priority if priority is not None else self.priority,
                    endpoint=endpoint,
                    params=params,
                    json=json_body,
                    timeout=attempt_timeout,
                    stream=stream,
                )
            except requests.RequestException as exc:
                if retry_transient and attempt == 0:
                    logger.info(
                        "GitHubIntegration: api_request retrying network error",
                        path=path,
                        exc_info=True,
                    )
                    continue
                raise GitHubIntegrationError(f"GitHubIntegration: api_request network error on {path}") from exc
            # Successful installation-token responses are the only trusted source of the tier the
            # limiter budgets to; the store filters non-2xx/non-core itself.
            remember_observed_core_limit(self.github_installation_id, response)
            # Auth failure → refresh token and retry once (safe for any method: 401 means nothing ran).
            if response.status_code == 401 and attempt == 0:
                try:
                    self.refresh_access_token()
                except Exception as exc:
                    raise GitHubIntegrationError(
                        f"GitHubIntegration: token refresh after 401 failed on {path}"
                    ) from exc
                continue
            # Rate limit → bubble up with retry hints (no in-method retry; the caller owns backoff).
            raise_if_github_rate_limited(response)
            if retry_transient and response.status_code in transient_status_codes and attempt == 0:
                logger.info(
                    "GitHubIntegration: api_request retrying transient error",
                    path=path,
                    status_code=response.status_code,
                )
                continue
            return response
        raise GitHubIntegrationError(f"GitHubIntegration: api_request exhausted retries on {path}")

    def _gh_api_get(self, path: str, *, endpoint: str, timeout: int = 10, priority: Priority | None = None) -> dict:
        """Authenticated GET to the GitHub API path ``path``, returning parsed JSON.

        Dict-or-raise sugar over :meth:`api_request`: any non-2xx (or non-dict body) becomes a
        :class:`GitHubIntegrationError`; rate limits propagate as :class:`GitHubRateLimitError`.
        ``priority`` overrides the client's lane for this call, as on :meth:`api_request`."""
        response = self.api_request("GET", path, endpoint=endpoint, timeout=timeout, priority=priority)
        if response.status_code < 200 or response.status_code >= 300:
            logger.warning(
                "GitHubIntegration: _gh_api_get non-2xx response",
                path=path,
                status_code=response.status_code,
            )
            raise GitHubIntegrationError(
                f"GitHubIntegration: _gh_api_get failed on {path}",
                status_code=response.status_code,
            )
        try:
            body = response.json()
        except Exception as exc:
            raise GitHubIntegrationError(
                f"GitHubIntegration: _gh_api_get non-JSON response on {path}",
                status_code=response.status_code,
            ) from exc
        if not isinstance(body, dict):
            raise GitHubIntegrationError(
                f"GitHubIntegration: _gh_api_get unexpected payload on {path}",
                status_code=response.status_code,
            )
        return body

    @database_sync_to_async_pool
    def list_all_cached_repositories_async(self, max_repos: int | None = None) -> list[dict]:
        return self.list_all_cached_repositories(max_repos=max_repos)
