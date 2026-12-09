"""Tests for the GitHub App integration."""

import time
import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

import pytest
import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, call, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.credentials_service.test.test_settings_fallback import (
    FLAG,
    POST,
    SERVICE_SETTINGS,
    _FakeResponse,
    _keys_asked_for,
    _steady,
)
from posthog.egress.github.transport import (
    GitHubEgressBudgetExhausted,
    GitHubRateLimitError,
    raise_if_github_rate_limited,
)
from posthog.egress.limiter.policies import Priority
from posthog.github.merge_queue import MergeQueueState
from posthog.integrations import AuthAccessor
from posthog.models.github_integration_base import (
    GITHUB_BRANCH_CACHE_TTL_SECONDS,
    GITHUB_BRANCH_REFRESH_LOCK_SECONDS,
    GITHUB_REPOSITORY_CACHE_TTL_SECONDS,
    GitHubIntegrationBase,
    PullRequestCiStatus,
    PullRequestRef,
    github_app_jwt_credentials,
)
from posthog.models.integration import (
    GitHubInstallationAccessFetchError,
    GitHubInstallationUnavailableError,
    GitHubIntegration,
    GitHubIntegrationError,
    Integration,
    invalidate_github_repository_caches_for_installation,
)
from posthog.models.integration.github import _MAX_FILE_CONTENTS_BYTES
from posthog.models.user_integration import (
    USER_SCOPED_REPOSITORY_CACHE_AT_CONFIG_KEY,
    ReauthorizationRequired,
    UserGitHubIntegration,
    UserIntegration,
)
from posthog.redis import get_client as get_redis_client


class TestExtractFailingChecks(SimpleTestCase):
    @parameterized.expand(
        [
            ("failure", "FAILURE", True),
            ("timed_out", "TIMED_OUT", True),
            ("action_required", "ACTION_REQUIRED", True),
            ("startup_failure", "STARTUP_FAILURE", True),
            ("cancelled", "CANCELLED", True),
            ("stale", "STALE", True),
            ("success", "SUCCESS", False),
            ("neutral", "NEUTRAL", False),
            ("skipped", "SKIPPED", False),
        ]
    )
    def test_check_run_is_reported_only_when_its_conclusion_blocks_merge(self, _name, conclusion, expected_reported):
        rollup = {
            "contexts": {
                "nodes": [
                    {
                        "__typename": "CheckRun",
                        "conclusion": conclusion,
                        "name": "unit tests",
                        "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}},
                        "detailsUrl": "https://ci/1",
                    }
                ]
            }
        }

        failing = GitHubIntegrationBase._extract_failing_checks(rollup)

        assert (failing == [{"key": "CI/unit tests", "details_url": "https://ci/1"}]) is expected_reported


class TestGitHubPullRequestChecks(SimpleTestCase):
    def test_reports_missing_checks_permission(self):
        integration = MagicMock(kind="github", config={"permissions": {"contents": "read"}})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        with patch.object(github, "get_pull_request", return_value={"success": True, "head_sha": "abc123f"}):
            result = github.get_pull_request_checks("example/legacy", 7)

        assert result == {
            "success": False,
            "error": "GitHub App is missing permission to read check runs",
            "error_code": "github_checks_permission_missing",
        }


class TestParseRepoItemUrl(SimpleTestCase):
    @parameterized.expand(
        [
            ("a superscript digit", "²"),
            ("more digits than int converts", "1" * 4301),
        ]
    )
    def test_a_number_int_rejects_reads_as_no_reference(self, _name, number_str):
        pr_url = f"https://github.com/acme/widgets/pull/{number_str}"
        issue_url = f"https://github.com/acme/widgets/issues/{number_str}"

        assert GitHubIntegrationBase.parse_pull_request_url(pr_url) is None
        assert GitHubIntegrationBase.parse_issue_url(issue_url) is None


class TestCollaboratorPermission(SimpleTestCase):
    @parameterized.expand(
        [
            ("same_account", {"permission": "write", "user": {"id": 42}}, "write"),
            # The login now belongs to another account, for example after a rename.
            ("other_account", {"permission": "write", "user": {"id": 43}}, "none"),
            ("no_account", {"permission": "write"}, "none"),
        ]
    )
    def test_permission_counts_only_for_the_expected_account(self, _name, body, expected) -> None:
        github = GitHubIntegration(
            Integration(kind="github", config={}, sensitive_config={}), source="test", priority=Priority.CRITICAL
        )
        response = MagicMock(status_code=200)
        response.json.return_value = body
        with patch.object(github, "api_request", return_value=response):
            assert github.get_collaborator_permission("example/repo", "octocat", expected_user_id=42) == expected


class TestPullRequestCommentMarker(SimpleTestCase):
    @parameterized.expand(
        [
            ("absent", [], True, False),
            ("present", [{"body": "note <!-- replacement -->"}], True, True),
            ("incomplete", [], False, None),
            ("present_in_partial_read", [{"body": "<!-- replacement -->"}], False, True),
            ("malformed", {"error": "unavailable"}, True, None),
        ]
    )
    def test_marker_absence_requires_a_complete_read(self, name, body, complete, expected) -> None:
        github = GitHubIntegration(
            Integration(kind="github", config={}, sensitive_config={}), source="test", priority=Priority.CRITICAL
        )
        response = MagicMock(status_code=200)
        response.json.return_value = body
        with patch.object(github, "_installation_authenticated_get_pages", return_value=([response], complete)):
            assert github.has_pull_request_comment("example/repo", 1, "<!-- replacement -->") is expected

    @parameterized.expand(
        [
            ("incomplete", 200, [], False),
            ("error_status", 502, {"message": "Bad gateway"}, True),
            ("malformed", 200, {"error": "unavailable"}, True),
        ]
    )
    def test_merge_queue_state_refuses_a_partial_read(self, _name, status_code, body, complete) -> None:
        github = GitHubIntegration(
            Integration(kind="github", config={}, sensitive_config={}), source="test", priority=Priority.CRITICAL
        )
        response = MagicMock(status_code=status_code)
        response.json.return_value = body
        with patch.object(github, "_installation_authenticated_get_pages", return_value=([response], complete)):
            with pytest.raises(GitHubIntegrationError):
                github.get_pull_request_merge_queue_state("example/repo", 1)

    @parameterized.expand(
        [
            ("stacked", 200, [{"head": {"repo": {"full_name": "Example/Repo"}}}], True),
            ("not_stacked", 200, [], False),
            ("fork_only", 200, [{"head": {"repo": {"full_name": "someone/repo"}}}], False),
            ("fork_only_page_then_incomplete", 200, [{"head": {"repo": {"full_name": "someone/repo"}}}], "partial"),
            ("error_status", 502, {"message": "Bad gateway"}, None),
        ]
    )
    def test_stacked_pull_request_read_never_guesses(self, _name, status_code, body, expected) -> None:
        github = GitHubIntegration(
            Integration(kind="github", config={}, sensitive_config={}), source="test", priority=Priority.CRITICAL
        )
        response = MagicMock(status_code=status_code)
        response.json.return_value = body
        complete = expected != "partial"
        with patch.object(github, "_installation_authenticated_get_pages", return_value=([response], complete)):
            if expected in (None, "partial"):
                with pytest.raises(GitHubIntegrationError):
                    github.has_open_pull_request_with_base("example/repo", "feature")
            else:
                assert github.has_open_pull_request_with_base("example/repo", "feature") is expected

    @parameterized.expand(
        [
            ("merge_queue_state", lambda github: github.get_pull_request_merge_queue_state("../victim/repo", 1)),
            ("stacked_read", lambda github: github.has_open_pull_request_with_base("..%2Fvictim/repo", "feature")),
        ]
    )
    def test_unsafe_repository_never_reaches_github(self, _name, read) -> None:
        github = GitHubIntegration(
            Integration(kind="github", config={}, sensitive_config={}), source="test", priority=Priority.CRITICAL
        )
        with (
            patch.object(github, "_installation_authenticated_get") as single,
            patch.object(github, "_installation_authenticated_get_pages") as pages,
        ):
            with pytest.raises(GitHubIntegrationError):
                read(github)
        single.assert_not_called()
        pages.assert_not_called()

    def test_merge_queue_state_reads_the_trunk_comment(self) -> None:
        github = GitHubIntegration(
            Integration(kind="github", config={}, sensitive_config={}), source="test", priority=Priority.CRITICAL
        )
        response = MagicMock(status_code=200)
        response.json.return_value = [
            {"user": {"login": "someone"}, "body": "LGTM"},
            {
                "user": {"login": "trunk-io[bot]", "type": "Bot"},
                "body": "🧪 Running tests on this pull request. https://app.trunk.io/example-org/merge-queue/x/1",
            },
        ]
        with patch.object(github, "_installation_authenticated_get_pages", return_value=([response], True)):
            assert github.get_pull_request_merge_queue_state("example/repo", 1) == MergeQueueState.TESTING


