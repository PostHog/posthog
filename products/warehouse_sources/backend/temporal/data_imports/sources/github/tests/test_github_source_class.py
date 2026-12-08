import json
import datetime
from types import SimpleNamespace

import pytest
from unittest import mock

import requests

from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import GitHubIntegrationError

from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccountListingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.testing import (
    ScriptedResponse,
    SourceDriver,
    scripted_network,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.github import (
    GithubAuthMethodConfig,
    GithubSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.github.naming import (
    resolve_schema_repo_endpoint,
    split_schema_name,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.github.settings import (
    ENDPOINT_REQUIRED_PERMISSION,
    ENDPOINTS,
    GITHUB_ENDPOINTS,
    GRANT_NAMES,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.github.source import GithubSource

_GITHUB_INTEGRATION_PATH = (
    "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GitHubIntegration"
)


def _token_refresh_error(status_code: int, body: str) -> str:
    response = requests.Response()
    response.status_code = status_code
    response._content = body.encode()

    class _Integration(GitHubIntegrationBase):
        integration = SimpleNamespace(id=1, integration_id="123", config={})

        @classmethod
        def client_request(cls, endpoint, method="GET", timeout=10, json_body=None):
            return response

        def _on_token_refresh_failed(self, _response):
            pass

    with pytest.raises(GitHubIntegrationError) as exc_info:
        _Integration().refresh_access_token()
    return str(exc_info.value)


def _pat_config(repository: str | None = None, repositories: list[str] | None = None) -> GithubSourceConfig:
    return GithubSourceConfig(
        auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
        repository=repository,
        repositories=repositories,
    )


class TestGithubSource:
    def setup_method(self):
        self.source = GithubSource()
        self.team_id = 123

    @mock.patch(_GITHUB_INTEGRATION_PATH)
    @mock.patch.object(GithubSource, "get_oauth_integration")
    def test_get_oauth_accounts_maps_repositories(self, mock_get_oauth, mock_github_integration):
        mock_get_oauth.return_value = mock.MagicMock()
        mock_github_integration.return_value.list_cached_repositories.return_value = (
            [{"full_name": "PostHog/posthog"}, {"full_name": "PostHog/code"}],
            False,
        )

        accounts = self.source.get_oauth_accounts(1, self.team_id)

        assert [a.value for a in accounts] == ["PostHog/posthog", "PostHog/code"]
        assert [a.display_name for a in accounts] == ["PostHog/posthog", "PostHog/code"]
        mock_get_oauth.assert_called_once_with(1, self.team_id)

    @mock.patch(_GITHUB_INTEGRATION_PATH)
    @mock.patch.object(GithubSource, "get_oauth_integration")
    def test_get_oauth_accounts_pushes_search_down(self, mock_get_oauth, mock_github_integration):
        mock_get_oauth.return_value = mock.MagicMock()
        list_repos = mock_github_integration.return_value.list_cached_repositories
        list_repos.return_value = ([], False)

        self.source.get_oauth_accounts(1, self.team_id, search="posthog")

        list_repos.assert_called_once_with(search="posthog", limit=100, offset=0)

    @mock.patch(_GITHUB_INTEGRATION_PATH)
    @mock.patch.object(GithubSource, "get_oauth_integration")
    def test_get_oauth_accounts_skips_repos_without_full_name(self, mock_get_oauth, mock_github_integration):
        mock_get_oauth.return_value = mock.MagicMock()
        mock_github_integration.return_value.list_cached_repositories.return_value = (
            [{"full_name": "PostHog/posthog"}, {"full_name": ""}, {"id": 1}],
            False,
        )

        accounts = self.source.get_oauth_accounts(1, self.team_id)

        assert [a.value for a in accounts] == ["PostHog/posthog"]

    @mock.patch.object(GithubSource, "get_oauth_integration")
    def test_get_oauth_accounts_missing_integration_raises(self, mock_get_oauth):
        mock_get_oauth.side_effect = ValueError("Integration not found")

        with pytest.raises(IntegrationAccountListingError):
            self.source.get_oauth_accounts(999, self.team_id)

    @mock.patch(_GITHUB_INTEGRATION_PATH)
    @mock.patch.object(GithubSource, "get_oauth_integration")
    def test_get_oauth_accounts_maps_github_listing_failure(self, mock_get_oauth, mock_github_integration):
        mock_get_oauth.return_value = mock.MagicMock()
        mock_github_integration.return_value.list_cached_repositories.side_effect = GitHubIntegrationError(
            "GitHubIntegration: list_repositories non-JSON response"
        )

        with pytest.raises(IntegrationAccountListingError):
            self.source.get_oauth_accounts(1, self.team_id)

    @pytest.mark.parametrize(
        "expected_key",
        [
            "401 Client Error",
            "403 Client Error",
            "404 Client Error",
            "Bad credentials",
            "Missing GitHub integration ID",
            "Missing personal access token",
            "GitHub access token not found",
            "Integration not found",
            "Missing integration ID",
            "This installation has been suspended",
            # A sunset API version pinned in X-GitHub-Api-Version returns 410 Gone permanently, so it
            # must disable the schema rather than retry forever.
            "410 Client Error",
        ],
    )
    def test_non_retryable_errors(self, expected_key):
        assert expected_key in self.source.get_non_retryable_errors()

    def test_deprecated_api_version_metadata(self):
        # The generic registry test only checks deprecated ⊆ supported and default ∉ deprecated; this
        # locks GitHub's specific deprecation — 2022-11-28 sunset on 2028-03-10, 2026-03-10 current —
        # which drives the in-product warning and the source-level repin migration.
        deprecation = self.source.get_version_deprecation("2022-11-28")
        assert deprecation is not None
        assert deprecation.sunset_at == datetime.date(2028, 3, 10)
        assert self.source.get_version_deprecation("2026-03-10") is None

    def test_rate_limit_error_is_retryable_not_non_retryable(self):
        # A GitHubRateLimitError that exhausts _fetch_page's tenacity retry must stay retryable
        # so it never gets classified as a permanent failure that disables the source.
        observed_error = "GitHub API rate limit exceeded (resets at 1786360951)"
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert not any(key in observed_error for key in non_retryable_errors)
        retryable_errors = self.source.get_retryable_errors()
        assert error_message_matches(observed_error, retryable_errors)

    def test_graphql_rate_limit_error_is_retryable_not_non_retryable(self):
        # GraphQL's own primary rate limit (_raise_if_graphql_rate_limited) raises the same
        # GitHubRateLimitError type as the REST limit above, but with different wording, so it
        # needs its own entry to avoid falling through to the generic exception path.
        observed_error = "Github GraphQL rate limit exceeded (resets at 1786360951)"
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert not any(key in observed_error for key in non_retryable_errors)
        retryable_errors = self.source.get_retryable_errors()
        assert error_message_matches(observed_error, retryable_errors)

    def test_egress_budget_exhausted_is_retryable_not_non_retryable(self):
        # Our own limiter shedding a deferrable call is the twin of GitHub's rate limit above, and
        # must be classified the same way: tracking it as an exception put a self-inflicted,
        # self-healing condition at the top of the pipeline-error groups.
        observed_error = "GitHub egress budget exhausted for installation 99844466; deferring"
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert not any(key in observed_error for key in non_retryable_errors)
        retryable_errors = self.source.get_retryable_errors()
        assert error_message_matches(observed_error, retryable_errors)

    def test_transient_5xx_error_is_retryable_not_non_retryable(self):
        # A GithubRetryableError (any transient upstream 5xx) that exhausts _fetch_page's tenacity
        # retry must stay retryable, so a GitHub-side outage doesn't disable the source.
        observed_error = "Github API error (retryable): status=503, url=https://api.github.com/repos/o/r/issues"
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert not any(key in observed_error for key in non_retryable_errors)
        retryable_errors = self.source.get_retryable_errors()
        assert error_message_matches(observed_error, retryable_errors)

    @pytest.mark.parametrize(
        "observed_error",
        [
            # A TLS session cut at the socket while minting the installation access token.
            "HTTPSConnectionPool(host='api.github.com', port=443): Max retries exceeded with url: "
            "/app/installations/123/access_tokens (Caused by SSLError(SSLEOFError(8, "
            "'[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1032)')))",
            # A read timeout on the same call.
            "HTTPSConnectionPool(host='api.github.com', port=443): Read timed out. (read timeout=10)",
            # A dropped proxy connection on the same call.
            "HTTPSConnectionPool(host='api.github.com', port=443): Max retries exceeded with url: "
            "/app/installations/123/access_tokens (Caused by ProxyError('Unable to connect to proxy', "
            "RemoteDisconnected('Remote end closed connection without response')))",
            # An empty/non-JSON body on the same call, e.g. a GitHub-side error page or a truncated
            # response rather than the expected token payload.
            "Non-JSON response when refreshing installation token: ",
        ],
    )
    def test_token_mint_transport_error_is_retryable_not_non_retryable(self, observed_error):
        # Neither has an in-process retry (client_request has none, unlike _fetch_page's tenacity
        # retry). Must stay retryable so a dropped connection or a slow response to GitHub doesn't
        # disable the source.
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert not any(key in observed_error for key in non_retryable_errors)
        retryable_errors = self.source.get_retryable_errors()
        assert error_message_matches(observed_error, retryable_errors)

    @pytest.mark.parametrize(
        "status_code,body,retryable",
        [
            # GitHub sends its 5xx error body pretty-printed, so only the status wording can match it.
            (500, json.dumps({"message": "Server Error"}, indent=2), True),
            (502, json.dumps({"message": "Server Error"}), True),
            (503, "", True),
            (404, json.dumps({"message": "Not Found", "status": "404"}, separators=(",", ":")), False),
            (403, json.dumps({"message": "This installation has been suspended"}), False),
        ],
    )
    def test_token_refresh_failure_is_classified_by_status(self, status_code, body, retryable):
        error = _token_refresh_error(status_code, body)
        assert error_message_matches(error, self.source.get_retryable_errors()) == retryable
        assert error_message_matches(error, self.source.get_non_retryable_errors()) != retryable

    @pytest.mark.parametrize(
        "raised_message,expected_key",
        [
            (
                'GitHub can\'t read this table: Resource not accessible by integration. Grant "Deployments: read" on a fine-grained token or app installation, or repo_deployment on a classic token, then sync again.',
                "Resource not accessible by integration",
            ),
            # GitHub phrases some denials per endpoint, so no enumerated key can match them; the
            # message prefix has to, or the job retries the denial forever instead of disabling
            # the schema.
            (
                "GitHub can't read this table: Must have push access to view repository collaborators. Add the missing permission to your GitHub connection, or connect with a personal access token from an account that has the access GitHub names, then sync again.",
                "GitHub can't read this table",
            ),
            (
                "GitHub denied access: Resource protected by organization SAML enforcement. You must grant your OAuth token access to this organization. (url=https://api.github.com/repos/o/r/issues)",
                "SAML enforcement",
            ),
            (
                "GitHub can't read this table: Must have admin rights to Repository.",
                "Must have admin rights",
            ),
            (
                "GitHub can't read this table: Must have push access to repository.",
                "Must have push access to repository",
            ),
            ("GitHub repository is not accessible: owner/repo", "GitHub repository is not accessible"),
        ],
    )
    def test_sync_failures_pick_the_specific_friendly_error(self, raised_message, expected_key):
        # The job picks the first matching key, so a specific cause must be declared ahead of the
        # generic fallback or every denial reads as the vague one.
        errors = self.source.get_non_retryable_errors()
        matched = next(key for key in errors if error_message_matches(raised_message, [key]))
        assert matched == expected_key

    @pytest.mark.parametrize(
        "key",
        [
            "Resource not accessible by integration",
            "Resource not accessible by personal access token",
            "GitHub can't read this table",
        ],
    )
    def test_grant_denials_keep_the_message_that_names_the_grant(self, key):
        # latest_error is the only error field the schema serializer exposes, and the job overwrites
        # it with the curated copy whenever that copy is not None. Curated copy here would replace
        # the one sentence that names the grant to add with a vaguer one, which is the whole point
        # of naming it.
        assert self.source.get_non_retryable_errors()[key] is None

    def test_required_permissions_reference_real_endpoints_and_grants(self):
        # ENDPOINT_REQUIRED_PERMISSION sits ~700 lines from the endpoint definitions it keys on, so
        # a typo or a renamed endpoint would silently drop the grant from the failure message and
        # from the picker, with nothing else failing.
        assert set(ENDPOINT_REQUIRED_PERMISSION) <= set(GITHUB_ENDPOINTS)
        assert set(ENDPOINT_REQUIRED_PERMISSION.values()) <= set(GRANT_NAMES)

    def test_suspended_installation_token_refresh_is_non_retryable(self):
        # The raw GitHubIntegrationError raised by refresh_access_token on a suspended installation.
        error_message = (
            'Failed to refresh installation token: {"message":"This installation has been suspended",'
            '"documentation_url":"https://docs.github.com/rest/reference/apps#create-an-installation-access-token-for-an-app",'
            '"status":"403"}'
        )
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert "This installation has been suspended" in non_retryable_errors
        assert "This installation has been suspended" in error_message

    @pytest.mark.parametrize(
        "selection,github_integration_id,personal_access_token,expected_error",
        [
            # OAuth selected but no account connected (or integration deleted) — the message
            # raised here must match a get_non_retryable_errors key so the schema stops retrying.
            ("oauth", None, "", "Missing GitHub integration ID"),
            ("pat", None, "", "Missing personal access token"),
        ],
    )
    def test_get_access_token_error_is_non_retryable(
        self, selection, github_integration_id, personal_access_token, expected_error
    ):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(
                github_integration_id=github_integration_id,
                selection=selection,
                personal_access_token=personal_access_token,
            ),
            repository="owner/repo",
        )

        with pytest.raises(ValueError, match=expected_error):
            self.source._get_access_token(config, self.team_id)

        assert expected_error in self.source.get_non_retryable_errors()

    def test_endpoint_permissions_surface_credential_errors_per_table(self):
        # The schema-picker caller swallows exceptions from get_endpoint_permissions and falls back
        # to "all reachable", so a raising token fetch must be mapped to a per-table reason here or
        # a broken integration shows the org tables as available and fails only at sync time.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="oauth", personal_access_token=""),
            repository="acme/widgets",
        )

        result = self.source.get_endpoint_permissions(config, self.team_id, ["teams", "team_members", "issues"])

        assert result["issues"] is None
        assert result["teams"] == "No GitHub account is connected. Connect a GitHub account and try again."
        assert result["team_members"] == result["teams"]

    @pytest.mark.parametrize(
        "endpoint,is_blocked",
        [
            # An installation can only hold permissions the App requests, so a table whose grant is
            # absent from the held set can never sync on this connection. Offering it just defers
            # the failure to the first sync.
            ("traffic_views", True),
            ("runners", True),
            ("deployments", True),
            ("code_scanning_alerts", True),
            # The org tables short-circuit on the held set too, with their existing org reason.
            ("teams", True),
            ("issues", False),
            # No required grant beyond the baseline every connection is validated for.
            ("tags", False),
        ],
    )
    def test_tables_the_installation_cannot_read_are_marked_unavailable(self, endpoint, is_blocked):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=7, selection="oauth", personal_access_token=""),
            repository="acme/widgets",
        )
        integration = mock.Mock()
        integration.config = {"permissions": {"metadata": "read", "contents": "read", "issues": "read"}}

        with mock.patch.object(self.source, "get_oauth_integration", return_value=integration):
            result = self.source.get_endpoint_permissions(config, self.team_id, [endpoint])

        reason = result[endpoint]
        if is_blocked:
            assert reason is not None
            assert "personal access token" in reason
        else:
            assert reason is None

    def test_pat_connections_are_not_blocked_by_permission_data(self):
        # Token grants aren't introspectable, so a token connection must fail open here: a denial
        # surfaces at sync time instead, where the error names the grant.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
            repository="acme/widgets",
        )

        result = self.source.get_endpoint_permissions(config, self.team_id, ["traffic_views", "deployments"])

        assert result == {"traffic_views": None, "deployments": None}

    def test_unknown_permissions_fail_open(self):
        # Rows connected before permissions were persisted have no stored set until the hourly
        # token-refresh sweep backfills it. Blocking every gated table on missing data would hide
        # tables the installation can actually read, so the picker shows them and sync-time errors
        # carry the grant.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=7, selection="oauth", personal_access_token=""),
            repository="acme/widgets",
        )
        integration = mock.Mock()
        integration.config = {}

        with mock.patch.object(self.source, "get_oauth_integration", return_value=integration):
            result = self.source.get_endpoint_permissions(config, self.team_id, ["deployments"])

        assert result == {"deployments": None}

    @pytest.mark.parametrize("endpoint", ["teams", "team_members"])
    def test_org_schemas_are_full_refresh_only_and_off_by_default(self, endpoint):
        # teams / team_members expose no timestamps, so they must never advertise incremental,
        # append, or webhook sync; otherwise the picker would offer a mode that syncs nothing.
        # And they need an org grant repo-scoped connections lack, so they must start
        # deselected; default-on would make a fresh source's first sync fail with 403/404.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
            repository="acme/widgets",
        )
        schemas = {s.name: s for s in self.source.get_schemas(config, self.team_id)}

        assert endpoint in schemas
        schema = schemas[endpoint]
        assert schema.supports_incremental is False
        assert schema.supports_append is False
        assert schema.supports_webhooks is False
        assert schema.webhook_only is False
        assert schema.should_sync_default is False

    def test_collaborator_only_schemas_are_off_by_default(self):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
            repository="acme/widgets",
        )
        schemas = {s.name: s for s in self.source.get_schemas(config, self.team_id)}

        assert schemas["stargazers"].should_sync_default is False
        assert schemas["subscribers"].should_sync_default is False

    def test_existing_workflow_schemas_stay_webhook_capable(self):
        # Guard that adding the org endpoints didn't disturb the webhook-capable schemas.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
            repository="acme/widgets",
        )
        schemas = {s.name: s for s in self.source.get_schemas(config, self.team_id)}

        assert schemas["workflow_runs"].supports_webhooks is True
        assert schemas["workflow_jobs"].supports_webhooks is True
        # The originally shipped repo-scoped tables must stay selected by default. Tables added
        # since may legitimately default off (they need grants beyond the repo scope validated at
        # source-create, or they fan out per commit).
        assert all(
            schemas[endpoint].should_sync_default
            for endpoint in (
                "issues",
                "pull_requests",
                "reviews",
                "commits",
                "releases",
                "workflow_runs",
                "workflow_jobs",
            )
        )

    def test_reviews_schema_is_webhook_only_and_default_on(self):
        # reviews does no poll backfill (zero lookback floor), so it must be offered webhook-only;
        # advertising a poll mode would sync an empty table forever. It needs only the repo grant
        # validated at create, unlike the org tables, so it stays selected by default. If the
        # webhook map entry or the zero floor regressed, these flags would flip and the picker
        # would offer a broken mode.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
            repository="acme/widgets",
        )
        schemas = {s.name: s for s in self.source.get_schemas(config, self.team_id)}

        reviews = schemas["reviews"]
        assert reviews.supports_webhooks is True
        assert reviews.webhook_only is True
        assert reviews.supports_incremental is False
        assert reviews.supports_append is False
        assert reviews.should_sync_default is True
        assert [f["field"] for f in reviews.incremental_fields] == ["submitted_at"]

    @pytest.mark.parametrize("endpoint", ["deployments", "deployment_statuses"])
    def test_deployment_schemas_are_webhook_only_and_default_on(self, endpoint):
        # Both deploy endpoints do no poll backfill (zero lookback floor), so they must be offered
        # webhook-only and stay selected by default (they need only the repo grant). If the webhook
        # map entry or the zero floor regressed, the picker would offer a poll mode that syncs an
        # empty table forever.
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=None, selection="pat", personal_access_token="t"),
            repository="acme/widgets",
        )
        schema = {s.name: s for s in self.source.get_schemas(config, self.team_id)}[endpoint]

        assert schema.supports_webhooks is True
        assert schema.webhook_only is True
        assert schema.supports_incremental is False
        assert schema.should_sync_default is True

    @pytest.mark.parametrize("endpoint", ["check_runs", "commit_statuses"])
    def test_commit_fan_out_schemas_are_webhook_only(self, endpoint):
        # Both fan out over commits, so any poll mode costs one API call per commit on every sync
        # against a shared, rate-limited budget. The zero lookback floor is what stops the picker
        # from offering that mode; if it regressed, a user could select incremental and a large
        # repository would pay the per-commit fan-out indefinitely. They stay deselected by
        # default because of their volume, unlike the deploy and review tables.
        config = _pat_config("acme/widgets")
        schema = {s.name: s for s in self.source.get_schemas(config, self.team_id)}[endpoint]

        assert schema.supports_webhooks is True
        assert schema.webhook_only is True
        assert schema.supports_incremental is False
        assert schema.supports_append is False
        assert schema.should_sync_default is False

    @pytest.mark.parametrize("endpoint", ["issue_comments", "pull_request_comments", "commit_comments"])
    def test_comment_schemas_stay_pollable_alongside_the_webhook(self, endpoint):
        # The comment webhooks are a freshness win, not a load guard: their poll is the bootstrap
        # feed that fills the table before webhook_enabled can flip (it needs initial_sync_complete),
        # so giving them a zero lookback floor would strand them empty until the first delivery.
        config = _pat_config("acme/widgets")
        schema = {s.name: s for s in self.source.get_schemas(config, self.team_id)}[endpoint]

        assert schema.supports_webhooks is True
        assert schema.webhook_only is False

    def test_get_access_token_returns_pat(self):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(
                github_integration_id=None, selection="pat", personal_access_token="github_pat_123"
            ),
            repository="owner/repo",
        )

        assert self.source._get_access_token(config, self.team_id) == "github_pat_123"

    @mock.patch("products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GitHubIntegration")
    def test_get_access_token_via_oauth(self, mock_github_integration):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=42, selection="oauth", personal_access_token=""),
            repository="owner/repo",
        )

        integration = mock.MagicMock()
        integration.access_token = "gho_token"
        with mock.patch.object(self.source, "get_oauth_integration", return_value=integration):
            mock_github_integration.return_value.access_token_expired.return_value = False
            mock_github_integration.return_value.integration = integration
            assert self.source._get_access_token(config, self.team_id) == "gho_token"

    @mock.patch("products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GitHubIntegration")
    def test_get_access_token_missing_oauth_token_is_non_retryable(self, mock_github_integration):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=42, selection="oauth", personal_access_token=""),
            repository="owner/repo",
        )

        integration = mock.MagicMock()
        integration.access_token = None
        with mock.patch.object(self.source, "get_oauth_integration", return_value=integration):
            mock_github_integration.return_value.access_token_expired.return_value = False
            mock_github_integration.return_value.integration = integration
            with pytest.raises(ValueError, match="GitHub access token not found"):
                self.source._get_access_token(config, self.team_id)

        assert "GitHub access token not found" in self.source.get_non_retryable_errors()

    @pytest.mark.parametrize(
        "call",
        [
            lambda source, config, url, team_id: source.delete_webhook(config, url, team_id),
            lambda source, config, url, team_id: source.get_external_webhook_info(config, url, team_id),
            lambda source, config, url, team_id: source.create_webhook(config, url, team_id),
        ],
        ids=["delete_webhook", "get_external_webhook_info", "create_webhook"],
    )
    def test_webhook_calls_skip_gracefully_when_integration_deleted(self, call):
        # The OAuth integration can be deleted while the source still references it (on source deletion,
        # or when the account is disconnected); get_oauth_integration then raises "Integration not found".
        # Webhook calls must report that rather than let it escape and be captured as error-tracking
        # noise, and the message must not echo the integration id back (it surfaces in the API response).
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(github_integration_id=42, selection="oauth", personal_access_token=""),
            repository="owner/repo",
        )

        with mock.patch.object(
            self.source, "get_oauth_integration", side_effect=ValueError("Integration not found: 42")
        ):
            result = call(self.source, config, "https://ph.example/webhook", self.team_id)

        assert result.error
        assert "42" not in result.error

    @pytest.mark.parametrize(
        "selection,expected_message",
        [
            ("oauth", "No GitHub account is connected. Connect a GitHub account and try again."),
            (
                "pat",
                "No GitHub personal access token is set. Enter one, or switch the authentication type to OAuth and connect a GitHub account.",
            ),
        ],
    )
    def test_validate_credentials_maps_config_errors_to_friendly_message(self, selection, expected_message):
        config = GithubSourceConfig(
            auth_method=GithubAuthMethodConfig(
                github_integration_id=None, selection=selection, personal_access_token=""
            ),
            repository="owner/repo",
        )

        valid, message = self.source.validate_credentials(config, self.team_id)

        assert valid is False
        # The wizard surfaces this string directly, so it must be the friendly copy, not the
        # internal "Missing ..." developer string raised by `_get_access_token`.
        assert message == expected_message

    @pytest.mark.parametrize(
        "repository,repositories,expected",
        [
            # Legacy single-repo sources fall back to `repository` — breaking this breaks
            # sync routing for every pre-multi-repo source.
            ("PostHog/posthog", None, ["posthog/posthog"]),
            (None, ["PostHog/posthog", "posthog/posthog", " Other/Repo "], ["posthog/posthog", "other/repo"]),
            # A non-empty `repositories` is the authoritative set; `repository` only marks bare naming.
            ("posthog/posthog", ["a/b"], ["a/b"]),
            # A repo pasted as a GitHub URL must route to the same storage as `owner/repo`, or the
            # same repository would sync into two tables depending on how it was entered.
            (None, ["https://github.com/PostHog/posthog.git", "posthog/posthog"], ["posthog/posthog"]),
        ],
    )
    def test_effective_repositories(self, repository, repositories, expected):
        assert GithubSource.effective_repositories(_pat_config(repository, repositories)) == expected

    def test_effective_repositories_raises_without_any_repo(self):
        with pytest.raises(ValueError, match="No repositories configured"):
            GithubSource.effective_repositories(_pat_config(None, None))
        assert "No repositories configured" in self.source.get_non_retryable_errors()

    def test_effective_repositories_rejects_storage_collision(self):
        # `acme/repo.name` and `acme/repo__name` collapse to the same table/folder identifier; the
        # source must reject the pair rather than silently mix two repos' data into one table.
        with pytest.raises(ValueError, match="resolve to the same warehouse table"):
            GithubSource.effective_repositories(_pat_config(None, ["acme/repo.name", "acme/repo__name"]))
        assert "resolve to the same warehouse table" in self.source.get_non_retryable_errors()

    def test_effective_repositories_rejects_over_the_maximum(self):
        too_many = [f"acme/repo{i}" for i in range(GithubSource.MAX_REPOSITORIES + 1)]
        with pytest.raises(ValueError, match="Too many repositories configured"):
            GithubSource.effective_repositories(_pat_config(None, too_many))
        assert "Too many repositories configured" in self.source.get_non_retryable_errors()

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("issues", (None, "issues")),
            ("posthog/posthog.issues", ("posthog/posthog", "issues")),
            # Repo names can contain dots — a naive rpartition('.') would split `next.js` wrong.
            ("posthog/next.js.issues", ("posthog/next.js", "issues")),
            ("posthog/next.js.pull_requests", ("posthog/next.js", "pull_requests")),
            # deployment_statuses must win over deployments (longest suffix first) — a plain
            # endswith('deployments') would strip 'deployment_statuses' to '_statuses' and misroute.
            ("posthog/posthog.deployments", ("posthog/posthog", "deployments")),
            ("posthog/posthog.deployment_statuses", ("posthog/posthog", "deployment_statuses")),
            # Unrecognized suffixes stay whole so unknown rows don't get misrouted.
            ("posthog/posthog.not_an_endpoint", (None, "posthog/posthog.not_an_endpoint")),
        ],
    )
    def test_split_schema_name(self, name, expected):
        assert split_schema_name(name) == expected

    def test_resolve_schema_repo_endpoint_metadata_wins_over_name(self):
        # A repo rename edge or hand-edited row name must never override the persisted location.
        config = _pat_config(repository="legacy/repo")
        assert resolve_schema_repo_endpoint(
            {"source_repository": "Real/Repo", "source_endpoint": "issues"},
            "misleading/name.pull_requests",
            config,
        ) == ("real/repo", "issues")
        assert resolve_schema_repo_endpoint(None, "other/repo.issues", config) == ("other/repo", "issues")
        assert resolve_schema_repo_endpoint(None, "issues", config) == ("legacy/repo", "issues")

    def test_resolve_schema_repo_endpoint_bare_without_config_repo_raises_non_retryable(self):
        with pytest.raises(ValueError, match="No repositories configured"):
            resolve_schema_repo_endpoint(None, "issues", _pat_config(None, ["a/b"]))

    def test_get_schemas_legacy_single_repo_stays_bare(self):
        # Pre-multi-repo sources must keep their exact schema names or existing rows,
        # tables, and saved queries all detach.
        schemas = self.source.get_schemas(_pat_config(repository="acme/widgets"), self.team_id)
        assert [s.name for s in schemas] == list(ENDPOINTS)
        assert all(s.schema_metadata is None for s in schemas)

    def test_get_schemas_legacy_source_with_added_repo_mixes_bare_and_qualified(self):
        config = _pat_config(repository="acme/widgets", repositories=["acme/widgets", "acme/other"])
        schemas = self.source.get_schemas(config, self.team_id)

        names = [s.name for s in schemas]
        assert names == [*ENDPOINTS, *[f"acme/other.{endpoint}" for endpoint in ENDPOINTS]]
        qualified = {s.name: s for s in schemas if s.schema_metadata}
        assert set(qualified) == {f"acme/other.{endpoint}" for endpoint in ENDPOINTS}
        assert qualified["acme/other.issues"].schema_metadata == {
            "source_repository": "acme/other",
            "source_endpoint": "issues",
        }
        assert qualified["acme/other.issues"].label == "acme/other · issues"

    def test_get_schemas_new_format_source_is_fully_qualified_even_with_one_repo(self):
        # New sources always qualify so adding repo #2 later never renames anything.
        schemas = self.source.get_schemas(_pat_config(repositories=["acme/widgets"]), self.team_id)
        assert [s.name for s in schemas] == [f"acme/widgets.{endpoint}" for endpoint in ENDPOINTS]
        assert all(s.schema_metadata for s in schemas)

    @pytest.mark.parametrize(
        "schema_name,expected_key",
        [
            ("workflow_runs", "workflow_run"),
            ("workflow_jobs", "workflow_job"),
            ("reviews", "pull_request_review"),
            ("deployments", "deployment"),
            ("deployment_statuses", "deployment_status"),
            # Qualified rows get repo-qualified keys — two repos' workflow_runs would otherwise
            # collide on one "workflow_run" key and route all events to a single schema.
            ("acme/Widgets.workflow_runs", "acme/widgets.workflow_run"),
            ("acme/other.reviews", "acme/other.pull_request_review"),
        ],
    )
    def test_webhook_mapping_key(self, schema_name, expected_key):
        assert self.source.webhook_mapping_key(schema_name) == expected_key

    def test_get_desired_webhook_events_handles_qualified_names_and_dedupes(self):
        config = _pat_config(repositories=["a/b", "c/d"])
        events = self.source.get_desired_webhook_events(
            config, ["a/b.workflow_runs", "c/d.workflow_runs", "a/b.reviews", "a/b.issues"]
        )
        assert events == ["workflow_run", "pull_request_review"]

    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.validate_github_credentials"
    )
    def test_validate_credentials_aggregates_per_repo_failures(self, mock_validate):
        mock_validate.side_effect = [
            (True, None),
            (False, "Repository 'a/missing' not found or not accessible"),
        ]

        valid, message = self.source.validate_credentials(_pat_config(repositories=["a/ok", "a/missing"]), self.team_id)

        assert valid is False
        assert message is not None and "a/missing" in message
        assert message.count("read access") == 1

    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.validate_github_credentials"
    )
    def test_validate_credentials_states_the_next_step_once_for_several_repos(self, mock_validate):
        # Guards against the next step moving back into the per-repo reason, where N inaccessible
        # repos would read as the same sentence N times.
        mock_validate.side_effect = [
            (False, "Repository 'a/one' not found or not accessible"),
            (False, "Repository 'a/two' not found or not accessible"),
        ]

        valid, message = self.source.validate_credentials(_pat_config(repositories=["a/one", "a/two"]), self.team_id)

        assert valid is False
        assert message is not None
        assert "a/one" in message and "a/two" in message
        assert message.count("read access") == 1

    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.validate_github_credentials"
    )
    def test_validate_credentials_omits_repo_guidance_for_other_failures(self, mock_validate):
        mock_validate.side_effect = [(False, "Validation failed")]

        valid, message = self.source.validate_credentials(_pat_config(repositories=["a/one"]), self.team_id)

        assert valid is False
        assert message == "Validation failed"

    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.validate_github_credentials"
    )
    def test_validate_credentials_short_circuits_on_bad_token(self, mock_validate):
        # A 401 is token-level; probing the remaining repos would produce N identical failures.
        mock_validate.side_effect = [(False, "Invalid personal access token")]

        valid, message = self.source.validate_credentials(_pat_config(repositories=["a/b", "c/d", "e/f"]), self.team_id)

        assert valid is False
        assert message == "Invalid personal access token"
        assert mock_validate.call_count == 1

    @mock.patch("products.warehouse_sources.backend.temporal.data_imports.sources.github.source.github_source")
    def test_source_for_pipeline_resolves_repo_from_metadata(self, mock_github_source):
        config = _pat_config(repository="legacy/repo", repositories=["legacy/repo", "acme/other"])
        inputs = mock.MagicMock()
        inputs.team_id = self.team_id
        inputs.schema_name = "acme/other.issues"
        inputs.schema_metadata = {"source_repository": "acme/other", "source_endpoint": "issues"}
        inputs.s3_folder_name = "acme_other_issues"
        inputs.should_use_incremental_field = False

        self.source.source_for_pipeline(config, mock.MagicMock(), inputs)

        kwargs = mock_github_source.call_args.kwargs
        assert kwargs["repository"] == "acme/other"
        assert kwargs["endpoint"] == "issues"
        assert kwargs["response_name"] == "acme_other_issues"

    @mock.patch("products.warehouse_sources.backend.temporal.data_imports.sources.github.source.github_source")
    def test_source_for_pipeline_bare_row_falls_back_to_legacy_repo(self, mock_github_source):
        config = _pat_config(repository="legacy/repo", repositories=["legacy/repo", "acme/other"])
        inputs = mock.MagicMock()
        inputs.team_id = self.team_id
        inputs.schema_name = "issues"
        inputs.schema_metadata = None
        inputs.s3_folder_name = "issues"
        inputs.should_use_incremental_field = False
        inputs.last_synced_at = datetime.datetime(2026, 9, 8, tzinfo=datetime.UTC)

        self.source.source_for_pipeline(config, mock.MagicMock(), inputs)

        kwargs = mock_github_source.call_args.kwargs
        assert kwargs["repository"] == "legacy/repo"
        assert kwargs["endpoint"] == "issues"
        assert kwargs["response_name"] == "issues"
        assert kwargs["reconcile_since"] == inputs.last_synced_at

    @pytest.mark.parametrize(
        "pin,expected",
        [
            # An existing source pinned to the legacy version keeps syncing on it — the default flip
            # must never silently move a customer to the new version.
            ("2022-11-28", "2022-11-28"),
            ("2026-03-10", "2026-03-10"),
            # An unpinned source resolves to the current default — new sources land here. Every
            # pre-existing row was pinned to the legacy version by the versioning-framework backfill
            # (migration 0075), and creation stamps the pin since, so the flip only reaches new ones.
            (None, "2026-03-10"),
        ],
    )
    def test_source_for_pipeline_threads_resolved_api_version(self, pin, expected):
        config = _pat_config(repository="legacy/repo", repositories=["legacy/repo"])
        result = SourceDriver(self.source, config).run("issues", [ScriptedResponse(json=[])], api_version=pin)

        assert result.raised is None
        assert result.paths == ["/repos/legacy/repo/issues"]
        assert result.requests[0].headers["x-github-api-version"] == expected

    @mock.patch("products.warehouse_sources.backend.temporal.data_imports.sources.github.source.ensure_repo_webhook")
    def test_create_webhook_shares_one_secret_across_repos(self, mock_ensure):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookCreationResult

        mock_ensure.return_value = WebhookCreationResult(success=True, extra_inputs={"signing_secret": "ignored"})
        config = _pat_config(repositories=["a/b", "c/d"])

        result = self.source.create_webhook(config, "https://hooks/x", self.team_id)

        assert result.success is True
        secrets_used = {call.kwargs["secret"] for call in mock_ensure.call_args_list}
        # One hog function has one signing_secret input, so every repo's hook must share it.
        assert len(mock_ensure.call_args_list) == 2
        assert len(secrets_used) == 1
        assert result.extra_inputs == {"signing_secret": secrets_used.pop()}

    @mock.patch("products.warehouse_sources.backend.temporal.data_imports.sources.github.source.ensure_repo_webhook")
    def test_create_webhook_partial_failure_keeps_secret_and_reports_repos(self, mock_ensure):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookCreationResult

        mock_ensure.side_effect = [
            WebhookCreationResult(success=True, extra_inputs={"signing_secret": "x"}),
            WebhookCreationResult(success=False, error="boom"),
        ]
        config = _pat_config(repositories=["a/b", "c/d"])

        result = self.source.create_webhook(config, "https://hooks/x", self.team_id)

        assert result.success is False
        assert result.error is not None and "c/d: boom" in result.error
        # The repo that did get a hook verifies against this secret, so it must still persist.
        assert result.extra_inputs.get("signing_secret")

    @pytest.mark.parametrize(
        "rejection, expected_message",
        [
            (
                ScriptedResponse(
                    status=422,
                    json={
                        "message": "Validation Failed",
                        "errors": [{"resource": "Hook", "message": 'The "push" event cannot have more than 20 hooks'}],
                    },
                ),
                "This repository has reached GitHub's webhook limit.",
            ),
            (
                ScriptedResponse(status=422, json={"message": "Validation Failed", "errors": [{"code": "custom"}]}),
                "GitHub couldn't create the webhook.",
            ),
        ],
    )
    def test_create_webhook_rejection_shows_a_clean_message(self, rejection, expected_message):
        with scripted_network([ScriptedResponse(status=200, json=[]), rejection]):
            result = self.source.create_webhook(_pat_config(repository="o/r"), "https://hooks/x", self.team_id)

        assert result.success is False
        assert result.error is not None and expected_message in result.error
        assert "422" not in result.error
        assert "Validation Failed" not in result.error