@override_settings(**SERVICE_SETTINGS)
class TestGitHubAppJwtCredentials(SimpleTestCase):
    def setUp(self) -> None:
        for patcher in (patch(FLAG, return_value=True), patch("posthog.cache_utils.TEST", False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        github_app_jwt_credentials.clear_cache()
        self.addCleanup(github_app_jwt_credentials.clear_cache)

    def test_app_requests_sign_with_one_cached_service_read(self) -> None:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        response = _FakeResponse(
            {
                "secrets": {"GITHUB_APP_CLIENT_ID": _steady("Iv-from-service"), "GITHUB_APP_PRIVATE_KEY": _steady(pem)},
                "missing": [],
            }
        )

        with (
            patch(POST, return_value=response) as post,
            patch("posthog.models.github_integration_base.github_request") as github_request,
        ):
            for _ in range(3):
                GitHubIntegrationBase.app_request("app")

        assert post.call_count == 1
        assert _keys_asked_for(post.call_args.kwargs["headers"]["Authorization"]) == [
            "GITHUB_APP_CLIENT_ID",
            "GITHUB_APP_PRIVATE_KEY",
        ]
        app_jwt = github_request.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        assert jwt.decode(app_jwt, private_key.public_key(), algorithms=["RS256"])["iss"] == "Iv-from-service"


class TestGitHubIntegrationModel(BaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()

    def create_integration(self, config: Optional[dict] = None, sensitive_config: Optional[dict] = None) -> Integration:
        _config = {"expires_at": 3600}
        _sensitive_config = {"token": "REFRESH"}
        _config.update(config or {})
        _sensitive_config.update(sensitive_config or {})

        # Mirror production (integration_from_installation_id): the model integration_id field holds the
        # GitHub App installation id, which is what egress telemetry keys its gauges on.
        return Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id=(config or {}).get("installation_id"),
            config=_config,
            sensitive_config=_sensitive_config,
        )

    def create_user_integration(self, installation_id: str, **fields: Any) -> UserIntegration:
        return UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id=installation_id,
            config={"installation_id": installation_id},
            sensitive_config={"access_token": "ACCESS_TOKEN"},
            **fields,
        )

    def mock_github_client_request(
        self,
        status_code=201,
        token="ACCESS_TOKEN",
        repository_selection="all",
        expires_in_hours=1,
        error_text=None,
        permissions=None,
    ):
        def _client_request(endpoint, method="GET"):
            mock_response = MagicMock()
            if method == "POST":
                mock_response.status_code = status_code
                dt = datetime.now(UTC) + timedelta(hours=expires_in_hours)
                iso_time = dt.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"

                if status_code == 201:
                    mock_response.json.return_value = {
                        "token": token,
                        "repository_selection": repository_selection,
                        "expires_at": iso_time,
                        **({"permissions": permissions} if permissions is not None else {}),
                    }
                else:
                    mock_response.text = error_text or "error"
                    mock_response.json.return_value = {}
            else:
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "account": {"type": "Organization", "login": "PostHog"},
                    **({"permissions": permissions} if permissions is not None else {}),
                }
            return mock_response

        return _client_request

    @parameterized.expand(
        [
            ("uninstalled", 404, {}, GitHubIntegrationError, True),
            ("rate_limited", 429, {"retry-after": "30"}, GitHubRateLimitError, False),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_mint_scoped_installation_token_failure(
        self, _name, status_code, headers, expected_error, marked_unavailable, mock_client_request
    ):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "expires_in": 3600, "refreshed_at": 1704110400},
            {"access_token": "FULL_TOKEN"},
        )
        mock_response = MagicMock(status_code=status_code, headers=headers, text="Not Found")
        mock_response.json.return_value = {"message": "Not Found"}
        mock_client_request.return_value = mock_response

        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with pytest.raises(expected_error):
            github.mint_scoped_installation_token({"contents": "read"})

        # Without the permanently-gone marker, every scheduled run re-mints a dead installation
        # forever — the marker is what lets callers skip it until the customer reconnects.
        integration.refresh_from_db()
        assert (
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).installation_unavailable()
            is marked_unavailable
        )
        assert ("expires_in" not in integration.config) is marked_unavailable

    @parameterized.expand(
        [
            ("permissions", {"contents": "read"}, None, {"permissions": {"contents": "read"}}),
            ("repositories", None, ["api"], {"repositories": ["api"]}),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_mint_scoped_installation_token_downscopes_without_persisting(
        self, _name, permissions, repositories, expected_body, mock_client_request
    ):
        integration = self.create_integration({"installation_id": "INSTALL"}, {"access_token": "FULL_TOKEN"})
        mock_response = MagicMock(status_code=201)
        mock_response.json.return_value = {"token": "SCOPED_TOKEN", "expires_at": "2024-01-01T13:00:00Z"}
        mock_client_request.return_value = mock_response

        token = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).mint_scoped_installation_token(permissions, repositories=repositories)

        assert token == "SCOPED_TOKEN"
        # Without the permissions body the mint returns a FULL-permission token — a silent
        # privilege escalation for every read-only sandbox.
        assert mock_client_request.call_args.kwargs["json_body"] == expected_body
        # The scoped token must never clobber the shared full-permission credential other flows read.
        integration.refresh_from_db()
        assert integration.sensitive_config == {"token": "REFRESH", "access_token": "FULL_TOKEN"}

    @parameterized.expand(
        [
            ("2026-11-25T12:47:00+00:00", True, ["repo"]),
            ("2026-11-25T12:47:00", False, ["repo"]),
            ("2026-11-25T11:59:59Z", False, ["repo"]),
            (None, False, ["repo"]),
            ("2026-11-25T12:47:00+00:00", False, []),
        ]
    )
    @time_machine.travel("2026-11-25T12:00:00Z", tick=False)
    def test_scoped_credential_validates_scope_and_expiry(
        self, expiry: str | None, valid: bool, repositories: list[str]
    ) -> None:
        integration = self.create_integration({"installation_id": "INSTALL"}, {"access_token": "FULL_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.NORMAL)
        response = MagicMock(status_code=201)
        response.json.return_value = {"token": "synthetic-scoped-token", "expires_at": expiry}
        with patch.object(github, "client_request", return_value=response) as client:
            if not valid:
                message = (
                    "Invalid scoped installation token expiry"
                    if repositories
                    else "Scoped installation credential requires at least one repository"
                )
                with self.assertRaisesRegex(GitHubIntegrationError, message):
                    github.mint_scoped_installation_credential({"contents": "read"}, repositories)
                if not repositories:
                    client.assert_not_called()
                return
            credential = github.mint_scoped_installation_credential({"contents": "read"}, repositories)
        self.assertEqual(credential.expires_at, datetime(2026, 11, 25, 12, 47, tzinfo=UTC))
        self.assertEqual(credential.token, "synthetic-scoped-token")
        self.assertNotIn(credential.token, repr(credential))
        integration.refresh_from_db()
        self.assertEqual(integration.sensitive_config["access_token"], "FULL_TOKEN")

    @parameterized.expand(
        [
            # An answer GitHub gave: the account committed, and this is when.
            (
                "dated_commit",
                200,
                [{"commit": {"author": {"date": "2021-02-09T10:00:00Z"}}}],
                datetime(2021, 2, 9, 10, tzinfo=UTC),
            ),
            # Also an answer: the account has no commit on the default branch.
            ("no_commits", 200, [], None),
        ]
    )
    def test_author_last_commit_reports_what_github_answered(self, _name, status_code, body, expected):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=status_code)
        mock_response.json.return_value = body

        with patch.object(github, "api_request", return_value=mock_response):
            result = github.get_author_last_commit("PostHog/posthog", "octocat")

        assert result is not None
        assert result.last_commit_at == expected

    @parameterized.expand(
        [
            ("non_200", 404, []),
            ("not_a_list", 200, {"message": "nope"}),
            ("undated_commit", 200, [{"commit": {}}]),
            ("author_not_a_dict", 200, [{"commit": {"author": "octocat"}}]),
        ]
    )
    def test_author_last_commit_says_nothing_when_github_did_not_answer(self, _name, status_code, body):
        # A caller drops a reviewer on a dated answer, so a failed lookup must not read as
        # "this account never committed".
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=status_code)
        mock_response.json.return_value = body

        with patch.object(github, "api_request", return_value=mock_response):
            assert github.get_author_last_commit("PostHog/posthog", "octocat") is None

    def test_get_diff_compares_branch_tips(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200, text="diff --git a b")
        with patch.object(github, "api_request", return_value=mock_response) as mock_get:
            result = github.get_diff("PostHog/posthog", target_branch="feature/foo", base_branch="master")
            assert result == {
                "success": True,
                "diff": "diff --git a b",
                "truncated": False,
            }
            mock_get.assert_called_once()
            assert "/compare/master...feature/foo" in mock_get.call_args.args[1]

    def test_get_diff_pins_to_shas_when_given(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200, text="diff --git a b")
        with patch.object(github, "api_request", return_value=mock_response) as mock_get:
            result = github.get_diff(
                "PostHog/posthog",
                target_branch="feature/foo",
                base_branch="master",
                target_sha="abc123f",
                base_sha="def456a",
            )
            assert result["success"] is True
            assert "/compare/def456a...abc123f" in mock_get.call_args.args[1]

    def test_get_diff_maps_upstream_error(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=404, text="Not Found")
        with patch.object(github, "api_request", return_value=mock_response):
            result = github.get_diff("PostHog/posthog", target_branch="feature/foo", base_branch="master")
        assert result == {"success": False, "error": "Not Found", "status_code": 404}

    def test_get_diff_handles_request_exception(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "api_request", side_effect=GitHubIntegrationError("network error")):
            result = github.get_diff("PostHog/posthog", target_branch="feature/foo", base_branch="master")
        assert result["success"] is False
        assert result["status_code"] == 502

    def test_get_pull_request_diff_uses_the_durable_pr_endpoint(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200, text="diff --git a b")
        with patch.object(github, "api_request", return_value=mock_response) as mock_get:
            result = github.get_pull_request_diff("PostHog/posthog", 42)

        assert result == {"success": True, "diff": "diff --git a b", "truncated": False}
        mock_get.assert_called_once_with(
            "GET",
            "/repos/PostHog/posthog/pulls/42",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
            headers={"Accept": "application/vnd.github.diff"},
        )

    def _github_for_org(self) -> GitHubIntegration:
        integration = self.create_integration(
            config={"account": {"name": "PostHog"}}, sensitive_config={"access_token": "ACCESS_TOKEN"}
        )
        return GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

    @staticmethod
    def _git_data_api_request(*, ref_status: int = 201):
        calls: list[tuple[str, str, Optional[dict]]] = []

        def _request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("json_body")))
            if "/git/ref/heads/" in path and method == "GET":
                return MagicMock(status_code=200, **{"json.return_value": {"object": {"sha": "base-sha"}}})
            if "/git/commits/" in path:
                return MagicMock(status_code=200, **{"json.return_value": {"tree": {"sha": "base-tree"}}})
            if path.endswith("/git/trees"):
                return MagicMock(status_code=201, **{"json.return_value": {"sha": "new-tree"}})
            if path.endswith("/git/commits"):
                return MagicMock(status_code=201, **{"json.return_value": {"sha": "new-commit"}})
            if path.endswith("/git/refs"):
                return MagicMock(status_code=ref_status, text="Reference already exists")
            if "/git/refs/heads/" in path and method == "PATCH":
                return MagicMock(status_code=200)
            raise AssertionError(f"unexpected request {method} {path}")

        return _request, calls

    def test_commit_files_to_branch_writes_every_file_in_one_commit(self):
        github = self._github_for_org()
        request, calls = self._git_data_api_request()

        with patch.object(github, "api_request", side_effect=request):
            result = github.commit_files_to_branch(
                "community-skills", "community-skill/x", "main", {"a.md": "A", "b/c.md": "C"}, "msg"
            )

        assert result["success"] is True
        assert result["commit_sha"] == "new-commit"
        tree_body = next(body for _, path, body in calls if path.endswith("/git/trees"))
        assert {entry["path"] for entry in tree_body["tree"]} == {"a.md", "b/c.md"}
        assert tree_body["base_tree"] == "base-tree"
        # The branch reference is written last, so a failure earlier leaves no branch in the repo.
        assert calls[-1][1].endswith("/git/refs")

    def test_commit_files_to_branch_replaces_a_directory_rather_than_merging_into_it(self):
        github = self._github_for_org()
        request, calls = self._git_data_api_request()

        with patch.object(github, "api_request", side_effect=request):
            result = github.commit_files_to_branch(
                "community-skills",
                "community-skill/x",
                "main",
                {"skills/x/SKILL.md": "S", "skills/x/refs/g.md": "G", "README.md": "R"},
                "msg",
                replace_directory="skills/x",
            )

        assert result["success"] is True
        subtree_body, tree_body = (body for _, path, body in calls if path.endswith("/git/trees"))
        # No base_tree on the subtree, so it holds these files and nothing else. That is what makes a
        # path the caller dropped disappear instead of surviving from the base.
        assert "base_tree" not in subtree_body
        assert {entry["path"] for entry in subtree_body["tree"]} == {"SKILL.md", "refs/g.md"}
        assert tree_body["base_tree"] == "base-tree"
        assert {(entry["path"], entry["type"]) for entry in tree_body["tree"]} == {
            ("skills/x", "tree"),
            ("README.md", "blob"),
        }

    def test_commit_files_to_branch_force_updates_an_existing_branch(self):
        github = self._github_for_org()
        request, calls = self._git_data_api_request(ref_status=422)

        with patch.object(github, "api_request", side_effect=request):
            result = github.commit_files_to_branch(
                "community-skills", "community-skill/x", "main", {"a.md": "A"}, "msg"
            )

        assert result["success"] is True
        assert result["created_branch"] is False
        method, path, body = calls[-1]
        assert (method, path) == ("PATCH", "/repos/PostHog/community-skills/git/refs/heads/community-skill/x")
        assert body == {"sha": "new-commit", "force": True}

    @parameterized.expand([("deleted", 204), ("already gone", 404)])
    def test_delete_branch_treats_a_missing_branch_as_deleted(self, _name: str, status_code: int):
        github = self._github_for_org()
        with patch.object(github, "api_request", return_value=MagicMock(status_code=status_code)):
            assert github.delete_branch("community-skills", "community-skill/x")["success"] is True

    @parameterized.expand([("the ref is gone", 404, True), ("the ref is still there", 200, False)])
    def test_delete_branch_reads_the_ref_back_after_an_ambiguous_422(self, _name: str, recheck: int, deleted: bool):
        github = self._github_for_org()

        def _request(method, path, **kwargs):
            if method == "DELETE":
                return MagicMock(status_code=422, text="Validation failed")
            return MagicMock(status_code=recheck, **{"json.return_value": {"object": {"sha": "abc"}}})

        with patch.object(github, "api_request", side_effect=_request):
            result = github.delete_branch("community-skills", "community-skill/x")

        # A 422 the caller reads as success is a branch left on a public repo with nobody warned.
        assert result["success"] is deleted

    @parameterized.expand([("the expected commit", "mine", True), ("someone else's commit", "theirs", False)])
    def test_delete_branch_with_an_expected_sha_only_deletes_its_own_commit(
        self, _name: str, head_sha: str, deleted: bool
    ):
        github = self._github_for_org()
        methods: list[str] = []

        def _request(method, path, **kwargs):
            methods.append(method)
            if method == "GET":
                return MagicMock(status_code=200, **{"json.return_value": {"object": {"sha": head_sha}}})
            return MagicMock(status_code=204)

        with patch.object(github, "api_request", side_effect=_request):
            result = github.delete_branch("community-skills", "community-skill/x", expected_sha="mine")

        assert result["success"] is True
        assert ("DELETE" in methods) is deleted

    def test_get_open_pull_request_for_head_returns_number_and_url(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = [
            {
                "number": 7,
                "html_url": "https://github.com/PostHog/posthog/pull/7",
                "base": {"ref": "master"},
            }
        ]
        with patch.object(github, "_installation_authenticated_get", return_value=mock_response):
            assert github.get_open_pull_request_for_head("PostHog/posthog", "posthog-code/fix") == {
                "number": 7,
                "url": "https://github.com/PostHog/posthog/pull/7",
                "base": "master",
            }

    def test_get_open_pr_base_for_head_returns_base_ref_of_open_pr(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = [
            {
                "number": 7,
                "html_url": "https://github.com/PostHog/posthog/pull/7",
                "base": {"ref": "master"},
                "head": {"ref": "posthog-code/fix"},
            }
        ]
        with patch.object(github, "_installation_authenticated_get", return_value=mock_response) as mock_get:
            result = github.get_open_pr_base_for_head("PostHog/posthog", "posthog-code/fix")
        assert result == "master"
        # Query is scoped to open PRs whose head is the branch, in the repo owner's namespace.
        assert mock_get.call_args.kwargs["params"] == {
            "head": "PostHog:posthog-code/fix",
            "state": "open",
            "per_page": 1,
        }

    def test_get_open_pr_base_for_head_returns_none_when_no_open_pr(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = []
        with patch.object(github, "_installation_authenticated_get", return_value=mock_response):
            assert github.get_open_pr_base_for_head("PostHog/posthog", "master") is None

    def test_get_open_pr_base_for_head_returns_none_on_error(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_get", return_value=None):
            assert github.get_open_pr_base_for_head("PostHog/posthog", "posthog-code/fix") is None

    def test_get_pull_request_comments_merges_conversation_and_review_sorted(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        def fake_get(url, **kwargs):
            response = MagicMock(status_code=200)
            if "/issues/" in url:
                response.json.return_value = [
                    {
                        "id": 2,
                        "user": {"login": "bob", "avatar_url": "https://a/bob.png"},
                        "body": "second",
                        "created_at": "2026-07-06T10:00:00Z",
                        "html_url": "https://github.com/PostHog/posthog/pull/1#issuecomment-2",
                    }
                ]
            else:  # /pulls/{n}/comments — review comments
                response.json.return_value = [
                    {
                        "id": 1,
                        "user": {"login": "alice", "avatar_url": "https://a/alice.png"},
                        "body": "first",
                        "created_at": "2026-07-06T09:00:00Z",
                        "html_url": "https://github.com/PostHog/posthog/pull/1#discussion_r1",
                        "path": "posthog/models.py",
                    }
                ]
            return response

        with patch.object(github, "_installation_authenticated_get", side_effect=fake_get):
            result = github.get_pull_request_comments("PostHog/posthog", 1)

        assert result["success"] is True
        # Merged and sorted oldest-first across both sources; review comment carries its file path,
        # conversation comment does not.
        assert [(c["author"], c["comment_type"], c["path"]) for c in result["comments"]] == [
            ("alice", "review", "posthog/models.py"),
            ("bob", "conversation", None),
        ]

    def test_get_pull_request_comments_best_effort_when_one_source_fails(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        def fake_get(url, **kwargs):
            if "/issues/" in url:
                return None  # conversation fetch fails
            response = MagicMock(status_code=200)
            response.json.return_value = [
                {"id": 1, "user": {"login": "alice"}, "body": "x", "created_at": "2026-07-06T09:00:00Z"}
            ]
            return response

        with patch.object(github, "_installation_authenticated_get", side_effect=fake_get):
            result = github.get_pull_request_comments("PostHog/posthog", 1)

        assert result["success"] is True
        assert [c["author"] for c in result["comments"]] == ["alice"]

    @parameterized.expand(
        [
            ("success", "success", ("completed", "success")),
            ("failure", "failure", ("completed", "failure")),
            ("error", "error", ("completed", "failure")),
            ("pending", "pending", ("in_progress", None)),
            ("unknown", None, ("in_progress", None)),
        ]
    )
    def test_map_commit_status_state(self, _name, state, expected):
        assert GitHubIntegration._map_commit_status_state(state) == expected

    def test_get_pull_request_checks_merges_check_runs_and_statuses(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        def fake_get(url, **kwargs):
            response = MagicMock(status_code=200)
            if "/check-runs" in url:
                response.json.return_value = {
                    "check_runs": [
                        {
                            "name": "unit",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://github.com/checks/1",
                        }
                    ]
                }
            else:  # /status — legacy commit statuses
                response.json.return_value = {
                    "statuses": [{"context": "buildkite", "state": "success", "target_url": "https://bk/1"}]
                }
            return response

        with (
            patch.object(
                github, "get_pull_request", return_value={"success": True, "head_sha": "abc123f", "mergeable": False}
            ),
            patch.object(github, "_installation_authenticated_get", side_effect=fake_get),
        ):
            result = github.get_pull_request_checks("PostHog/posthog", 1)

        assert result["success"] is True
        assert result["checks"] == [
            {"name": "unit", "status": "completed", "conclusion": "failure", "url": "https://github.com/checks/1"},
            {"name": "buildkite", "status": "completed", "conclusion": "success", "url": "https://bk/1"},
        ]
        assert result["has_conflict"] is True

    def test_get_pull_request_checks_follows_pagination(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        def fake_get(url, **kwargs):
            response = MagicMock(status_code=200)
            response.links = {}
            if "/check-runs" not in url:
                response.json.return_value = {"statuses": []}
            elif "page=2" in url:
                response.json.return_value = {
                    "check_runs": [
                        {
                            "name": "second page",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                }
            else:
                response.json.return_value = {
                    "check_runs": [
                        {
                            "name": "first page",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                }
                response.links = {
                    "next": {"url": "https://api.github.com/repos/PostHog/posthog/commits/abc123f/check-runs?page=2"}
                }
            return response

        with (
            patch.object(github, "get_pull_request", return_value={"success": True, "head_sha": "abc123f"}),
            patch.object(github, "_installation_authenticated_get", side_effect=fake_get),
        ):
            result = github.get_pull_request_checks("PostHog/posthog", 1)

        assert [check["name"] for check in result["checks"]] == ["first page", "second page"]

    @parameterized.expand([("check_runs",), ("statuses",)])
    def test_get_pull_request_checks_fails_when_later_page_is_unavailable(self, failing_source):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        def fake_get(url, **kwargs):
            source = "check_runs" if "/check-runs" in url else "statuses"
            if source == failing_source and "page=2" in url:
                return None

            response = MagicMock(status_code=200)
            response.links = {}
            response.json.return_value = {"check_runs": []} if source == "check_runs" else {"statuses": []}
            if source == failing_source:
                next_path = "check-runs" if source == "check_runs" else "status"
                response.links = {
                    "next": {"url": f"https://api.github.com/repos/PostHog/posthog/commits/abc123f/{next_path}?page=2"}
                }
            return response

        with (
            patch.object(github, "get_pull_request", return_value={"success": True, "head_sha": "abc123f"}),
            patch.object(github, "_installation_authenticated_get", side_effect=fake_get),
        ):
            result = github.get_pull_request_checks("PostHog/posthog", 1)

        expected_noun = "check run" if failing_source == "check_runs" else "commit status"
        assert result == {"success": False, "error": f"GitHub could not return every {expected_noun}"}

    def test_get_pull_request_checks_fails_when_pr_unavailable(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "get_pull_request", return_value={"success": False, "error": "nope"}):
            result = github.get_pull_request_checks("PostHog/posthog", 1)
        assert result["success"] is False

    def test_get_diff_truncates_oversized_diff(self):
        from posthog.models.integration.github import _MAX_DIFF_CHARS

        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        oversized = "x" * (_MAX_DIFF_CHARS + 100)
        mock_response = MagicMock(status_code=200, text=oversized)
        with patch.object(github, "api_request", return_value=mock_response):
            result = github.get_diff("PostHog/posthog", target_branch="feature/foo", base_branch="master")
        assert result["success"] is True
        assert result["truncated"] is True
        assert len(result["diff"]) < len(oversized)
        assert result["diff"].startswith("x" * 100)
        assert "truncated" in result["diff"]

    @parameterized.expand([("inline", False), ("over_contents_api_limit", True)])
    def test_get_file_contents_returns_whole_file(self, _name: str, over_contents_api_limit: bool) -> None:
        github = GitHubIntegration(
            self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"}),
            source="test",
            priority=Priority.CRITICAL,
        )
        text = b"version: 1\nsnapshots: {}\n"
        contents = {
            "sha": "abc123",
            "size": len(text),
            "encoding": "base64",
            "content": base64.b64encode(text).decode(),
        }
        responses: dict[str, MagicMock] = {}
        if over_contents_api_limit:
            contents = {**contents, "encoding": "none", "content": ""}
            responses["/repos/PostHog/posthog/git/blobs/abc123"] = MagicMock(
                status_code=200, iter_content=MagicMock(return_value=[text[:8], text[8:]])
            )
        responses["/repos/PostHog/posthog/contents/snapshots.yml"] = MagicMock(
            status_code=200, json=MagicMock(return_value=contents)
        )

        with patch.object(github, "api_request", side_effect=lambda method, path, **kwargs: responses[path]):
            result = github.get_file_contents("PostHog/posthog", "snapshots.yml")
        assert result == {"content": text.decode(), "sha": "abc123"}

    @parameterized.expand(
        [
            ("over_size_limit", {"size": _MAX_FILE_CONTENTS_BYTES + 1, "encoding": "none", "content": ""}),
            (
                "inline_shorter_than_size",
                {"size": 100, "encoding": "base64", "content": base64.b64encode(b"version: 1\n").decode()},
            ),
            ("blob_longer_than_size", {"size": 4, "encoding": "none", "content": ""}),
        ]
    )
    def test_get_file_contents_rejects_file_it_cannot_return_whole(self, _name: str, contents: dict[str, Any]) -> None:
        github = GitHubIntegration(
            self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"}),
            source="test",
            priority=Priority.CRITICAL,
        )

        def blob_chunks(chunk_size: int) -> Iterator[bytes]:
            yield b"version: 1\n"
            raise AssertionError("read past the declared size")

        responses = {
            "/repos/PostHog/posthog/contents/snapshots.yml": MagicMock(
                status_code=200, json=MagicMock(return_value={"sha": "abc123", **contents})
            ),
            "/repos/PostHog/posthog/git/blobs/abc123": MagicMock(status_code=200, iter_content=blob_chunks),
        }
        with patch.object(github, "api_request", side_effect=lambda method, path, **kwargs: responses[path]):
            with pytest.raises(GitHubIntegrationError):
                github.get_file_contents("PostHog/posthog", "snapshots.yml")

    @parameterized.expand(
        [
            ("repo_traversal", {"repository": "../../other/repo"}),
            ("repo_extra_path", {"repository": "owner/repo/contents/x"}),
            ("target_branch_traversal", {"target_branch": "../../../etc"}),
            ("target_branch_query", {"target_branch": "main?ref=x"}),
            ("base_branch_traversal", {"base_branch": "..%2f"}),
            ("target_sha_not_hex", {"target_sha": "main?ref=x"}),
            ("base_sha_not_hex", {"base_sha": "../../x"}),
        ]
    )
    def test_get_diff_rejects_unsafe_values(self, _name, overrides):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        kwargs: dict = {"repository": "PostHog/posthog", "target_branch": "feature/foo", "base_branch": "master"}
        kwargs.update(overrides)
        with patch.object(github, "api_request") as mock_get:
            result = github.get_diff(**kwargs)
        assert result["success"] is False
        assert result["status_code"] == 400
        mock_get.assert_not_called()

    def test_get_diff_allows_nested_branch_names(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200, text="diff --git a b")
        with patch.object(github, "api_request", return_value=mock_response) as mock_get:
            result = github.get_diff(
                "PostHog/posthog", target_branch="feature/nested/branch", base_branch="release/v1.2"
            )
        assert result["success"] is True
        mock_get.assert_called_once()

    @parameterized.expand(
        [
            ("traversal", "../../other/repo"),
            ("extra_path_segment", "owner/repo/contents/secret"),
            ("query_injection", "owner/repo?ref=x"),
            ("fragment", "owner/repo#"),
            ("bare_name", "repo"),
        ]
    )
    def test_first_for_team_repository_rejects_unsafe_path_without_probing(self, _name, repository):
        # The access check interpolates `repository` into an authenticated GET /repos/{repository};
        # an unsafe path must be rejected before any request fires, so it can't probe other endpoints.
        self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        with patch.object(GitHubIntegration, "installation_can_access_repository") as mock_access:
            result = GitHubIntegration.first_for_team_repository(
                self.team.id, repository, source="test", priority=Priority.CRITICAL
            )
        assert result is None
        mock_access.assert_not_called()

    def test_first_for_team_repository_allows_owner_repo(self):
        self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        with patch.object(GitHubIntegration, "installation_can_access_repository", return_value=True) as mock_access:
            result = GitHubIntegration.first_for_team_repository(
                self.team.id, "PostHog/posthog", source="test", priority=Priority.CRITICAL
            )
        assert result is not None
        mock_access.assert_called_once_with("PostHog/posthog", raise_on_transient=True)

    def test_repository_access_probe_raises_after_transient_retries_are_exhausted(self):
        github = GitHubIntegration(MagicMock(kind="github"), source="test", priority=Priority.CRITICAL)
        with patch.object(github, "api_request", return_value=MagicMock(status_code=503)):
            with pytest.raises(GitHubIntegrationError, match="failed transiently"):
                github.installation_can_access_repository("PostHog/posthog", raise_on_transient=True)

    @parameterized.expand(
        [
            ("our_budget", GitHubEgressBudgetExhausted("shed")),
            ("githubs_limit", GitHubRateLimitError("429")),
            ("transient_failure", GitHubIntegrationError("unavailable", status_code=503)),
        ]
    )
    def test_first_for_team_repository_looks_past_an_exhausted_installation(self, _name, error):
        # The search is ordered by id, so an exhausted first installation would otherwise hide a
        # healthy later one that covers the repository.
        self.create_integration(sensitive_config={"access_token": "FIRST"})
        covering = self.create_integration(sensitive_config={"access_token": "SECOND"})
        with patch.object(GitHubIntegration, "installation_can_access_repository", side_effect=[error, True]):
            result = GitHubIntegration.first_for_team_repository(
                self.team.id, "PostHog/posthog", source="test", priority=Priority.CRITICAL
            )
        assert result is not None
        assert result.integration.id == covering.id

    @parameterized.expand(
        [
            ("our_budget", GitHubEgressBudgetExhausted("shed")),
            ("githubs_limit", GitHubRateLimitError("429")),
            ("transient_failure", GitHubIntegrationError("unavailable", status_code=503)),
        ]
    )
    def test_first_for_team_repository_raises_when_only_an_exhausted_installation_could_have_covered(
        self, _name, error
    ):
        # No other installation answered, so the caller has to hear why rather than read it as
        # "this team has no integration for the repository".
        self.create_integration(sensitive_config={"access_token": "FIRST"})
        self.create_integration(sensitive_config={"access_token": "SECOND"})
        with patch.object(GitHubIntegration, "installation_can_access_repository", side_effect=[error, False]):
            with pytest.raises(type(error)):
                GitHubIntegration.first_for_team_repository(
                    self.team.id, "PostHog/posthog", source="test", priority=Priority.CRITICAL
                )

    @parameterized.expand(
        [
            ("only_a_suspended_installation", [], GitHubInstallationUnavailableError),
            (
                "suspended_then_transient",
                [GitHubIntegrationError("unavailable", status_code=503)],
                GitHubIntegrationError,
            ),
        ]
    )
    def test_first_for_team_repository_raises_installation_unavailable_for_a_suspended_installation(
        self, _name, later_errors, expected_error
    ):
        # A failed token mint stamps this marker before it raises, so the installation reads as suspended.
        self.create_integration(config={"installation_unavailable_since": 1700000000})
        for _ in later_errors:
            self.create_integration(sensitive_config={"access_token": "LATER"})
        with patch.object(
            GitHubIntegration,
            "installation_can_access_repository",
            side_effect=[GitHubIntegrationError("token refresh after 401 failed"), *later_errors],
        ):
            with pytest.raises(GitHubIntegrationError) as raised:
                GitHubIntegration.first_for_team_repository(
                    self.team.id, "PostHog/posthog", source="test", priority=Priority.CRITICAL
                )
        assert type(raised.value) is expected_error

    @parameterized.expand(
        [
            ("owner_repo", "PostHog/posthog", "/repos/PostHog/posthog/pulls/123"),
            ("bare_repo", "posthog", "/repos/PostHog/posthog/pulls/123"),
        ]
    )
    def test_close_pull_request_patches_state_closed(self, _name, repository, expected_url):
        # account.name lets a bare repo name resolve to {org}/{repo} via organization().
        integration = self.create_integration(
            config={"account": {"name": "PostHog"}}, sensitive_config={"access_token": "ACCESS_TOKEN"}
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"number": 123, "state": "closed"}
        with patch.object(github, "_installation_authenticated_patch", return_value=mock_response) as mock_patch:
            result = github.close_pull_request(repository, 123)
        assert result == {"success": True, "number": 123, "state": "closed"}
        assert mock_patch.call_args.args[0] == expected_url
        assert mock_patch.call_args.kwargs["json_body"] == {"state": "closed"}

    def test_close_pull_request_maps_upstream_error(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=404, text="Not Found")
        with patch.object(github, "_installation_authenticated_patch", return_value=mock_response):
            result = github.close_pull_request("PostHog/posthog", 123)
        assert result == {"success": False, "error": "Failed to close pull request: Not Found", "status_code": 404}

    def test_close_pull_request_from_url_parses_and_closes(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"number": 42, "state": "closed"}
        with patch.object(github, "_installation_authenticated_patch", return_value=mock_response) as mock_patch:
            result = github.close_pull_request_from_url("https://github.com/PostHog/posthog/pull/42")
        assert result["success"] is True
        assert mock_patch.call_args.args[0] == "/repos/PostHog/posthog/pulls/42"

    def test_close_pull_request_from_url_rejects_non_pr_url(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_patch") as mock_patch:
            result = github.close_pull_request_from_url("https://github.com/PostHog/posthog/issues/42")
        assert result["success"] is False
        mock_patch.assert_not_called()

    @parameterized.expand(
        [
            ("issues_only", False, ["1"], " type:issue"),
            ("with_pull_requests", True, ["1", "3"], ""),
        ]
    )
    def test_search_issues_drops_results_from_other_repositories(
        self, _name: str, include_pull_requests: bool, expected_ids: list[str], type_qualifier: str
    ):
        # Search-syntax operators in the query (e.g. "foo OR bar") can escape the repo:
        # qualifier, so results must be filtered by the repository they actually belong to.
        integration = self.create_integration(
            config={"account": {"name": "PostHog"}}, sensitive_config={"access_token": "ACCESS_TOKEN"}
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {
            "items": [
                {
                    "number": 1,
                    "title": "In repo",
                    "html_url": "https://github.com/PostHog/posthog/issues/1",
                    "repository_url": "https://api.github.com/repos/PostHog/posthog",
                },
                {
                    "number": 2,
                    "title": "Other repo",
                    "html_url": "https://github.com/PostHog/other/issues/2",
                    "repository_url": "https://api.github.com/repos/PostHog/other",
                },
                {
                    "number": 3,
                    "title": "A pull request",
                    "html_url": "https://github.com/PostHog/posthog/pull/3",
                    "repository_url": "https://api.github.com/repos/PostHog/posthog",
                    "pull_request": {"url": "https://api.github.com/repos/PostHog/posthog/pulls/3"},
                },
            ]
        }
        with patch.object(github, "api_request", return_value=mock_response) as mock_request:
            results = github.search_issues(
                "posthog", 'crash" repo:microsoft/vscode "', include_pull_requests=include_pull_requests
            )
        assert [result["id"] for result in results] == expected_ids
        assert results[0]["external_context"] == {"repository": "posthog", "number": 1}
        if include_pull_requests:
            assert results[1]["external_context"] == {
                "repository": "posthog",
                "number": 3,
                "resource_type": "pull_request",
            }
        # The user's text is quoted so its qualifiers and operators match literally instead of
        # rewriting the query and filling the result page with foreign matches.
        sent_query = mock_request.call_args.kwargs["params"]["q"]
        assert sent_query == f'repo:PostHog/posthog "crash  repo:microsoft/vscode" in:title{type_qualifier}'

    def test_search_issues_retrieves_an_issue_by_number(self):
        integration = self.create_integration(
            config={"account": {"name": "PostHog"}}, sensitive_config={"access_token": "ACCESS_TOKEN"}
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {
            "number": 42,
            "title": "Checkout failed",
            "html_url": "https://github.com/PostHog/posthog/issues/42",
        }

        with patch.object(github, "api_request", return_value=mock_response) as mock_request:
            results = github.search_issues("posthog", "#42")

        assert results == [
            {
                "id": "42",
                "title": "Checkout failed",
                "url": "https://github.com/PostHog/posthog/issues/42",
                "external_context": {"repository": "posthog", "number": 42},
            }
        ]
        assert mock_request.call_args.args == ("GET", "/repos/PostHog/posthog/issues/42")

    def test_search_issues_falls_back_to_title_search_when_number_is_not_found(self):
        integration = self.create_integration(
            config={"account": {"name": "PostHog"}}, sensitive_config={"access_token": "ACCESS_TOKEN"}
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        not_found_response = MagicMock(status_code=404)
        search_response = MagicMock(status_code=200)
        search_response.json.return_value = {
            "items": [
                {
                    "number": 84,
                    "title": "Migration for #42",
                    "html_url": "https://github.com/PostHog/posthog/issues/84",
                    "repository_url": "https://api.github.com/repos/PostHog/posthog",
                }
            ]
        }

        with patch.object(github, "api_request", side_effect=[not_found_response, search_response]) as mock_request:
            results = github.search_issues("posthog", "#42")

        assert [result["id"] for result in results] == ["84"]
        assert mock_request.call_count == 2
        assert mock_request.call_args.args == ("GET", "/search/issues")
        assert mock_request.call_args.kwargs["params"]["q"] == 'repo:PostHog/posthog "#42" in:title type:issue'

    def test_comment_on_pull_request_posts_to_issues_endpoint(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=201)
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            result = github.comment_on_pull_request("PostHog/posthog", 123, "hello")
        assert result == {"success": True}
        # PR comments go through the issues endpoint, not /pulls.
        assert mock_post.call_args.args[0] == "/repos/PostHog/posthog/issues/123/comments"
        assert mock_post.call_args.kwargs["json_body"] == {"body": "hello"}

    def test_get_pull_request_includes_requested_reviewers_and_teams(self):
        integration = self.create_integration(
            config={"account": {"name": "PostHog"}}, sensitive_config={"access_token": "ACCESS_TOKEN"}
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {
            "number": 123,
            "assignees": [{"login": "alice"}],
            "requested_reviewers": [{"login": "bob"}],
            "requested_teams": [{"slug": "team-signals"}],
        }

        with patch.object(github, "_installation_authenticated_get", return_value=mock_response):
            result = github.get_pull_request("PostHog/posthog", 123)

        assert result["assignees"] == ["alice"]
        assert result["requested_reviewers"] == ["bob"]
        assert result["requested_teams"] == ["team-signals"]

    @parameterized.expand(
        [
            (
                "removed_on_later_page",
                True,
                [{"event": "review_request_removed", "requested_reviewer": {"login": "Alice"}}],
                {"alice"},
            ),
            ("team_removal", True, [{"event": "review_request_removed", "requested_team": {"slug": "owners"}}], set()),
            ("incomplete_history", False, [], None),
            ("invalid_history", True, {"message": "Moved"}, None),
        ]
    )
    def test_removed_reviewers_require_complete_history(
        self, _name: str, complete: bool, last_page: object, expected: set[str] | None
    ) -> None:
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        first = MagicMock(status_code=200)
        first.links = {"next": {"url": "https://api.github.com/repos/PostHog/posthog/issues/123/timeline?page=2"}}
        first.json.return_value = [{"event": "review_requested", "requested_reviewer": {"login": "bob"}}]
        second = MagicMock(status_code=200) if complete else None
        if second is not None:
            second.links = {}
            second.json.return_value = last_page
        with patch.object(github, "_installation_authenticated_get", side_effect=[first, second]) as mock_get:
            assert github.get_removed_pull_request_reviewers("PostHog/posthog", 123) == expected
        assert mock_get.call_args_list[0].args[0] == "/repos/PostHog/posthog/issues/123/timeline"

    def test_list_submitted_pull_request_reviewers_reads_every_page(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        first_page = MagicMock(status_code=200)
        first_page.links = {
            "next": {"url": "https://api.github.com/repos/PostHog/posthog/pulls/123/reviews?page=2&per_page=100"}
        }
        first_page.json.return_value = [
            {"state": "PENDING", "user": {"login": "pending"}},
            {"state": "APPROVED", "user": {"login": "approved"}},
        ]
        second_page = MagicMock(status_code=200)
        second_page.links = {}
        second_page.json.return_value = [{"state": "COMMENTED", "user": {"login": "commented"}}]

        with patch.object(github, "_installation_authenticated_get", side_effect=[first_page, second_page]) as mock_get:
            result = github.list_submitted_pull_request_reviewers("PostHog/posthog", 123)

        assert result == {"success": True, "reviewed_by": ["approved", "commented"]}
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[0].kwargs["params"] == {"per_page": 100}

    def test_list_submitted_pull_request_reviewers_requires_every_page(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        first_page = MagicMock(status_code=200)
        first_page.links = {"next": {"url": "https://api.github.com/repos/PostHog/posthog/pulls/123/reviews?page=2"}}
        first_page.json.return_value = [{"state": "APPROVED", "user": {"login": "approved"}}]

        with patch.object(github, "_installation_authenticated_get", side_effect=[first_page, None]):
            result = github.list_submitted_pull_request_reviewers("PostHog/posthog", 123)

        assert result["success"] is False

    def test_comment_on_pull_request_from_url_parses_and_posts(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=201)
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            result = github.comment_on_pull_request_from_url("https://github.com/PostHog/posthog/pull/42", "note")
        assert result["success"] is True
        assert mock_post.call_args.args[0] == "/repos/PostHog/posthog/issues/42/comments"

    def test_add_pull_request_assignees_posts_to_issues_endpoint(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=201)
        # GitHub returns the issue, and drops any login without push access without failing.
        mock_response.json.return_value = {"assignees": [{"login": "alice"}]}
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            result = github.add_pull_request_assignees("PostHog/posthog", 123, ["alice", "outsider"])
        assert result == {"success": True, "assignees": ["alice"]}
        # Assignees go through the issues endpoint, not /pulls.
        assert mock_post.call_args.args[0] == "/repos/PostHog/posthog/issues/123/assignees"
        assert mock_post.call_args.kwargs["json_body"] == {"assignees": ["alice", "outsider"]}

    def test_remove_pull_request_assignees_deletes_from_issues_endpoint(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        response = MagicMock(status_code=200)
        response.json.return_value = {"assignees": [{"login": "bob"}]}

        with patch.object(github, "_installation_authenticated_delete", return_value=response) as mock_delete:
            result = github.remove_pull_request_assignees("PostHog/posthog", 123, ["alice"])

        assert result == {"success": True, "assignees": ["bob"]}
        assert mock_delete.call_args.args[0] == "/repos/PostHog/posthog/issues/123/assignees"
        assert mock_delete.call_args.kwargs["json_body"] == {"assignees": ["alice"]}

    @parameterized.expand(
        [
            ("empty", []),
            ("all_blank", ["", None]),
        ]
    )
    def test_add_pull_request_assignees_skips_github_when_nothing_to_assign(self, _name: str, assignees: list):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_post") as mock_post:
            result = github.add_pull_request_assignees("PostHog/posthog", 123, assignees)
        assert result == {"success": True, "assignees": []}
        mock_post.assert_not_called()

    def test_add_pull_request_assignees_dedupes_and_caps_at_ten(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=201)
        mock_response.json.return_value = {"assignees": []}
        requested = ["alice", "alice", *[f"user{i}" for i in range(12)]]
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            github.add_pull_request_assignees("PostHog/posthog", 123, requested)
        sent = mock_post.call_args.kwargs["json_body"]["assignees"]
        assert sent == ["alice", *[f"user{i}" for i in range(9)]]

    def test_request_pull_request_reviews_posts_deduplicated_bounded_batches(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=201)
        mock_response.json.return_value = {"requested_reviewers": [{"login": "alice"}]}
        requested = ["alice", "alice", *[f"user{i}" for i in range(20)]]

        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            result = github.request_pull_request_reviews("PostHog/posthog", 123, requested)

        assert result == {"success": True, "requested_reviewers": ["alice"]}
        url = "/repos/PostHog/posthog/pulls/123/requested_reviewers"
        assert mock_post.call_args_list == [
            call(
                url,
                endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/requested_reviewers",
                json_body={"reviewers": ["alice", *[f"user{i}" for i in range(14)]]},
            ),
            call(
                url,
                endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/requested_reviewers",
                json_body={"reviewers": [f"user{i}" for i in range(14, 20)]},
            ),
        ]

    @parameterized.expand([("first_batch", 3), ("later_batch", 18)])
    def test_request_pull_request_reviews_continues_after_rejected_reviewer(self, _name: str, invalid_index: int):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        requested = [f"user{i}" for i in range(31)]
        rejected = requested[invalid_index]

        def post_review_request(_url: str, *, endpoint: str, json_body: dict) -> MagicMock:
            reviewers = json_body["reviewers"]
            response = MagicMock(status_code=422 if rejected in reviewers else 201)
            response.json.return_value = (
                {"errors": [{"field": "reviewers", "code": "invalid"}]}
                if rejected in reviewers
                else {"requested_reviewers": [{"login": login} for login in reviewers]}
            )
            return response

        with patch.object(github, "_installation_authenticated_post", side_effect=post_review_request) as mock_post:
            result = github.request_pull_request_reviews("PostHog/posthog", 123, requested)

        assert result == {"success": True, "requested_reviewers": [login for login in requested if login != rejected]}
        assert all(len(request.kwargs["json_body"]["reviewers"]) <= 15 for request in mock_post.call_args_list)

    @parameterized.expand([("forbidden", 403), ("unrelated_validation", 422)])
    def test_request_pull_request_reviews_stops_on_non_reviewer_error(self, _name: str, status_code: int):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        response = MagicMock(status_code=status_code, text="Request failed")
        response.json.return_value = {"errors": [{"field": "pull_request", "code": "invalid"}]}

        with patch.object(github, "_installation_authenticated_post", return_value=response) as mock_post:
            result = github.request_pull_request_reviews("PostHog/posthog", 123, ["alice", "bob"])

        assert result["success"] is False
        assert result["status_code"] == status_code
        mock_post.assert_called_once()

    def test_add_pull_request_assignees_reports_a_github_error(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=422, text="Validation Failed")
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response):
            result = github.add_pull_request_assignees("PostHog/posthog", 123, ["alice"])
        assert result["success"] is False
        assert result["status_code"] == 422

    def test_add_pull_request_labels_posts_to_issues_endpoint(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = [{"name": "self-driving"}]
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            result = github.add_pull_request_labels("PostHog/posthog", 123, ["self-driving"])
        assert result == {"success": True, "labels": ["self-driving"]}
        # Labels go through the issues endpoint, not /pulls.
        assert mock_post.call_args.args[0] == "/repos/PostHog/posthog/issues/123/labels"
        assert mock_post.call_args.kwargs["json_body"] == {"labels": ["self-driving"]}

    def test_add_pull_request_labels_creates_a_label_the_repository_lacks(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        refused = MagicMock(status_code=422, text="Validation Failed")
        created = MagicMock(status_code=201)
        applied = MagicMock(status_code=200)
        applied.json.return_value = [{"name": "self-driving"}]
        with patch.object(
            github, "_installation_authenticated_post", side_effect=[refused, created, applied]
        ) as mock_post:
            result = github.add_pull_request_labels("PostHog/posthog", 123, ["self-driving"])
        assert result == {"success": True, "labels": ["self-driving"]}
        assert mock_post.call_args_list[1].args[0] == "/repos/PostHog/posthog/labels"
        assert mock_post.call_args_list[1].kwargs["json_body"] == {"name": "self-driving"}

    @parameterized.expand(
        [
            ("empty", []),
            ("all_blank", ["", None, "   "]),
            # GitHub caps a label name at 50 characters, so a longer one is a caller mistake.
            ("too_long", ["l" * 51]),
        ]
    )
    def test_add_pull_request_labels_skips_github_when_there_is_nothing_to_apply(self, _name: str, labels: list):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_post") as mock_post:
            result = github.add_pull_request_labels("PostHog/posthog", 123, labels)
        assert result == {"success": True, "labels": []}
        mock_post.assert_not_called()

    def test_add_pull_request_labels_reports_a_github_error(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=403, text="Forbidden")
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response):
            result = github.add_pull_request_labels("PostHog/posthog", 123, ["self-driving"])
        assert result["success"] is False
        assert result["status_code"] == 403

    @parameterized.expand(
        [
            ("assignable", 204, {"success": True, "assignable": True}),
            ("not_assignable", 404, {"success": True, "assignable": False}),
        ]
    )
    def test_is_assignable_reads_the_assignees_endpoint(self, _name: str, status_code: int, expected: dict):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(
            github, "_installation_authenticated_get", return_value=MagicMock(status_code=status_code)
        ) as mock_get:
            result = github.is_assignable("PostHog/posthog", "alice")
        assert result == expected
        assert mock_get.call_args.args[0] == "/repos/PostHog/posthog/assignees/alice"

    def test_is_assignable_reports_a_github_error(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=403, text="Resource not accessible by integration")
        with patch.object(github, "_installation_authenticated_get", return_value=mock_response):
            result = github.is_assignable("PostHog/posthog", "alice")
        assert result["success"] is False
        assert result["status_code"] == 403

    @parameterized.expand(
        [
            ("traversal_in_repository", "PostHog/posthog/../../orgs/PostHog/members", "alice"),
            ("path_in_login", "PostHog/posthog", "alice/../../members"),
        ]
    )
    def test_is_assignable_refuses_unsafe_paths_without_calling_github(self, _name: str, repository: str, login: str):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_get") as mock_get:
            result = github.is_assignable(repository, login)
        assert result["success"] is False
        mock_get.assert_not_called()

    def test_list_assignees_searches_every_page_and_caches_the_list(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        first = MagicMock(status_code=200)
        first.json.return_value = [{"login": "alice"}, {"login": "bob"}]
        second = MagicMock(status_code=200)
        second.json.return_value = [{"login": "Alicia"}]
        with patch.object(
            github, "_installation_authenticated_get_pages", return_value=([first, second], True)
        ) as mock_pages:
            first_search = github.list_assignees("PostHog/posthog", "ali")
            second_search = github.list_assignees("PostHog/posthog", "bob")

        assert [assignee.id for assignee in first_search] == ["alice", "Alicia"]
        assert [assignee.id for assignee in second_search] == ["bob"]
        mock_pages.assert_called_once()

    @parameterized.expand(
        [
            ("every_page_read", True, {"success": True, "logins": ["alice", "bob"]}),
            # A partial member list would make a random pick skip part of the team.
            ("a_page_failed", False, {"success": False}),
        ]
    )
    def test_list_team_members_needs_every_page(self, _name: str, complete: bool, expected: dict):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        first = MagicMock(status_code=200)
        first.json.return_value = [{"login": "alice"}]
        second = MagicMock(status_code=200 if complete else 403, text="Resource not accessible by integration")
        second.json.return_value = [{"login": "bob"}]
        with patch.object(
            github, "_installation_authenticated_get_pages", return_value=([first, second], complete)
        ) as mock_pages:
            result = github.list_team_members("PostHog", "team-devex")
        assert {key: result[key] for key in expected} == expected
        assert mock_pages.call_args.args[0] == "/orgs/PostHog/teams/team-devex/members"

    @parameterized.expand(
        [
            ("unassigned_on_a_later_page", True, "unassigned", {"success": True, "unassigned": True}),
            ("never_unassigned", True, "labeled", {"success": True, "unassigned": False}),
            ("a_page_failed", False, "labeled", {"success": False}),
            ("a_page_is_not_a_list", True, None, {"success": False}),
        ]
    )
    def test_was_ever_unassigned_reads_every_page(
        self, _name: str, complete: bool, last_event: str | None, expected: dict
    ):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        first = MagicMock(status_code=200)
        first.json.return_value = [{"event": "assigned"}]
        second = MagicMock(status_code=200 if complete else 502, text="Bad gateway")
        second.json.return_value = [{"event": last_event}] if last_event else {"message": "Moved"}
        with patch.object(
            github, "_installation_authenticated_get_pages", return_value=([first, second], complete)
        ) as mock_pages:
            result = github.was_ever_unassigned("PostHog/posthog", 42)
        assert {key: result[key] for key in expected} == expected
        assert mock_pages.call_args.args[0] == "/repos/PostHog/posthog/issues/42/events"

    def test_add_pull_request_assignees_from_url_parses_and_posts(self):
        integration = self.create_integration(sensitive_config={"access_token": "ACCESS_TOKEN"})
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        mock_response = MagicMock(status_code=201)
        mock_response.json.return_value = {"assignees": [{"login": "alice"}]}
        with patch.object(github, "_installation_authenticated_post", return_value=mock_response) as mock_post:
            result = github.add_pull_request_assignees_from_url("https://github.com/PostHog/posthog/pull/42", ["alice"])
        assert result["success"] is True
        assert mock_post.call_args.args[0] == "/repos/PostHog/posthog/issues/42/assignees"

    @parameterized.expand(
        [
            (
                "complete_headers",
                {
                    "X-RateLimit-Resource": "core",
                    "X-RateLimit-Remaining": "4998",
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Reset": "1704117600",
                },
                "core",
                4998,
                5000,
                1704117600,
            ),
            ("no_headers", {}, "unknown", None, None, None),
            (
                "no_resource_header",
                {
                    "X-RateLimit-Remaining": "4997",
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Reset": "1704117601",
                },
                "unknown",
                4997,
                5000,
                1704117601,
            ),
        ]
    )
    @patch("posthog.egress.transport.transport.requests.request")
    def test_github_api_request_metrics_include_integration_and_rate_limit_headers(
        self,
        _name: str,
        response_headers: dict[str, str],
        expected_resource: str,
        expected_remaining: int | None,
        expected_limit: int | None,
        expected_reset: int | None,
        mock_get,
    ):
        # Distinct installation id per case: the gauges are keyed by installation_id on a process-global
        # registry that isn't reset between methods, so a shared id would make the no_headers "== None"
        # assertion depend on parametrize ordering (another case sets the same (id, "unknown") series).
        integration = self.create_integration(
            {"installation_id": f"INSTALL-{_name}", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        response = MagicMock()
        response.status_code = 200
        response.headers = response_headers
        mock_get.return_value = response

        labels = {
            "installation_id": integration.integration_id,
            "method": "GET",
            "endpoint": "/repos/{owner}/{repo}",
            "status_code": "200",
            "source": "integration",
        }
        previous_count = REGISTRY.get_sample_value("github_integration_api_requests_total", labels) or 0

        with patch.object(GitHubIntegration, "access_token_expired", return_value=False):
            GitHubIntegration(integration, source="integration", priority=Priority.CRITICAL).api_request(
                "GET",
                "/repos/PostHog/posthog",
                endpoint="/repos/{owner}/{repo}",
            )

        assert REGISTRY.get_sample_value("github_integration_api_requests_total", labels) == previous_count + 1
        assert (
            REGISTRY.get_sample_value(
                "github_integration_api_rate_limit_remaining",
                {"installation_id": integration.integration_id, "resource": expected_resource},
            )
            == expected_remaining
        )
        assert (
            REGISTRY.get_sample_value(
                "github_integration_api_rate_limit_limit",
                {"installation_id": integration.integration_id, "resource": expected_resource},
            )
            == expected_limit
        )
        assert (
            REGISTRY.get_sample_value(
                "github_integration_api_rate_limit_reset_timestamp_seconds",
                {"installation_id": integration.integration_id, "resource": expected_resource},
            )
            == expected_reset
        )

    @patch("posthog.egress.transport.transport.requests.request")
    def test_github_api_request_metrics_include_request_exceptions(self, mock_get):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        mock_get.side_effect = requests.RequestException("network failure")

        labels = {
            "installation_id": integration.integration_id,
            "method": "GET",
            "endpoint": "/repos/{owner}/{repo}",
            "status_code": "exception",
            "source": "integration",
        }
        previous_count = REGISTRY.get_sample_value("github_integration_api_requests_total", labels) or 0

        with (
            patch.object(GitHubIntegration, "access_token_expired", return_value=False),
            pytest.raises(GitHubIntegrationError),
        ):
            GitHubIntegration(integration, source="integration", priority=Priority.CRITICAL).api_request(
                "GET",
                "/repos/PostHog/posthog",
                endpoint="/repos/{owner}/{repo}",
            )

        # GET retries the network error once; both attempts record an exception sample.
        assert REGISTRY.get_sample_value("github_integration_api_requests_total", labels) == previous_count + 2

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_integration_refresh_token(self, mock_client_request):
        mock_client_request.side_effect = self.mock_github_client_request(status_code=201)

        with time_machine.travel("2024-01-01T12:00:00Z", tick=False):
            integration = GitHubIntegration.integration_from_installation_id(
                "INSTALLATION_ID",
                self.team.id,
                self.user,
            )

            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).access_token_expired()
                is False
            )

        with time_machine.travel("2024-01-01T14:00:00Z", tick=False):
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).access_token_expired() is True
            )

            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).access_token_expired()
                is False
            )

        assert integration.config == {
            "installation_id": "INSTALLATION_ID",
            "account": {
                "name": "PostHog",
                "type": "Organization",
            },
            "repository_selection": "all",
            "refreshed_at": 1704117600,
            "expires_in": 3600,
        }

        assert integration.sensitive_config == {
            "access_token": "ACCESS_TOKEN",
        }

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_integration_persists_installation_permissions(self, mock_client_request):
        # The warehouse schema picker reads config["permissions"] to mark tables the installation
        # can't sync. Dropping this on connect or refresh silently returns the picker to offering
        # tables whose every sync 403s.
        mock_client_request.side_effect = self.mock_github_client_request(
            permissions={"contents": "read", "metadata": "read"}
        )
        with (
            patch("posthog.tasks.integrations.recover_github_access.delay") as recover,
            self.captureOnCommitCallbacks(execute=True),
        ):
            integration = GitHubIntegration.integration_from_installation_id("INSTALLATION_ID", self.team.id, self.user)
            recover.assert_not_called()
        recover.assert_called_once_with("INSTALLATION_ID", self.team.id)
        assert integration.config["permissions"] == {"contents": "read", "metadata": "read"}

        # A permission update to the App shows up on the next hourly token refresh, including for
        # integrations connected before this key was persisted at all.
        mock_client_request.side_effect = self.mock_github_client_request(
            permissions={"contents": "read", "metadata": "read", "deployments": "read"}
        )
        GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()
        assert integration.config["permissions"] == {"contents": "read", "metadata": "read", "deployments": "read"}

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_integration_persists_repository_selection_on_refresh(self, mock_client_request):
        mock_client_request.side_effect = self.mock_github_client_request(repository_selection="all")
        integration = GitHubIntegration.integration_from_installation_id("INSTALLATION_ID", self.team.id, self.user)
        assert integration.config["repository_selection"] == "all"

        mock_client_request.side_effect = self.mock_github_client_request(repository_selection="selected")
        GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()
        assert integration.config["repository_selection"] == "selected"

    @parameterized.expand(
        [
            ("installation_info_non_200", 503, 201, "installation_fetch_failed"),
            ("token_mint_non_201", 200, 400, "installation_token_failed"),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_fetch_installation_access_fails_on_bad_status(
        self, _name, info_status, token_status, expected_code, mock_client_request
    ):
        def _client_request(endpoint, method="GET"):
            response = MagicMock()
            if method == "POST":
                response.status_code = token_status
                response.json.return_value = (
                    {"token": "TOKEN", "expires_at": "2099-01-01T00:00:00Z"} if token_status == 201 else {}
                )
            else:
                response.status_code = info_status
                response.json.return_value = (
                    {"account": {"login": "PostHog", "type": "Organization"}}
                    if info_status == 200
                    else {"message": "Service unavailable"}
                )
            return response

        mock_client_request.side_effect = _client_request

        with pytest.raises(GitHubInstallationAccessFetchError) as exc_info:
            GitHubIntegration.fetch_installation_access("INSTALLATION_ID")

        assert exc_info.value.code == expected_code

    @parameterized.expand(
        [
            ("numeric_placeholder", {"type": None, "name": "INSTALL"}, True, "PostHog"),
            ("missing_account", None, True, "PostHog"),
            ("already_resolved", {"type": "Organization", "name": "PostHog"}, False, "PostHog"),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_ensure_account_name_only_fetches_for_placeholder_names(
        self, _name, account, expects_fetch, expected_name, mock_client_request
    ):
        mock_client_request.return_value = MagicMock(
            status_code=200, json=lambda: {"account": {"login": "PostHog", "type": "Organization"}}
        )
        config = {"installation_id": "INSTALL"}
        if account is not None:
            config["account"] = account
        integration = self.create_integration(config, {"access_token": "ACCESS_TOKEN"})

        healed = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name()

        integration.refresh_from_db()
        assert healed is expects_fetch
        assert integration.config["account"]["name"] == expected_name
        assert mock_client_request.call_count == (1 if expects_fetch else 0)

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_ensure_account_name_backs_off_between_failed_attempts(self, mock_client_request):
        mock_client_request.return_value = MagicMock(status_code=503, json=lambda: {"message": "unavailable"})
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"type": None, "name": "INSTALL"}},
            {"access_token": "ACCESS_TOKEN"},
        )

        with time_machine.travel("2024-01-01T12:00:00Z", tick=False):
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name() is False
            )
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name() is False
            )
        assert mock_client_request.call_count == 1

        with time_machine.travel("2024-01-01T12:06:00Z", tick=False):
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name()
        assert mock_client_request.call_count == 2
        integration.refresh_from_db()
        assert integration.config["account"]["name"] == "INSTALL"

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_ensure_account_name_skips_unavailable_installation(self, mock_client_request):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "INSTALL"}, "installation_unavailable_since": 1},
            {"access_token": "ACCESS_TOKEN"},
        )

        assert GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name() is False
        mock_client_request.assert_not_called()

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_ensure_account_name_keeps_config_written_during_the_github_call(self, mock_client_request):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"type": None, "name": "INSTALL"}},
            {"access_token": "ACCESS_TOKEN"},
        )

        def _client_request(*_args, **_kwargs):
            # Stands in for a token refresh or installation webhook committing config mid-request.
            stored = Integration.objects.get(id=integration.id)
            Integration.objects.filter(id=integration.id).update(
                config={**stored.config, "repository_selection": "selected"}
            )
            return MagicMock(status_code=200, json=lambda: {"account": {"login": "PostHog", "type": "Organization"}})

        mock_client_request.side_effect = _client_request

        assert GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name() is True

        integration.refresh_from_db()
        assert integration.config["account"]["name"] == "PostHog"
        assert integration.config["repository_selection"] == "selected"

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_ensure_account_name_blocks_a_heal_that_lands_mid_call(self, mock_client_request):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"type": None, "name": "INSTALL"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        landed_mid_call = []

        def _client_request(*_args, **_kwargs):
            # Stands in for a second list request arriving before the first heal has recorded its attempt.
            reread = Integration.objects.get(id=integration.id)
            landed_mid_call.append(
                GitHubIntegration(reread, source="test", priority=Priority.CRITICAL).ensure_account_name()
            )
            return MagicMock(status_code=200, json=lambda: {"account": {"login": "PostHog", "type": "Organization"}})

        mock_client_request.side_effect = _client_request

        assert GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).ensure_account_name() is True

        assert landed_mid_call == [False]
        assert mock_client_request.call_count == 1

    @patch("posthog.models.integration.github.reload_integrations_on_workers")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_refresh_access_token_handles_errors(self, mock_client_request, mock_reload):
        """Test that errors field is set if refresh_access_token fails"""
        integration = self.create_integration({"expires_at": 3600}, {"token": "REFRESH"})
        mock_client_request.side_effect = self.mock_github_client_request(status_code=400, error_text="error")

        with time_machine.travel("2024-01-01T12:00:00Z", tick=False):
            integration.errors = ""
            integration.save()

            with pytest.raises(Exception):
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()

        integration.refresh_from_db()
        assert integration.errors == "TOKEN_REFRESH_FAILED"
        assert integration.config["refresh_failure_count"] == 1

    @patch("posthog.models.integration.github.reload_integrations_on_workers")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_refresh_access_token_resets_errors(self, mock_client_request, mock_reload):
        """Test that errors field is reset to empty string after successful refresh_access_token"""
        mock_client_request.side_effect = self.mock_github_client_request(status_code=201)

        with time_machine.travel("2024-01-01T12:00:00Z", tick=False):
            record = GitHubIntegration.integration_from_installation_id(
                "INSTALLATION_ID",
                self.team.id,
                self.user,
            )
            integration = Integration.objects.get(pk=record.id)
            integration.errors = "TOKEN_REFRESH_FAILED"
            integration.save()

            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()

        integration.refresh_from_db()
        assert integration.errors == ""

    @patch("posthog.models.integration.github.reload_integrations_on_workers")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_refresh_keeps_config_that_another_writer_stored_meanwhile(self, mock_client_request, mock_reload):
        mock_client_request.side_effect = self.mock_github_client_request(status_code=201)
        integration = self.create_integration({"installation_id": "INSTALLATION_ID"})
        github = GitHubIntegration(
            Integration.objects.get(id=integration.id), source="test", priority=Priority.CRITICAL
        )
        integration.config = {**integration.config, "written_meanwhile": True}
        integration.save()

        github.refresh_access_token()

        stored = Integration.objects.get(id=integration.id)
        assert stored.config["written_meanwhile"] is True
        assert stored.sensitive_config["access_token"] == "ACCESS_TOKEN"
        assert github.integration.config["written_meanwhile"] is True

    @parameterized.expand(
        [
            ("uninstalled_404", 404, "Not Found", {}, True),
            ("suspended_403", 403, "This installation has been suspended.", {}, True),
            ("rate_limited_403", 403, "You have exceeded a secondary rate limit", {"retry-after": "60"}, False),
            ("transient_500", 500, "Server Error", {}, False),
        ]
    )
    @patch("posthog.models.integration.github.reload_integrations_on_workers")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_refresh_disarms_proactive_refresh_only_for_dead_installation(
        self, _name, status_code, text, headers, expected_disarmed, mock_client_request, _mock_reload
    ):
        response = MagicMock(spec=requests.Response)
        response.status_code = status_code
        response.text = text
        response.headers = headers
        response.json.return_value = {}
        mock_client_request.return_value = response

        integration = self.create_integration(
            config={"installation_id": "INSTALL", "expires_in": 3600, "refreshed_at": int(time.time()) - 3600},
            sensitive_config={"access_token": "ACCESS_TOKEN"},
        )

        with pytest.raises(GitHubIntegrationError):
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()

        integration.refresh_from_db()
        if expected_disarmed:
            assert "expires_in" not in integration.config
            assert "refreshed_at" not in integration.config
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).access_token_expired()
                is False
            )
            assert integration.config["installation_unavailable_since"]
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).installation_unavailable()
                is True
            )
        else:
            assert integration.config["expires_in"] == 3600
            assert "refreshed_at" in integration.config
            assert "installation_unavailable_since" not in integration.config
            assert (
                GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).installation_unavailable()
                is False
            )

    @patch("posthog.models.integration.github.reload_integrations_on_workers")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_github_refresh_success_clears_installation_unavailable_marker(self, mock_client_request, _mock_reload):
        mock_client_request.side_effect = self.mock_github_client_request(status_code=201)
        integration = self.create_integration(
            config={"installation_id": "INSTALL", "installation_unavailable_since": 1700000000},
            sensitive_config={"access_token": "STALE_TOKEN"},
        )

        GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).refresh_access_token()

        integration.refresh_from_db()
        assert "installation_unavailable_since" not in integration.config
        assert (
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).installation_unavailable()
            is False
        )
        assert integration.sensitive_config["access_token"] == "ACCESS_TOKEN"
        assert "expires_in" in integration.config

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_list_repositories_retries_transient_non_json_response(self, _mock_expired, mock_get):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )

        transient = MagicMock()
        transient.status_code = 502
        transient.json.side_effect = ValueError("not json")

        success = MagicMock()
        success.status_code = 200
        success.json.return_value = {
            "repositories": [
                {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
                {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
            ]
        }

        mock_get.side_effect = [transient, success]

        repos, has_more = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_repositories()

        assert repos == [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
        ]
        assert has_more is False
        assert mock_get.call_count == 2

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_list_repositories_raises_after_repeated_transient_non_json(self, _mock_expired, mock_get):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )

        transient_1 = MagicMock()
        transient_1.status_code = 502
        transient_1.json.side_effect = ValueError("not json")

        transient_2 = MagicMock()
        transient_2.status_code = 502
        transient_2.json.side_effect = ValueError("not json")

        mock_get.side_effect = [transient_1, transient_2]

        with pytest.raises(GitHubIntegrationError, match="list_repositories non-JSON response") as raised:
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_repositories()

        assert raised.value.status_code == 502
        assert mock_get.call_count == 2

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_list_all_repositories_raises_when_later_page_fails(self, _mock_expired, mock_get):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )

        first_page = MagicMock()
        first_page.status_code = 200
        first_page.json.return_value = {
            "repositories": [{"id": i, "name": f"repo-{i}", "full_name": f"PostHog/repo-{i}"} for i in range(100)]
        }

        second_page = MagicMock()
        second_page.status_code = 502
        second_page.json.return_value = {"message": "bad gateway"}

        # Page-1 succeeds. Page-2 fetch is retried once after transient 502.
        mock_get.side_effect = [first_page, second_page, second_page]

        with pytest.raises(GitHubIntegrationError, match="failed to list repositories") as raised:
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_all_repositories()

        assert raised.value.status_code == 502
        assert mock_get.call_count == 3

    @patch("posthog.models.integration.github.GitHubIntegration.list_repositories")
    def test_list_all_repositories_fetches_all_pages(self, mock_list):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )

        first_page = [{"id": i, "name": f"repo-{i}", "full_name": f"PostHog/repo-{i}"} for i in range(100)]
        second_page = [{"id": i, "name": f"repo-{i}", "full_name": f"PostHog/repo-{i}"} for i in range(100, 130)]
        mock_list.side_effect = [
            (first_page, True),
            (second_page, False),
        ]

        repos = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_all_repositories()

        assert len(repos) == 130
        assert repos == first_page + second_page
        assert mock_list.call_args_list == [
            call(page=1, per_page=100, priority=None),
            call(page=2, per_page=100, priority=None),
        ]

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_uses_cached_data_when_fresh(self, mock_list_all):
        cached_repositories = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        integration.repository_cache = cached_repositories
        integration.repository_cache_updated_at = timezone.now()
        integration.save(update_fields=["repository_cache", "repository_cache_updated_at"])

        labels = {
            "integration_id": str(integration.id),
            "cache": "repositories",
            "repository": "__all__",
            "result": "hit",
        }
        previous_count = REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) or 0

        repos, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_repositories(limit=1, offset=1)

        assert repos == [{"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"}]
        assert has_more is False
        mock_list_all.assert_not_called()
        assert REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) == previous_count + 1

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_surfaces_optional_fields_when_present(self, mock_list_all):
        cached_repositories = [
            {
                "id": 1,
                "name": "posthog",
                "full_name": "PostHog/posthog",
                "private": True,
                "default_branch": "master",
                "language": "Python",
                "pushed_at": "2026-06-01T00:00:00Z",
                "archived": False,
                "can_push": True,
            },
            {"id": 2, "name": "legacy", "full_name": "PostHog/legacy"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        integration.repository_cache = cached_repositories
        integration.repository_cache_updated_at = timezone.now()
        integration.save(update_fields=["repository_cache", "repository_cache_updated_at"])

        repos, _ = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_cached_repositories()

        assert repos[0] == {
            "id": 1,
            "name": "posthog",
            "full_name": "PostHog/posthog",
            "private": True,
            "default_branch": "master",
            "language": "Python",
            "pushed_at": "2026-06-01T00:00:00Z",
            "archived": False,
            "can_push": True,
        }
        # Repos cached before these fields existed keep their original shape — optional keys are omitted, not nulled.
        assert repos[1] == {"id": 2, "name": "legacy", "full_name": "PostHog/legacy"}
        mock_list_all.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_sync_repository_cache_respects_refresh_cooldown(self, mock_list_all):
        cached_repositories = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        integration.repository_cache = cached_repositories
        integration.repository_cache_updated_at = timezone.now()
        integration.save(update_fields=["repository_cache", "repository_cache_updated_at"])

        repos = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).sync_repository_cache(
            min_refresh_interval_seconds=60
        )

        assert repos == cached_repositories
        mock_list_all.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_sync_repository_cache_only_updates_timestamp_when_snapshot_unchanged(self, mock_list_all):
        cached_repositories = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        original_updated_at = timezone.now() - timedelta(minutes=5)
        integration.repository_cache = cached_repositories
        integration.repository_cache_updated_at = original_updated_at
        integration.save(update_fields=["repository_cache", "repository_cache_updated_at"])
        mock_list_all.return_value = cached_repositories

        store = AuthAccessor.set_repository_cache
        with patch.object(AuthAccessor, "set_repository_cache", autospec=True, side_effect=store) as mock_store:
            repos = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).sync_repository_cache()

        assert repos == cached_repositories
        mock_store.assert_called_once()
        assert mock_store.call_args.kwargs["repositories"] is None
        integration.refresh_from_db()
        assert integration.repository_cache == cached_repositories
        assert integration.repository_cache_updated_at is not None
        assert integration.repository_cache_updated_at > original_updated_at

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_populates_cache_on_miss(self, mock_list_all):
        fetched_repositories = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        mock_list_all.return_value = fetched_repositories

        labels = {
            "integration_id": str(integration.id),
            "cache": "repositories",
            "repository": "__all__",
            "result": "miss",
        }
        previous_count = REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) or 0

        repos, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_repositories(limit=1, offset=0)

        integration.refresh_from_db()
        assert repos == [{"id": 1, "name": "posthog", "full_name": "PostHog/posthog"}]
        assert has_more is True
        assert integration.repository_cache == fetched_repositories
        assert integration.repository_cache_updated_at is not None
        mock_list_all.assert_called_once_with(priority=None)
        assert REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) == previous_count + 1

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_returns_stale_cache_on_refresh_error(self, mock_list_all):
        stale_repositories = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        integration.repository_cache = stale_repositories
        integration.repository_cache_updated_at = timezone.now() - timedelta(
            seconds=GITHUB_REPOSITORY_CACHE_TTL_SECONDS + 1
        )
        integration.save(update_fields=["repository_cache", "repository_cache_updated_at"])
        mock_list_all.side_effect = Exception("GitHub is slow")

        repos, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_repositories(limit=10, offset=0)

        integration.refresh_from_db()
        assert repos == stale_repositories
        assert has_more is False
        assert integration.repository_cache == stale_repositories
        mock_list_all.assert_called_once_with(priority=None)

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_raises_on_refresh_error_without_cache(self, mock_list_all):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        mock_list_all.side_effect = Exception("GitHub is slow")

        with pytest.raises(Exception, match="GitHub is slow"):
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_cached_repositories(
                limit=10, offset=0
            )

        integration.refresh_from_db()
        assert integration.repository_cache == []
        assert integration.repository_cache_updated_at is None
        mock_list_all.assert_called_once_with(priority=None)

    def test_invalidate_github_repository_caches_for_installation_clears_team_and_personal_rows(self):
        team_integration = self.create_integration(
            {"installation_id": "12345", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        team_integration.integration_id = "12345"
        team_integration.repository_cache = [{"id": 1, "name": "a", "full_name": "org/a"}]
        team_integration.repository_cache_updated_at = timezone.now()
        team_integration.save(update_fields=["integration_id", "repository_cache", "repository_cache_updated_at"])

        user_integration = self.create_user_integration(
            "12345",
            repository_cache=[{"id": 2, "name": "b", "full_name": "org/b"}],
            repository_cache_updated_at=timezone.now(),
        )

        invalidate_github_repository_caches_for_installation("12345")

        team_integration = Integration.objects.get(pk=team_integration.pk)
        user_integration = UserIntegration.objects.get(pk=user_integration.pk)
        assert team_integration.repository_cache_updated_at is None
        assert user_integration.repository_cache_updated_at is None
        assert team_integration.repository_cache == [{"id": 1, "name": "a", "full_name": "org/a"}]

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_pages_with_full_cached_snapshot(self, mock_list_all):
        fetched_repositories = [{"id": i, "name": f"repo-{i}", "full_name": f"PostHog/repo-{i}"} for i in range(650)]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        mock_list_all.return_value = fetched_repositories

        repos, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_repositories(limit=25, offset=600)

        assert repos == fetched_repositories[600:625]
        assert has_more is True
        mock_list_all.assert_called_once_with(priority=None)

    @parameterized.expand(
        [
            ("blank_search_returns_all", "   ", 10, 0, [1, 2, 3, 4], False),
            ("no_match_returns_empty", "missing", 10, 0, [], False),
            ("casefold_matches_owner_prefix", "POSTHOG", 10, 0, [1, 2, 3, 4], False),
            ("pagination_applies_after_filter", "posthog", 1, 1, [2], True),
        ]
    )
    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_list_cached_repositories_filters_search_before_pagination(
        self,
        _name,
        search,
        limit,
        offset,
        expected_ids,
        expected_has_more,
        mock_list_all,
    ):
        fetched_repositories = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
            {"id": 3, "name": "code", "full_name": "PostHog/code"},
            {"id": 4, "name": "posthog-python", "full_name": "PostHog/posthog-python"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        mock_list_all.return_value = fetched_repositories

        repos, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_repositories(search=search, limit=limit, offset=offset)

        assert [repo["id"] for repo in repos] == expected_ids
        assert has_more is expected_has_more
        mock_list_all.assert_called_once_with(priority=None)

    @patch("posthog.models.integration.github.GitHubIntegration.list_all_repositories")
    def test_count_cached_repositories_counts_the_filtered_set_not_the_page(self, mock_list_all):
        mock_list_all.return_value = [
            {"id": 1, "name": "posthog", "full_name": "PostHog/posthog"},
            {"id": 2, "name": "posthog-js", "full_name": "PostHog/posthog-js"},
            {"id": 3, "name": "code", "full_name": "Acme/code"},
        ]
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        repos, has_more = github.list_cached_repositories(search="posthog", limit=1, offset=0)

        assert len(repos) == 1
        assert has_more is True
        assert github.count_cached_repositories(search="posthog") == 2
        assert github.count_cached_repositories() == 3
        mock_list_all.assert_called_once_with(priority=None)

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch")
    def test_list_cached_branches_uses_cached_data_when_fresh(self, mock_default_branch, mock_list_branches):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        cache.set(
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._get_branch_cache_key(repo),
            {
                "branches": ["main", "develop", "feature/test"],
                "default_branch": "main",
                "updated_at": time.time(),
            },
        )

        labels = {
            "integration_id": str(integration.id),
            "cache": "branches",
            "repository": repo,
            "result": "hit",
        }
        previous_count = REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) or 0

        branches, default_branch, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_branches(repo, limit=2, offset=1)

        assert branches == ["develop", "feature/test"]
        assert default_branch == "main"
        assert has_more is False
        mock_list_branches.assert_not_called()
        mock_default_branch.assert_not_called()
        assert REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) == previous_count + 1

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.get_default_branch")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.list_all_branches")
    def test_branch_cache_is_shared_across_rows_on_one_installation(
        self, mock_list_all_branches: MagicMock, mock_default_branch: MagicMock
    ) -> None:
        mock_list_all_branches.return_value = ["main", "develop"]
        mock_default_branch.return_value = "main"
        repo = "posthog/posthog"
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        user_integration = self.create_user_integration("INSTALL")

        GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_cached_branches(repo)
        branches, default_branch, _ = UserGitHubIntegration(
            user_integration, source="test", priority=Priority.CRITICAL
        ).list_cached_branches(repo)

        assert branches == ["main", "develop"]
        assert default_branch == "main"
        mock_list_all_branches.assert_called_once_with(repo, before_page=None)

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch")
    def test_list_cached_branches_filters_search_before_pagination(self, mock_default_branch, mock_list_branches):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        cache.set(
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._get_branch_cache_key(repo),
            {
                "branches": [
                    "main",
                    "feature/agent-cache",
                    "feature/agent-branch-search",
                    "fix/refresh-button",
                ],
                "default_branch": "main",
                "updated_at": time.time(),
            },
        )

        branches, default_branch, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_branches(repo, search="feature/agent", limit=1, offset=1)

        assert branches == ["feature/agent-branch-search"]
        assert default_branch == "main"
        assert has_more is False
        mock_list_branches.assert_not_called()
        mock_default_branch.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch")
    def test_list_cached_branches_populates_cache_on_miss(self, mock_default_branch, mock_list_branches):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        mock_list_branches.return_value = (["develop", "feature/test"], False)
        mock_default_branch.return_value = "main"

        labels = {
            "integration_id": str(integration.id),
            "cache": "branches",
            "repository": repo,
            "result": "miss",
        }
        previous_count = REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) or 0

        branches, default_branch, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_branches(repo, limit=2, offset=0)

        cached = cache.get(
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._get_branch_cache_key(repo)
        )
        assert branches == ["develop", "feature/test"]
        assert default_branch == "main"
        assert has_more is False
        assert cached["branches"] == ["develop", "feature/test"]
        assert cached["default_branch"] == "main"
        mock_list_branches.assert_called_once_with(repo, limit=100, offset=0)
        mock_default_branch.assert_called_once_with(repo)
        assert REGISTRY.get_sample_value("github_integration_cache_accesses_total", labels) == previous_count + 1

    @patch("posthog.tasks.integrations.refresh_github_branch_cache.delay")
    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    def test_list_cached_branches_serves_stale_cache_and_schedules_one_refresh(
        self, mock_list_branches: MagicMock, mock_refresh_delay: MagicMock
    ) -> None:
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        lock_key = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._branch_refresh_lock_key(
            repo
        )
        get_redis_client().delete(lock_key)
        self.addCleanup(get_redis_client().delete, lock_key)
        cache.set(
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._get_branch_cache_key(repo),
            {
                "branches": ["main", "develop"],
                "default_branch": "main",
                "updated_at": time.time() - (GITHUB_BRANCH_CACHE_TTL_SECONDS + 1),
            },
        )

        for _ in range(2):
            branches, default_branch, has_more = GitHubIntegration(
                integration, source="test", priority=Priority.CRITICAL
            ).list_cached_branches(repo, limit=10, offset=0)

        assert branches == ["main", "develop"]
        assert default_branch == "main"
        assert has_more is False
        mock_list_branches.assert_not_called()
        mock_refresh_delay.assert_called_once()
        assert mock_refresh_delay.call_args.args[:3] == (str(integration.id), repo, False)
        assert mock_refresh_delay.call_args.args[4] == integration.team_id

    @patch("posthog.models.github_integration_base.get_redis_client", side_effect=ConnectionError("redis down"))
    def test_list_cached_branches_serves_stale_cache_when_the_refresh_lock_is_unavailable(
        self, _mock_redis: MagicMock
    ) -> None:
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        cache.set(
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._get_branch_cache_key(repo),
            {
                "branches": ["main", "develop"],
                "default_branch": "main",
                "updated_at": time.time() - (GITHUB_BRANCH_CACHE_TTL_SECONDS + 1),
            },
        )

        branches, _, _ = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_cached_branches(
            repo
        )

        assert branches == ["main", "develop"]

    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch", return_value="main")
    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    def test_refresh_branch_cache_renews_its_lock_on_every_page(
        self, mock_list_branches: MagicMock, _mock_default_branch: MagicMock
    ) -> None:
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        lock_key = github._branch_refresh_lock_key(repo)
        self.addCleanup(get_redis_client().delete, lock_key)
        get_redis_client().set(lock_key, "token", ex=5)
        mock_list_branches.side_effect = [([f"b{i}" for i in range(100)], True), (["main"], False)]

        github.refresh_branch_cache(repo, "token")

        assert get_redis_client().ttl(lock_key) > GITHUB_BRANCH_REFRESH_LOCK_SECONDS - 60

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch")
    def test_refresh_branch_cache_keeps_cached_default_branch_on_refresh_failure(
        self, mock_default_branch, mock_list_branches
    ):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        cache.set(
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._get_branch_cache_key(repo),
            {
                "branches": ["main", "develop"],
                "default_branch": "main",
                "updated_at": time.time() - (GITHUB_BRANCH_CACHE_TTL_SECONDS + 1),
            },
        )
        mock_list_branches.return_value = (["main", "develop", "feature/test"], False)
        mock_default_branch.side_effect = Exception("GitHub is slow")

        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        github.refresh_branch_cache(repo, "token")

        cached = cache.get(github._get_branch_cache_key(repo))
        assert cached["branches"] == ["main", "develop", "feature/test"]
        assert cached["default_branch"] == "main"
        mock_list_branches.assert_called_once_with(repo, limit=100, offset=0)
        mock_default_branch.assert_called_once_with(repo)

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    def test_list_cached_branches_raises_on_refresh_error_without_cache(self, mock_list_branches):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        mock_list_branches.side_effect = Exception("GitHub is slow")

        with pytest.raises(Exception, match="GitHub is slow"):
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_cached_branches(
                repo, limit=10, offset=0
            )

        mock_list_branches.assert_called_once_with(repo, limit=100, offset=0)

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    def test_list_all_branches_fetches_all_pages(self, mock_list_branches):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        first_page = [f"branch-{i}" for i in range(100)]
        second_page = [f"branch-{i}" for i in range(100, 230)]
        mock_list_branches.side_effect = [
            (first_page, True),
            (second_page, False),
        ]

        branches = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).list_all_branches(repo)

        assert branches == first_page + second_page
        assert mock_list_branches.call_args_list == [
            call(repo, limit=100, offset=0),
            call(repo, limit=100, offset=100),
        ]

    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch")
    def test_list_cached_branches_pages_with_full_cached_snapshot(self, mock_default_branch, mock_list_branches):
        integration = self.create_integration(
            {"installation_id": "INSTALL", "account": {"name": "PostHog"}},
            {"access_token": "ACCESS_TOKEN"},
        )
        repo = "posthog/posthog"
        first_page = [f"branch-{i}" for i in range(100)]
        second_page = [f"branch-{i}" for i in range(100, 200)]
        remaining_branches = [f"branch-{i}" for i in range(200, 1500)]
        mock_list_branches.side_effect = [
            (first_page, True),
            (second_page, True),
            (remaining_branches, False),
        ]
        mock_default_branch.return_value = "branch-1200"

        branches, default_branch, has_more = GitHubIntegration(
            integration, source="test", priority=Priority.CRITICAL
        ).list_cached_branches(repo, limit=25, offset=1200)

        expected_branches = ["branch-1199"] + [f"branch-{i}" for i in range(1201, 1225)]
        assert branches == expected_branches
        assert default_branch == "branch-1200"
        assert has_more is True
        assert mock_list_branches.call_args_list == [
            call(repo, limit=100, offset=0),
            call(repo, limit=100, offset=100),
            call(repo, limit=100, offset=200),
        ]

    # --- raise_if_github_rate_limited ---

    @parameterized.expand(
        [
            ("429_no_body", 429, "", True),
            ("403_rate_limit_body", 403, "API rate limit exceeded for installation", True),
            ("403_other_body", 403, "Forbidden", False),
            ("200_ok", 200, "", False),
            ("404_not_found", 404, "", False),
        ]
    )
    def test_raise_if_github_rate_limited_detection(self, _name, status_code, body, should_raise):
        response = MagicMock()
        response.status_code = status_code
        response.text = body
        response.headers = {}

        if should_raise:
            with pytest.raises(GitHubRateLimitError):
                raise_if_github_rate_limited(response)
        else:
            raise_if_github_rate_limited(response)  # must not raise

    @time_machine.travel("2024-01-01 12:00:00", tick=False)
    def test_raise_if_github_rate_limited_populates_fields(self):
        reset_timestamp = int(time.time()) + 60
        response = MagicMock()
        response.status_code = 429
        response.text = ""
        response.headers = {
            "x-ratelimit-reset": str(reset_timestamp),
            "retry-after": "30",
        }

        with pytest.raises(GitHubRateLimitError) as exc_info:
            raise_if_github_rate_limited(response)

        assert exc_info.value.reset_at == reset_timestamp
        assert exc_info.value.retry_after == 30

    @time_machine.travel("2024-01-01 12:00:00", tick=False)
    def test_raise_if_github_rate_limited_derives_retry_after_from_reset_at(self):
        reset_timestamp = int(time.time()) + 45
        response = MagicMock()
        response.status_code = 429
        response.text = ""
        response.headers = {"x-ratelimit-reset": str(reset_timestamp)}

        with pytest.raises(GitHubRateLimitError) as exc_info:
            raise_if_github_rate_limited(response)

        assert exc_info.value.retry_after == 45

    # --- exception hierarchy ---

    def test_github_rate_limit_error_is_egress_error_not_fatal_integration_error(self):
        # Deliberately NOT a GitHubIntegrationError: a transient rate limit is retryable, not a fatal
        # integration failure, and it lives in the egress layer. Backoff filters key off these fields.
        err = GitHubRateLimitError("test", retry_after=45)
        assert not isinstance(err, GitHubIntegrationError)
        assert err.retry_after == 45

    # --- get_access_token ---

    def test_get_access_token_returns_token_when_not_expired(self):
        integration = self.create_integration(
            config={"expires_in": 3600, "refreshed_at": int(time.time())},
            sensitive_config={"access_token": "valid-token"},
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        assert github.get_access_token() == "valid-token"

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.integration.github.reload_integrations_on_workers")
    def test_get_access_token_refreshes_when_expired(self, mock_reload, mock_client_request):
        integration = self.create_integration(
            config={"expires_in": 3600, "refreshed_at": int(time.time()) - 7200},  # expired: refreshed 2h ago
            sensitive_config={"access_token": "old-token"},
        )
        mock_response = MagicMock()
        mock_response.status_code = 201
        dt = datetime.now(UTC) + timedelta(hours=1)
        mock_response.json.return_value = {
            "token": "new-token",
            "expires_at": dt.replace(tzinfo=None).isoformat(timespec="seconds") + "Z",
        }
        mock_client_request.return_value = mock_response

        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        token = github.get_access_token()

        assert token == "new-token"
        mock_client_request.assert_called_once()

    def test_get_access_token_raises_when_token_missing_after_refresh(self):
        integration = self.create_integration(
            config={"expires_in": 3600, "refreshed_at": int(time.time())},
            sensitive_config={},  # no access_token key
        )
        github = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)

        with pytest.raises(GitHubIntegrationError, match="Access token unavailable"):
            github.get_access_token()


def _create_github_integration(team) -> Integration:
    # integration_id mirrors production (set from config on install) — the egress gate and
    # tier store key on it; without it every call is identity-blind and skips both.
    return Integration.objects.create(
        team=team,
        kind="github",
        integration_id="INSTALL",
        config={"installation_id": "INSTALL", "account": {"name": "PostHog"}},
        sensitive_config={"access_token": "ACCESS_TOKEN"},
    )


class TestGitHubIntegrationGhApiGet(BaseTest):
    def _create_integration(self) -> Integration:
        return _create_github_integration(self.team)

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_returns_parsed_json_body(self, _mock_expired, mock_get):
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"default_branch": "main"}
        mock_get.return_value = ok

        integration = self._create_integration()
        body = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._gh_api_get(
            "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
        )
        assert body == {"default_branch": "main"}

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.egress.github.transport.consume_github_installation_sync", return_value=False)
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_batch_instance_is_shed_when_budget_denied(self, _mock_expired, _mock_consume, mock_request):
        # Guards the lane plumbing: if the instance priority stops reaching the transport, BATCH
        # callers silently ride the never-shed CRITICAL lane again and denials stop deferring work.
        integration = self._create_integration()
        github = GitHubIntegration(integration, priority=Priority.BATCH, source="test")
        with pytest.raises(GitHubEgressBudgetExhausted):
            github.api_request("GET", "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}")
        mock_request.assert_not_called()

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.egress.github.transport.consume_github_installation_sync", return_value=False)
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_critical_default_proceeds_when_budget_denied(self, _mock_expired, _mock_consume, mock_request):
        ok = MagicMock()
        ok.status_code = 200
        mock_request.return_value = ok

        integration = self._create_integration()
        response = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL).api_request(
            "GET", "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
        )
        assert response.status_code == 200
        mock_request.assert_called_once()

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_retries_once_on_transient_5xx(self, _mock_expired, mock_get):
        transient = MagicMock()
        transient.status_code = 503
        transient.json.return_value = {}
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"ok": True}
        mock_get.side_effect = [transient, ok]

        integration = self._create_integration()
        body = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._gh_api_get(
            "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
        )
        assert body == {"ok": True}
        assert mock_get.call_count == 2

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_raises_rate_limit_error_on_secondary_limit(self, _mock_expired, mock_get):
        resp = MagicMock()
        resp.status_code = 403
        resp.headers = {"retry-after": "5"}
        resp.json.return_value = {"message": "secondary rate limit"}
        mock_get.return_value = resp

        integration = self._create_integration()
        with pytest.raises(GitHubRateLimitError) as excinfo:
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._gh_api_get(
                "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
            )
        assert excinfo.value.retry_after == 5

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_detects_secondary_limit_from_body_when_headers_missing(self, _mock_expired, mock_get):
        resp = MagicMock()
        resp.status_code = 403
        resp.headers = {}
        resp.text = '{"message": "You have exceeded a secondary rate limit."}'
        resp.json.return_value = {"message": "You have exceeded a secondary rate limit."}
        mock_get.return_value = resp

        integration = self._create_integration()
        with pytest.raises(GitHubRateLimitError) as excinfo:
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._gh_api_get(
                "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
            )
        assert excinfo.value.retry_after == 60

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.refresh_access_token")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_refreshes_token_on_401(self, _mock_expired, mock_refresh, mock_get):
        unauth = MagicMock()
        unauth.status_code = 401
        unauth.json.return_value = {}
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"after_refresh": True}
        mock_get.side_effect = [unauth, ok]

        integration = self._create_integration()
        body = GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._gh_api_get(
            "/repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
        )
        assert body == {"after_refresh": True}
        assert mock_refresh.called

    def test_rejects_path_without_leading_slash(self):
        integration = self._create_integration()
        with pytest.raises(ValueError, match="must start with"):
            GitHubIntegration(integration, source="test", priority=Priority.CRITICAL)._gh_api_get(
                "repos/PostHog/posthog", endpoint="/repos/{owner}/{repo}"
            )


class TestGitHubIntegrationGraphQL(BaseTest):
    def _create_integration(self) -> Integration:
        return _create_github_integration(self.team)

    @staticmethod
    def _graphql_response(body: dict) -> MagicMock:
        # GitHub returns transient GraphQL server errors as an HTTP 200 with an ``errors`` body,
        # so the retry decision hinges on the body, not the status code.
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = body
        return resp

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_retries_transient_server_error_and_returns_data(self, _mock_expired, mock_request):
        # A 200-with-`errors` "Something went wrong" server error must be retried, not raised —
        # otherwise a transient GitHub blip permanently kills the in-flight follow-up run.
        transient = self._graphql_response(
            {"data": None, "errors": [{"message": "Something went wrong while executing your query. (abc123)"}]}
        )
        ok = self._graphql_response({"data": {"repository": {"name": "posthog"}}})
        mock_request.side_effect = [transient, ok]

        github = GitHubIntegration(self._create_integration(), source="test", priority=Priority.CRITICAL)
        data = github._gh_graphql("query {}", {}, endpoint="/graphql:test")
        assert data == {"repository": {"name": "posthog"}}
        assert mock_request.call_count == 2

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_gives_up_after_exhausting_transient_retries(self, _mock_expired, mock_request):
        # Guards against both a run-killing single attempt and an unbounded retry loop.
        transient = self._graphql_response(
            {"data": None, "errors": [{"type": "SERVICE_UNAVAILABLE", "message": "unavailable"}]}
        )
        mock_request.return_value = transient

        github = GitHubIntegration(self._create_integration(), source="test", priority=Priority.CRITICAL)
        with pytest.raises(GitHubIntegrationError):
            github._gh_graphql("query {}", {}, endpoint="/graphql:test")
        assert mock_request.call_count == GitHubIntegration._GRAPHQL_TRANSIENT_ATTEMPTS

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_a_deadline_bounds_every_attempt_together(self, _mock_expired, mock_request):
        clock = [100.0]
        timeouts: list[float] = []

        def slow_transient_answer(*args, **kwargs):
            timeouts.append(kwargs["timeout"])
            clock[0] += 3
            return self._graphql_response(
                {"data": None, "errors": [{"type": "SERVICE_UNAVAILABLE", "message": "unavailable"}]}
            )

        mock_request.side_effect = slow_transient_answer
        github = GitHubIntegration(self._create_integration(), source="test", priority=Priority.CRITICAL)
        with (
            patch("posthog.models.github_integration_base.monotonic", lambda: clock[0]),
            pytest.raises(GitHubIntegrationError),
        ):
            github._gh_graphql("query {}", {}, endpoint="/graphql:test", timeout=4, deadline=105.0)
        assert timeouts == [4, 2.0]

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_issue_states_leave_out_a_number_that_does_not_fit_a_graphql_int(self, _mock_expired, mock_request):
        mock_request.return_value = self._graphql_response(
            {"data": {"i0": {"issueOrPullRequest": {"__typename": "Issue", "state": "OPEN", "stateReason": None}}}}
        )

        github = GitHubIntegration(self._create_integration(), source="test", priority=Priority.CRITICAL)
        states = github.issue_and_pull_request_states([("web", 2**31), ("web", 42)])

        assert list(states) == [("web", 42)]
        variables = mock_request.call_args.kwargs["json"]["variables"]
        assert {name: value for name, value in variables.items() if name.startswith("n")} == {"n0": 42}

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_does_not_retry_deterministic_error(self, _mock_expired, mock_request):
        # A deterministic error (bad query, missing field, permission) will never succeed on
        # retry, so it must raise on the first attempt rather than burn the retry budget.
        mock_request.return_value = self._graphql_response(
            {"data": None, "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}]}
        )

        github = GitHubIntegration(self._create_integration(), source="test", priority=Priority.CRITICAL)
        with pytest.raises(GitHubIntegrationError):
            github._gh_graphql("query {}", {}, endpoint="/graphql:test")
        assert mock_request.call_count == 1

    @patch("posthog.egress.transport.transport.requests.request")
    @patch("posthog.models.integration.github.GitHubIntegration.access_token_expired", return_value=False)
    def test_returns_partial_data_with_field_errors(self, _mock_expired, mock_request):
        # When GitHub returns usable data alongside field-level errors, keep the data rather
        # than treating the response as a failure.
        mock_request.return_value = self._graphql_response(
            {"data": {"repository": {"name": "posthog"}}, "errors": [{"message": "field-level error"}]}
        )

        github = GitHubIntegration(self._create_integration(), source="test", priority=Priority.CRITICAL)
        data = github._gh_graphql("query {}", {}, endpoint="/graphql:test")
        assert data == {"repository": {"name": "posthog"}}
        assert mock_request.call_count == 1


BABYSIT_PR_URL = "https://github.com/acme/widgets/pull/7"


def _babysit_thread(
    thread_id: str,
    *,
    is_resolved: bool = False,
    author: str = "reviewer",
    body: str = "fix this",
    is_bot: bool = False,
):
    return {
        "id": thread_id,
        "isResolved": is_resolved,
        "path": "posthog/api.py",
        "comments": {
            "nodes": [
                {
                    "id": f"{thread_id}-C1",
                    "url": f"{BABYSIT_PR_URL}#discussion_{thread_id}",
                    "body": body,
                    "author": {"login": author, "__typename": "Bot" if is_bot else "User"},
                    "authorAssociation": "MEMBER",
                }
            ]
        },
    }


def _babysit_feedback(node_id: str, *, author: str = "reviewer", body: str = "please rename", is_bot: bool = False):
    return {
        "id": node_id,
        "url": f"{BABYSIT_PR_URL}#issuecomment-{node_id}",
        "body": body,
        "author": {"login": author, "__typename": "Bot" if is_bot else "User"},
        "authorAssociation": "MEMBER",
    }


class TestGitHubIntegrationPullRequestBabysitSnapshot(BaseTest):
    def _github(self) -> GitHubIntegration:
        return GitHubIntegration(_create_github_integration(self.team), source="test", priority=Priority.CRITICAL)

    @staticmethod
    def _payload(**overrides) -> dict:
        pull_request: dict = {
            "url": BABYSIT_PR_URL,
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "headRefOid": "head1",
            "author": {"login": "posthog-bot"},
            "reviewThreads": {"nodes": []},
            "comments": {"nodes": []},
            "reviews": {"nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
        }
        pull_request.update(overrides)
        return {"repository": {"pullRequest": pull_request}}

    _FAILING_CONTEXT = {
        "__typename": "CheckRun",
        "name": "backend",
        "conclusion": "FAILURE",
        "detailsUrl": "https://ci.example.com/1",
        "checkSuite": None,
    }

    def test_resolved_threads_and_self_or_empty_feedback_are_dropped(self):
        payload = self._payload(
            reviewThreads={"nodes": [_babysit_thread("T1", is_resolved=True), _babysit_thread("T2")]},
            comments={
                "nodes": [
                    _babysit_feedback("M1", author="posthog-bot"),
                    _babysit_feedback("M2", body="   "),
                    _babysit_feedback("M3"),
                ]
            },
            reviews={"nodes": [_babysit_feedback("R1", author="posthog-bot"), _babysit_feedback("R2")]},
        )

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert [thread["id"] for thread in result["unresolved_threads"]] == ["T2"]
        assert [comment["id"] for comment in result["comments"]] == ["M3", "R2"]

    def test_bot_comments_are_dropped_and_bot_reviews_are_kept(self):
        """A merge-queue bot comments once per submission, each with a fresh id, so every one
        wakes the loop. A review bot writes the feedback the loop exists to act on."""
        payload = self._payload(
            comments={
                "nodes": [
                    _babysit_feedback("M1", author="talyn-app", body="/trunk merge", is_bot=True),
                    _babysit_feedback("M2", author="github-actions", body="CI report", is_bot=True),
                    _babysit_feedback("M3"),
                ]
            },
            reviews={"nodes": [_babysit_feedback("R1", author="review-hog", body="rename this", is_bot=True)]},
        )

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert [comment["id"] for comment in result["comments"]] == ["M3", "R1"]

    def test_a_bot_review_thread_is_kept(self):
        """An unresolved inline thread is work somebody waits on, whoever opened it."""
        payload = self._payload(reviewThreads={"nodes": [_babysit_thread("T1", author="review-hog", is_bot=True)]})

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert [thread["id"] for thread in result["unresolved_threads"]] == ["T1"]

    @parameterized.expand(
        [
            ("MERGED", False, "merged"),
            ("CLOSED", False, "closed"),
            ("OPEN", True, "draft"),
            ("OPEN", False, "open"),
        ]
    )
    def test_pr_state_mapping(self, gql_state, is_draft, expected):
        payload = self._payload(state=gql_state, isDraft=is_draft)

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert result["state"] == expected

    @parameterized.expand(
        [
            ("CONFLICTING", True),
            ("MERGEABLE", False),
            ("UNKNOWN", False),
        ]
    )
    def test_only_a_conflicting_merge_state_flags_a_conflict(self, gql_mergeable, expected):
        payload = self._payload(mergeable=gql_mergeable)

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert result["has_conflict"] is expected

    def test_extracts_only_failing_checks_with_workflow_scoped_keys(self):
        rollup = {
            "contexts": {
                "nodes": [
                    {
                        "__typename": "CheckRun",
                        "name": "backend",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://ci.example.com/1",
                        "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}},
                    },
                    {"__typename": "CheckRun", "name": "frontend", "conclusion": "SUCCESS", "checkSuite": None},
                    {"__typename": "CheckRun", "name": "flaky", "conclusion": "TIMED_OUT", "checkSuite": None},
                    {
                        "__typename": "StatusContext",
                        "context": "vercel",
                        "state": "ERROR",
                        "targetUrl": "https://vercel.example.com/1",
                    },
                    {"__typename": "StatusContext", "context": "netlify", "state": "SUCCESS"},
                ]
            },
        }
        payload = self._payload(commits={"nodes": [{"commit": {"statusCheckRollup": rollup}}]})

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert [check["key"] for check in result["failing_checks"]] == ["CI/backend", "flaky", "vercel"]
        assert result["failing_checks"][0]["details_url"] == "https://ci.example.com/1"

    @parameterized.expand(
        [
            ("FAILURE", [], [("ci-rollup-failing", f"{BABYSIT_PR_URL}/checks")]),
            ("ERROR", [], [("ci-rollup-failing", f"{BABYSIT_PR_URL}/checks")]),
            ("FAILURE", [_FAILING_CONTEXT], [("backend", "https://ci.example.com/1")]),
            ("SUCCESS", [], []),
            ("PENDING", [], []),
        ]
    )
    def test_rollup_state_backstops_checks_missing_from_the_context_page(self, rollup_state, context_nodes, expected):
        rollup = {"state": rollup_state, "contexts": {"nodes": context_nodes}}
        payload = self._payload(commits={"nodes": [{"commit": {"statusCheckRollup": rollup}}]})

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert [(check["key"], check["details_url"]) for check in result["failing_checks"]] == expected

    def test_invalid_pull_request_url_is_reported_as_failure_without_calling_github(self):
        with patch.object(GitHubIntegration, "_gh_graphql") as mock_graphql:
            result = self._github().get_pull_request_babysit_snapshot("https://example.com/not/a/pull-request")

        assert result["success"] is False
        mock_graphql.assert_not_called()

    def test_missing_pull_request_is_reported_as_failure(self):
        with patch.object(GitHubIntegration, "_gh_graphql", return_value={"repository": {"pullRequest": None}}):
            result = self._github().get_pull_request_babysit_snapshot(BABYSIT_PR_URL)

        assert result["success"] is False


class TestGitHubIntegrationMarkPullRequestReadyForReview(BaseTest):
    def _github(self) -> GitHubIntegration:
        return GitHubIntegration(_create_github_integration(self.team), source="test", priority=Priority.CRITICAL)

    @staticmethod
    def _state(
        *,
        is_draft: bool = True,
        state: str = "OPEN",
        labels: list[str] | None = None,
        draft_transitions: int = 0,
    ) -> dict:
        return {
            "repository": {
                "pullRequest": {
                    "id": "PR_node1",
                    "isDraft": is_draft,
                    "state": state,
                    "labels": {"nodes": [{"name": name} for name in labels or []]},
                    "timelineItems": {"nodes": [{"__typename": "ReadyForReviewEvent"}] * draft_transitions},
                }
            }
        }

    def test_a_draft_is_undrafted_by_node_id(self):
        # REST cannot undraft a pull request, so the mutation and the node id it needs are the whole
        # feature: read the state, then mark ready with the id that read returned.
        responses = [self._state(), {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}}]

        with patch.object(GitHubIntegration, "_gh_graphql", side_effect=responses) as mock_graphql:
            result = self._github().mark_pull_request_ready_for_review("acme/widgets", 7)

        assert result == {"success": True, "changed": True}
        mutation_call = mock_graphql.call_args_list[1]
        assert mutation_call.args[1] == {"pullRequestId": "PR_node1"}
        assert mutation_call.kwargs["retry_transient"] is False

    @parameterized.expand(
        [
            ("already_ready", {"is_draft": False}, (), "not_draft"),
            ("closed", {"state": "CLOSED"}, (), "closed"),
            ("merged", {"state": "MERGED"}, (), "closed"),
            ("skip_label", {"labels": ["No-CI"]}, ("no-ci",), "label"),
            # A pull request somebody already moved between draft and ready keeps what they chose,
            # however long a queued caller took to arrive.
            ("draft_state_decided", {"draft_transitions": 1}, (), "draft_state_decided"),
        ]
    )
    def test_nothing_is_mutated_when_a_guard_stops_it(self, _name, overrides, skip_labels, reason):
        with patch.object(GitHubIntegration, "_gh_graphql", return_value=self._state(**overrides)) as mock_graphql:
            result = self._github().mark_pull_request_ready_for_review("acme/widgets", 7, skip_labels=skip_labels)

        assert result == {"success": True, "changed": False, "reason": reason}
        mock_graphql.assert_called_once()

    def test_an_unreadable_pull_request_reports_failure(self):
        with patch.object(GitHubIntegration, "_gh_graphql", return_value={"repository": {"pullRequest": None}}):
            result = self._github().mark_pull_request_ready_for_review("acme/widgets", 7)

        assert result["success"] is False


class TestGitHubIntegrationPullRequestCiStatuses(BaseTest):
    def _github(self) -> GitHubIntegration:
        return GitHubIntegration(_create_github_integration(self.team), source="test", priority=Priority.CRITICAL)

    @staticmethod
    def _rollup(state: str | None, mergeable: str = "MERGEABLE") -> dict:
        return {
            "pullRequest": {
                "mergeable": mergeable,
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]},
            }
        }

    def test_one_call_resolves_every_pull_request_against_its_own_reference(self):
        # The whole point of the batch: a list of PRs costs one GraphQL call, and each rollup lands on
        # the reference it was asked about. A mismatch here paints CI onto the wrong report.
        # Only CONFLICTING is a conflict. UNKNOWN means GitHub has not computed it yet.
        references = [
            PullRequestRef(owner="acme", repo="widgets", number=7),
            PullRequestRef(owner="acme", repo="widgets", number=8),
            PullRequestRef(owner="other", repo="thing", number=3),
        ]
        payload = {
            "pr0": self._rollup("SUCCESS", mergeable="CONFLICTING"),
            "pr1": self._rollup("FAILURE"),
            "pr2": self._rollup(None, mergeable="UNKNOWN"),
        }

        with patch.object(GitHubIntegration, "_gh_graphql", return_value=payload) as mock_graphql:
            statuses = self._github().get_pull_request_ci_statuses(references)

        mock_graphql.assert_called_once()
        assert statuses == {
            references[0]: PullRequestCiStatus(ci_status="passing", has_conflict=True),
            references[1]: PullRequestCiStatus(ci_status="failing", has_conflict=False),
            references[2]: PullRequestCiStatus(ci_status="none", has_conflict=False),
        }
        variables = mock_graphql.call_args.args[1]
        assert variables["owner2"] == "other" and variables["repo2"] == "thing" and variables["number2"] == 3

    def test_pull_requests_github_did_not_answer_for_are_left_out(self):
        # GitHub returns partial data when an alias hits a permission error, so an unreadable PR must
        # not take the readable ones down with it.
        readable = PullRequestRef(owner="acme", repo="widgets", number=7)
        unreadable = PullRequestRef(owner="private", repo="repo", number=1)

        with patch.object(GitHubIntegration, "_gh_graphql", return_value={"pr0": self._rollup("PENDING"), "pr1": None}):
            statuses = self._github().get_pull_request_ci_statuses([readable, unreadable])

        assert statuses == {readable: PullRequestCiStatus(ci_status="pending", has_conflict=False)}

    def test_more_pull_requests_than_one_batch_holds_are_split_across_calls(self):
        # Without chunking a big inbox would build one query past GitHub's node limit and get nothing.
        batch_size = GitHubIntegration.PR_CI_STATUS_BATCH_SIZE
        references = [PullRequestRef(owner="acme", repo="widgets", number=n) for n in range(batch_size + 1)]

        with patch.object(GitHubIntegration, "_gh_graphql", return_value={}) as mock_graphql:
            self._github().get_pull_request_ci_statuses(references)

        assert mock_graphql.call_count == 2
        assert len(mock_graphql.call_args_list[1].args[1]) == 3  # owner/repo/number of the one leftover


class TestUserGitHubIntegrationScopedAccessToken(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.integration = UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="INSTALL",
            config={"installation_id": "INSTALL", "credential_version": "v1"},
            sensitive_config={"access_token": "FULL_TOKEN", "user_access_token": "USER_TOKEN"},
        )

    def _github(self) -> UserGitHubIntegration:
        return UserGitHubIntegration(self.integration, source="test", priority=Priority.CRITICAL)

    @staticmethod
    def _response(status_code: int, body: dict[str, Any]) -> MagicMock:
        response = MagicMock(status_code=status_code, headers={})
        response.json.return_value = body
        return response

    def _store_user_scoped_snapshot(
        self, repositories: list[dict[str, Any]], *, days_old: int, marked: bool = True
    ) -> None:
        cached_at = timezone.now() - timedelta(days=days_old)
        self.integration.repository_cache = repositories
        self.integration.repository_cache_updated_at = cached_at
        if marked:
            self.integration.config = {
                **self.integration.config,
                USER_SCOPED_REPOSITORY_CACHE_AT_CONFIG_KEY: cached_at.isoformat(),
            }
        self.integration.save()

    @parameterized.expand(
        [("saved_by_the_scoped_sync", True, ["web-app", "secret"]), ("saved_before_the_fix", False, ["web-app"])]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.list_all_repositories")
    def test_only_repository_lists_saved_with_the_user_scope_are_served(
        self, _name: str, marked: bool, expected: list[str], mock_list_all_repositories: MagicMock
    ) -> None:
        mock_list_all_repositories.return_value = [{"id": 1, "name": "web-app", "full_name": "acme/web-app"}]
        self._store_user_scoped_snapshot(
            [
                {"id": 1, "name": "web-app", "full_name": "acme/web-app"},
                {"id": 2, "name": "secret", "full_name": "acme/secret"},
            ],
            days_old=0,
            marked=marked,
        )

        repositories, _ = self._github().list_cached_repositories()

        assert [repo["name"] for repo in repositories] == expected
        assert self._github().count_cached_repositories() == len(expected)
        assert mock_list_all_repositories.called is not marked

    def _user_repositories(self, names: list[str], total_count: int | None = None) -> MagicMock:
        return self._response(
            200,
            {
                "total_count": len(names) if total_count is None else total_count,
                "repositories": [{"name": name} for name in names],
            },
        )

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_reads_use_a_token_limited_to_the_users_repositories(
        self, mock_github_request: MagicMock, mock_client_request: MagicMock
    ) -> None:
        mock_github_request.return_value = self._user_repositories(["visible-a", "visible-b"])
        mock_client_request.return_value = self._response(201, {"token": "SCOPED_TOKEN"})

        assert self._github().get_access_token() == "SCOPED_TOKEN"
        assert self._github().get_access_token() == "SCOPED_TOKEN"

        assert mock_github_request.call_args.kwargs["headers"] == {"Authorization": "Bearer USER_TOKEN"}
        mock_client_request.assert_called_once_with(
            "installations/INSTALL/access_tokens",
            method="POST",
            json_body={"repositories": ["visible-a", "visible-b"]},
        )

    @parameterized.expand(
        [
            ("access_added", ["visible-a", "visible-b", "visible-c"], None),
            ("access_removed", ["visible-a"], None),
            ("all_access_removed", [], None),
            ("refresh_cooldown", ["visible-a", "visible-b", "visible-c"], 60),
        ]
    )
    @patch("posthog.models.github_integration_base.github_request")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_repository_refresh_uses_the_current_user_scope(
        self,
        _name: str,
        current_names: list[str],
        min_refresh_interval_seconds: int | None,
        mock_user_request: MagicMock,
        mock_client_request: MagicMock,
        mock_installation_request: MagicMock,
    ) -> None:
        initial_names = ["visible-a", "visible-b"]
        repositories = {
            name: {"id": index, "name": name, "full_name": f"example/{name}"}
            for index, name in enumerate(["visible-a", "visible-b", "visible-c"], start=1)
        }
        self._store_user_scoped_snapshot([repositories[name] for name in initial_names], days_old=0)
        mock_user_request.side_effect = [
            self._user_repositories(initial_names),
            self._user_repositories(current_names),
        ]
        mock_client_request.side_effect = [
            self._response(201, {"token": "INITIAL_TOKEN"}),
            self._response(201, {"token": "REFRESHED_TOKEN"}),
        ]
        mock_installation_request.side_effect = lambda method, url, **kwargs: self._response(
            200,
            {
                "repositories": [
                    repositories[name]
                    for name in (
                        initial_names if kwargs["headers"]["Authorization"] == "Bearer INITIAL_TOKEN" else current_names
                    )
                ]
            },
        )
        github = self._github()
        assert github.get_access_token() == "INITIAL_TOKEN"

        refreshed = github.sync_repository_cache(min_refresh_interval_seconds=min_refresh_interval_seconds)

        expected_names = initial_names if min_refresh_interval_seconds is not None else current_names
        assert [repo["name"] for repo in refreshed] == expected_names
        self.integration.refresh_from_db()
        assert self.integration.repository_cache == [repositories[name] for name in expected_names]
        if min_refresh_interval_seconds is not None:
            assert github.get_access_token() == "INITIAL_TOKEN"
        elif current_names:
            assert github.get_access_token() == "REFRESHED_TOKEN"

    @parameterized.expand(
        [
            ("network_error", requests.ConnectionError("reset")),
            ("bad_gateway", "502"),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_a_transient_listing_failure_is_retried_once(
        self, _name: str, first_failure: Any, mock_github_request: MagicMock, mock_client_request: MagicMock
    ) -> None:
        failure = self._response(502, {}) if first_failure == "502" else first_failure
        mock_github_request.side_effect = [failure, self._user_repositories(["visible-a"])]
        mock_client_request.return_value = self._response(201, {"token": "SCOPED_TOKEN"})

        assert self._github().get_access_token() == "SCOPED_TOKEN"

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_repeated_network_errors_surface_as_an_integration_error(
        self, mock_github_request: MagicMock, mock_client_request: MagicMock
    ) -> None:
        mock_github_request.side_effect = requests.ConnectionError("reset")

        with pytest.raises(GitHubIntegrationError):
            self._github().get_access_token()

        mock_client_request.assert_not_called()

    @patch("posthog.models.user_integration.requests.post")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_a_user_token_past_its_half_life_is_used_without_rotating_it(
        self, mock_github_request: MagicMock, mock_client_request: MagicMock, mock_oauth_post: MagicMock
    ) -> None:
        now = int(time.time())
        self.integration.config = {
            **self.integration.config,
            "user_token_refreshed_at": now - 7 * 3600,
            "user_access_token_expires_at": now + 3600,
        }
        self.integration.save()
        mock_github_request.return_value = self._user_repositories(["visible-a"])
        mock_client_request.return_value = self._response(201, {"token": "SCOPED_TOKEN"})

        assert self._github().get_access_token() == "SCOPED_TOKEN"

        assert mock_github_request.call_args.kwargs["headers"] == {"Authorization": "Bearer USER_TOKEN"}
        mock_oauth_post.assert_not_called()

    @parameterized.expand(
        [
            ("zero_total", 200, {"total_count": 0, "repositories": []}),
            ("total_without_names", 200, {"total_count": 3, "repositories": []}),
            ("installation_access_denied", 404, {"message": "Not Found"}),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_a_user_without_repositories_gets_no_token(
        self,
        _name: str,
        status_code: int,
        body: dict[str, Any],
        mock_github_request: MagicMock,
        mock_client_request: MagicMock,
    ) -> None:
        mock_github_request.return_value = self._response(status_code, body)
        self._store_user_scoped_snapshot([{"id": 1, "name": "old-repo", "full_name": "acme/old-repo"}], days_old=1)

        with pytest.raises(GitHubIntegrationError):
            self._github().get_access_token()
        repositories, _ = self._github().list_cached_repositories()

        assert repositories == []
        assert self._github().installation_can_access_repository("acme/old-repo", raise_on_transient=True) is False
        mock_client_request.assert_not_called()

    @parameterized.expand(
        [
            ("user_can_open_it", "acme/visible-a", 200, {"full_name": "acme/visible-a"}, 200, True),
            ("dots_inside_a_name", "acme/release..archive", 200, {"full_name": "acme/release..archive"}, 200, True),
            ("traversal_segment", "acme/..", 200, {"full_name": "acme/visible-a"}, 200, False),
            ("user_cannot_open_it", "acme/visible-a", 404, {"message": "Not Found"}, 200, False),
            ("user_must_reconnect", "acme/visible-a", 401, {"message": "Bad credentials"}, 200, False),
            ("token_needs_reconnection", "acme/visible-a", 200, {"full_name": "acme/visible-a"}, 401, False),
            ("token_has_no_repositories", "acme/visible-a", 200, {"full_name": "acme/visible-a"}, 404, False),
        ]
    )
    @override_settings(GITHUB_APP_CLIENT_ID="client_id", GITHUB_APP_CLIENT_SECRET="client_secret")
    @patch("posthog.models.user_integration.requests.post")
    @patch("posthog.models.github_integration_base.github_request")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_repository_probe_reports_only_repositories_the_user_can_open(
        self,
        _name: str,
        repository: str,
        repository_status: int,
        repository_body: dict[str, Any],
        listing_status: int,
        expected: bool,
        mock_user_request: MagicMock,
        mock_client_request: MagicMock,
        mock_installation_request: MagicMock,
        mock_oauth_post: MagicMock,
    ) -> None:
        mock_user_request.side_effect = lambda method, url, **kwargs: (
            self._response(listing_status, {"total_count": 1, "repositories": [{"name": "visible-a"}]})
            if "/user/installations/" in url
            else self._response(repository_status, repository_body)
        )
        mock_client_request.return_value = self._response(201, {"token": "SCOPED_TOKEN"})
        mock_installation_request.return_value = self._response(200, {"full_name": "acme/visible-a"})
        mock_oauth_post.return_value = self._response(200, {"error": "bad_refresh_token"})

        assert self._github().installation_can_access_repository(repository, raise_on_transient=True) is expected

    @override_settings(GITHUB_APP_CLIENT_ID="client_id", GITHUB_APP_CLIENT_SECRET="client_secret")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_a_rejected_user_token_asks_for_reconnection_instead_of_using_the_installation_token(
        self, mock_github_request: MagicMock, mock_client_request: MagicMock
    ) -> None:
        mock_github_request.return_value = self._response(401, {"message": "Bad credentials"})

        with pytest.raises(ReauthorizationRequired):
            self._github().get_access_token()

        mock_client_request.assert_not_called()
        self.integration.refresh_from_db()
        assert self._github().needs_reauthorization
        assert "user_access_token" not in self.integration.sensitive_config

    @parameterized.expand(
        [
            ("user_sees_every_repository", 600, "FULL_TOKEN"),
            ("user_sees_a_subset", 700, None),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.user_integration.github_request")
    def test_more_repositories_than_one_scoped_token_holds(
        self,
        _name: str,
        installation_total: int,
        expected_token: str | None,
        mock_github_request: MagicMock,
        mock_client_request: MagicMock,
    ) -> None:
        mock_github_request.side_effect = [
            self._user_repositories(["repo"], total_count=600),
            self._response(200, {"total_count": installation_total, "repositories": []}),
        ]

        if expected_token is None:
            with pytest.raises(GitHubIntegrationError):
                self._github().get_access_token()
        else:
            assert self._github().get_access_token() == expected_token
        mock_client_request.assert_not_called()


class TestVerifyUserInstallationAccess(SimpleTestCase):
    @staticmethod
    def _response(status_code: int, body: dict[str, Any]) -> MagicMock:
        response = MagicMock(status_code=status_code, headers={})
        response.json.return_value = body
        return response

    @parameterized.expand(
        [
            ("organization_owner", 200, "Organization", 200, "admin", True, True),
            ("organization_member", 200, "Organization", 200, "member", True, False),
            ("pending_organization_owner", 200, "Organization", 200, "admin_pending", True, False),
            ("outside_collaborator", 200, "Organization", 404, None, True, False),
            ("personal_account_owner", 200, "User", None, None, True, True),
            ("another_personal_account", 200, "OtherUser", None, None, True, False),
            ("member_without_owner_requirement", 200, "Organization", 200, "member", False, True),
            ("no_access_to_installation", 404, "Organization", 200, "admin", True, False),
        ]
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.github_integration_base.github_request")
    def test_owner_requirement_accepts_only_the_installation_account_owner(
        self,
        _name: str,
        installation_status: int,
        account_kind: str,
        membership_status: int | None,
        membership_role: str | None,
        require_installation_owner: bool,
        expected: bool,
        mock_github_request: MagicMock,
        mock_client_request: MagicMock,
    ) -> None:
        account = (
            {"type": "Organization", "login": "acme", "id": 9}
            if account_kind == "Organization"
            else {"type": "User", "login": "octo", "id": 7 if account_kind == "User" else 8}
        )
        role, state = ("admin", "pending") if membership_role == "admin_pending" else (membership_role, "active")

        def github_request(method: str, url: str, **kwargs: Any) -> MagicMock:
            if "/user/installations/" in url:
                return self._response(installation_status, {"total_count": 1, "repositories": []})
            if url.endswith("/user"):
                return self._response(200, {"id": 7, "login": "octo"})
            if "/user/memberships/orgs/acme" in url:
                return self._response(membership_status or 404, {"role": role, "state": state})
            raise AssertionError(url)

        mock_github_request.side_effect = github_request
        mock_client_request.return_value = self._response(200, {"account": account})

        assert (
            GitHubIntegrationBase.verify_user_installation_access(
                "12345", "gho_user", require_installation_owner=require_installation_owner
            )
            is expected
        )

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    @patch("posthog.models.github_integration_base.github_request")
    def test_owner_requirement_raises_when_github_cannot_answer(
        self, mock_github_request: MagicMock, mock_client_request: MagicMock
    ) -> None:
        mock_github_request.side_effect = lambda method, url, **kwargs: (
            self._response(200, {"total_count": 1, "repositories": []})
            if "/user/installations/" in url
            else self._response(502, {"message": "Bad gateway"})
        )
        mock_client_request.return_value = self._response(
            200, {"account": {"type": "Organization", "login": "acme", "id": 9}}
        )

        with pytest.raises(requests.RequestException):
            GitHubIntegrationBase.verify_user_installation_access("12345", "gho_user", require_installation_owner=True)
