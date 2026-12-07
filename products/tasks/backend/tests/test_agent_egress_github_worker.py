from contextlib import nullcontext
from datetime import timedelta
from typing import cast
from uuid import uuid4

import time_machine
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from structlog.testing import capture_logs

from posthog.integrations import IntegrationManager
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import ERROR_TOKEN_REFRESH_FAILED, Integration

from products.access_control.backend.models import AccessControl
from products.security.backend.tests.helpers import seed_rules
from products.tasks.backend.logic.services.agent_egress import AgentEgressRegistry
from products.tasks.backend.logic.services.agent_egress_github import (
    AgentEgressGitHubGrants,
    GitHubApiReadCredential,
    GitHubGrantConflict,
    GitHubGrantUnavailable,
    GitHubReadOperation,
)
from products.tasks.backend.logic.services.agent_egress_github_worker import (
    AgentEgressGitHubPublisher,
    publish_agent_egress_github_grant,
)
from products.tasks.backend.models import AgentEgressRegistration, Task, TaskRun


@override_settings(AGENT_EGRESS_REGION="test-us", ENCRYPTION_SALT_KEYS=["x" * 32])
@time_machine.travel("2026-11-25T12:00:00Z", tick=False)
class TestAgentEgressGitHubPublisher(TestCase):
    def setUp(self) -> None:
        cache.clear()
        seed_rules()
        self.enterContext(
            patch(
                "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported",
                True,
            )
        )
        self.enterContext(override_settings(GITHUB_APP_CLIENT_ID=f"synthetic-app-{uuid4()}"))
        organization = Organization.objects.create(name="Synthetic publication")
        self.team = Team.objects.create(organization=organization)
        self.actor = User.objects.create(email="api-publisher@example.com")
        OrganizationMembership.objects.create(organization=organization, user=self.actor)
        self.integration = IntegrationManager.github.oauth.create(
            self.team.id,
            external_id="123",
            config={"installation_id": 123, "account": {"name": "example", "type": "Organization"}},
        )
        self.task = Task.objects.create(team=self.team, created_by=self.actor)
        self.repositories = {1: "example/repo", 2: "example/second"}
        self.access = {
            "repositories": [
                {
                    "repository": "example/repo",
                    "repository_id": 1,
                    "operations": ["pull_request_get", "pull_request_list"],
                },
                {"repository": "example/second", "repository_id": 2, "operations": ["pull_request_files"]},
            ]
        }
        self.execution_id = uuid4()
        self.task_run = TaskRun.objects.create(
            team=self.team,
            task=self.task,
            status=TaskRun.Status.IN_PROGRESS,
            github_api_read_access=self.access,
            state={
                "sandbox_id": "sb-api-worker",
                "sandbox_backend": "modal",
                "github_read_access": True,
                "repositories": [],
                "agent_egress_git_reads": True,
                "agent_egress_probe": {
                    "execution_id": str(self.execution_id),
                    "publish_git_read_grant": True,
                },
            },
        )
        self.registry = AgentEgressRegistry(region="test-us")
        self.registration = self.registry.register(
            team_id=self.team.id,
            run_id=self.task_run.id,
            execution_id=self.execution_id,
            actor_id=self.actor.id,
            authority="run-a.egress.example.com",
            relay_key_sha256="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            sandbox_id="sb-api-worker",
        )
        self.grants = AgentEgressGitHubGrants(region="test-us")
        self.publisher = AgentEgressGitHubPublisher()
        self.mint = self.enterContext(patch.object(GitHubIntegrationBase, "client_request", side_effect=self.response))

    def response(self, *args: object, **kwargs: object) -> MagicMock:
        body = cast(dict[str, object], kwargs["json_body"])
        self.assertEqual(body["permissions"], {"pull_requests": "read", "metadata": "read"})
        repository_ids = cast(list[int], body["repository_ids"])
        self.assertNotIn("repositories", body)
        self.assertEqual(len(repository_ids), 1)
        repository = self.repositories[repository_ids[0]]
        response = MagicMock(status_code=201)
        response.json.return_value = {
            "token": f"synthetic-api-{repository.split('/')[1]}-token",
            "expires_at": (timezone.now() + timedelta(minutes=45)).isoformat(),
            "repositories": [{"id": repository_ids[0], "full_name": repository.upper()}],
            "permissions": {"pull_requests": "read", "metadata": "read"},
        }
        return response

    def publish(self, *, initialize: bool = True, sandbox_id: str = "sb-api-worker") -> bool:
        return self.publisher.publish(
            team_id=self.team.id,
            run_id=self.task_run.id,
            execution_id=self.execution_id,
            sandbox_id=sandbox_id,
            initialize=initialize,
        )

    def lookup(
        self, repository: str = "example/repo", operation: str = "pull_request_get"
    ) -> tuple[AgentEgressRegistration, GitHubApiReadCredential] | None:
        return self.grants.lookup(
            team_id=self.team.id,
            run_id=self.task_run.id,
            execution_id=self.execution_id,
            repository=repository,
            operation=GitHubReadOperation(operation),
        )

    def test_default_encryption_key_prevents_minting(self) -> None:
        with override_settings(ENCRYPTION_SALT_KEYS=[settings.DEFAULT_ENCRYPTION_SALT_KEY]):
            with self.assertRaises(GitHubGrantUnavailable):
                self.publish()
        self.mint.assert_not_called()
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant)

    @override_settings(GITHUB_AGENT_MINT_PER_MINUTE=1, GITHUB_AGENT_MINT_PER_HOUR=1)
    def test_app_mint_budget_is_shared_by_publication_attempts(self) -> None:
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish()
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish()
        self.mint.assert_not_called()
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        self.assertEqual(self.registration.github_api_read_grant["credentials"], [])

    @override_settings(GITHUB_AGENT_MINT_PER_MINUTE=30, GITHUB_AGENT_MINT_PER_HOUR=300)
    def test_batch_reservation_preserves_capacity_for_complete_grants(self) -> None:
        self.repositories = {index + 10: f"example/repo-{index}" for index in range(10)}
        access = {
            "repositories": [
                {"repository": f"example/repo-{index}", "repository_id": index + 10, "operations": ["pull_request_get"]}
                for index in range(10)
            ]
        }
        TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=access)
        self.assertTrue(self.publish())
        self.assertTrue(self.publish(initialize=False))
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish(initialize=False)
        self.assertEqual(self.mint.call_count, 20)
        self.assertIsNotNone(self.lookup("example/repo-0"))

    @parameterized.expand([("single", False), ("shorter_late_response", True)])
    def test_upstream_mint_backoff_blocks_other_attempts(self, _name: str, late_response: bool) -> None:
        AgentEgressRegistration.objects.for_team(self.team.id).filter(pk=self.registration.pk).update(
            lease_expires_at=timezone.now() + timedelta(minutes=4)
        )
        waiting = late_response

        def rate_limited(*args: object, **kwargs: object) -> MagicMock:
            nonlocal waiting
            if waiting:
                waiting = False
                with self.assertRaises(GitHubGrantUnavailable):
                    self.publish()
                delay = "60"
            else:
                delay = "120"
            return MagicMock(status_code=429, headers={"retry-after": delay}, text="rate limit exceeded")

        self.mint.side_effect = rate_limited
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish()
        self.mint.side_effect = self.response
        with time_machine.travel(timezone.now() + timedelta(seconds=90), tick=False) as clock:
            with self.assertRaises(GitHubGrantUnavailable):
                self.publish()
            self.assertEqual(self.mint.call_count, 2 if late_response else 1)
            clock.shift(31)
            self.assertTrue(self.publish())
            self.assertIsNotNone(self.lookup())

    def test_scoped_publication_rotation_and_withdrawal_without_checkouts(self) -> None:
        self.assertTrue(self.publish())
        first = self.lookup()
        second = self.lookup("example/second", "pull_request_files")
        assert first is not None and second is not None
        self.assertEqual(first[1].token.get_secret_value(), "synthetic-api-repo-token")
        self.assertEqual(second[1].token.get_secret_value(), "synthetic-api-second-token")
        self.assertEqual(first[1].integration_ref, self.integration.reference)
        self.assertEqual(first[1].installation_id, 123)
        self.assertEqual(first[0].github_api_read_grant_version, second[0].github_api_read_grant_version)
        self.assertIsNone(self.lookup("example/foreign"))
        self.assertIsNone(self.lookup(operation="pull_request_reviews"))
        self.assertTrue(self.publish())
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant_version, first[0].github_api_read_grant_version)
        self.assertTrue(self.publish(initialize=False))
        current = self.lookup()
        assert current is not None
        self.assertNotEqual(first[0].github_api_read_grant_version, current[0].github_api_read_grant_version)
        self.grants.clear(
            team_id=self.team.id,
            run_id=self.task_run.id,
            execution_id=self.execution_id,
            version=current[0].github_api_read_grant_version,
        )
        self.mint.reset_mock()
        self.assertFalse(self.publish())
        self.assertFalse(self.publish(initialize=False))
        self.mint.assert_not_called()
        self.assertIsNone(self.lookup())
        self.task_run.refresh_from_db()
        self.assertEqual(self.task_run.state["repositories"], [])
        self.assertNotIn("synthetic-api", repr(self.task_run.state))
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.git_read_grant)

    @parameterized.expand([("reconnect", False), ("installation", False), ("reconnect", True)])
    def test_refresh_cannot_rebind_the_original_connection(self, change: str, empty: bool) -> None:
        if empty:
            rejected = MagicMock(status_code=422)
            rejected.json.return_value = {"message": "Synthetic repository unavailable"}
            self.mint.side_effect = None
            self.mint.return_value = rejected
        self.assertTrue(self.publish())
        if change == "reconnect":
            IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
            IntegrationManager.github.oauth.create(
                self.team.id, external_id="123", config={"account": {"name": "example"}}
            )
        else:
            IntegrationManager.github.oauth.change_external_id(self.team.id, self.integration.id, "456")
        self.mint.reset_mock()
        self.mint.side_effect = self.response
        self.assertFalse(self.publish(initialize=False))
        self.mint.assert_not_called()
        self.assertIsNone(self.lookup())
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant)

    def test_temporary_integration_error_preserves_and_recovers_the_grant(self) -> None:
        self.assertTrue(self.publish())
        Integration.objects.filter(team_id=self.team.id, id=self.integration.id).update(
            errors=ERROR_TOKEN_REFRESH_FAILED
        )
        self.mint.side_effect = TimeoutError("synthetic upstream failure")
        publish_agent_egress_github_grant(
            team_id=self.team.id,
            run_id=str(self.task_run.id),
            execution_id=str(self.execution_id),
            sandbox_id="sb-api-worker",
        )
        self.assertIsNotNone(self.lookup())
        self.mint.side_effect = self.response
        self.assertTrue(self.publish(initialize=False))
        self.assertIsNotNone(self.lookup())

    @parameterized.expand(
        [(change, empty) for change in ("repository_id", "repository", "operations") for empty in (False, True)]
    )
    def test_refresh_preserves_initial_scope_when_tokens_are_unavailable(self, change: str, empty: bool) -> None:
        if empty:
            rejected = MagicMock(status_code=422)
            rejected.json.return_value = {"message": "Synthetic repository unavailable"}
            self.mint.side_effect = None
            self.mint.return_value = rejected
        self.assertTrue(self.publish())
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        scope = self.access["repositories"][0]
        changes: dict[str, dict[str, object]] = {
            "repository_id": {"repository_id": 3},
            "repository": {"repository": "example/replacement"},
            "operations": {"operations": ["pull_request_get", "pull_request_reviews"]},
        }
        TaskRun.objects.filter(id=self.task_run.id).update(
            github_api_read_access={"repositories": [{**scope, **changes[change]}]}
        )
        self.mint.reset_mock()
        self.mint.side_effect = self.response
        self.assertFalse(self.publish(initialize=False))
        self.mint.assert_not_called()
        self.assertIsNone(self.lookup())

    def test_withdrawn_repository_keeps_its_initial_identity_on_refresh(self) -> None:
        self.assertTrue(self.publish())
        TaskRun.objects.filter(id=self.task_run.id).update(
            github_api_read_access={"repositories": [self.access["repositories"][1]]}
        )
        self.assertTrue(self.publish(initialize=False))
        self.assertIsNone(self.lookup())
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=self.access)
        self.assertTrue(self.publish(initialize=False))
        self.assertIsNotNone(self.lookup())

    @parameterized.expand(
        [
            ("repositories", None),
            ("repositories", []),
            ("repositories", [{"id": 9, "full_name": "example/repo"}]),
            ("repositories", [{"id": 1, "full_name": "invalid-name"}]),
            ("repositories", [{"id": 1, "full_name": "example/.."}]),
            ("repositories", [{"id": 1, "full_name": "../repo"}]),
            ("repositories", [{"id": True, "full_name": "example/repo"}]),
            ("repositories", [{"id": 1, "full_name": "example/repo"}, {"id": 2, "full_name": "example/second"}]),
            ("permissions", None),
            ("permissions", {}),
            ("permissions", []),
            ("permissions", {"pull_requests": "write", "metadata": "read"}),
            ("permissions", {"pull_requests": "read", "metadata": "write"}),
            ("permissions", {"pull_requests": "read", "metadata": "read", "contents": "read"}),
        ]
    )
    def test_minted_scope_must_match_the_grant(self, field: str, returned: object) -> None:
        def changed(*args: object, **kwargs: object) -> MagicMock:
            response = self.response(*args, **kwargs)
            response.json.return_value[field] = returned
            return response

        self.mint.side_effect = changed
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish()
        self.assertIsNone(self.lookup())
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        self.assertEqual(self.registration.github_api_read_grant["credentials"], [])

    @parameterized.expand([("initialization", True), ("refresh", False)])
    def test_renamed_repository_does_not_prevent_other_credentials(self, _name: str, initialize: bool) -> None:
        if not initialize:
            self.assertTrue(self.publish())

        def renamed(*args: object, **kwargs: object) -> MagicMock:
            response = self.response(*args, **kwargs)
            if cast(dict[str, object], kwargs["json_body"])["repository_ids"] == [1]:
                response.json.return_value["repositories"] = [{"id": 1, "full_name": "example/renamed"}]
            return response

        self.mint.side_effect = renamed
        self.assertTrue(self.publish(initialize=initialize))
        self.assertIsNone(self.lookup())
        self.assertIsNotNone(self.lookup("example/second", "pull_request_files"))
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        self.assertNotIn("synthetic-api-repo-token", repr(self.registration.github_api_read_grant))

    def test_refresh_requires_an_initialized_ceiling(self) -> None:
        self.assertFalse(self.publish(initialize=False))
        self.assertIsNone(self.lookup())
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant_version)
        self.mint.assert_not_called()

    @parameterized.expand(
        [
            (change, initialize)
            for change in ("unchanged", "repository_id", "operation", "installation")
            for initialize in (False, True)
        ]
    )
    def test_failed_first_mint_preserves_initial_authority(self, change: str, initialize: bool) -> None:
        self.mint.side_effect = TimeoutError("synthetic mint unavailable")
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish()
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        self.assertEqual(self.registration.github_api_read_grant["credentials"], [])
        if change != "unchanged":
            self.change_authority(change)
        self.mint.side_effect = self.response
        self.assertEqual(self.publish(initialize=initialize), change == "unchanged")
        self.assertEqual(self.lookup() is not None, change == "unchanged")

    def test_failed_first_mint_records_withdrawal_before_scope_is_restored(self) -> None:
        def withdrawn(*args: object, **kwargs: object) -> MagicMock:
            self.change_authority("repository")
            raise TimeoutError("synthetic mint unavailable")

        self.mint.side_effect = withdrawn
        with self.assertRaises(GitHubGrantUnavailable):
            self.publish()
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant)
        self.assertIsNotNone(self.registration.github_api_read_grant_version)
        TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=self.access)
        self.mint.side_effect = self.response
        self.assertFalse(self.publish(initialize=False))
        self.assertIsNone(self.lookup())

    def test_initial_publication_refusal_retries_without_ordinary_refresh_enrolling(self) -> None:
        self.change_authority("integration_access")
        with self.assertRaises(GitHubGrantUnavailable):
            publish_agent_egress_github_grant(
                team_id=self.team.id,
                run_id=str(self.task_run.id),
                execution_id=str(self.execution_id),
                sandbox_id="sb-api-worker",
                initialize=True,
            )
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant_version)
        AccessControl.objects.filter(team=self.team, resource="integration").delete()
        self.assertFalse(self.publish(initialize=False))
        for _ in range(2):
            publish_agent_egress_github_grant(
                team_id=self.team.id,
                run_id=str(self.task_run.id),
                execution_id=str(self.execution_id),
                sandbox_id="sb-api-worker",
                initialize=True,
            )
        self.assertIsNotNone(self.lookup())

    @parameterized.expand(
        [("expired",), ("narrow",), ("integration_access",), ("expanded_repository",), ("expanded_operation",)]
    )
    def test_initialization_retry_rechecks_existing_credentials(self, change: str) -> None:
        self.assertTrue(self.publish())
        self.registration.refresh_from_db()
        version = self.registration.github_api_read_grant_version
        if change == "expired":
            payload = self.registration.github_api_read_grant
            for credential in payload["credentials"]:
                credential["expires_at"] = timezone.now().isoformat()
            AgentEgressRegistration.objects.for_team(self.team.id).filter(pk=self.registration.pk).update(
                github_api_read_grant=payload
            )
        else:
            self.change_authority(change)
        withdrawn = change in {"integration_access", "expanded_repository", "expanded_operation"}
        with self.assertRaises(GitHubGrantUnavailable) if withdrawn else nullcontext():
            publish_agent_egress_github_grant(
                team_id=self.team.id,
                run_id=str(self.task_run.id),
                execution_id=str(self.execution_id),
                sandbox_id="sb-api-worker",
                initialize=True,
            )
        self.registration.refresh_from_db()
        self.assertNotEqual(self.registration.github_api_read_grant_version, version)
        self.assertEqual(self.lookup() is not None, not withdrawn)
        self.assertEqual(self.lookup(operation="pull_request_list") is not None, change == "expired")
        if withdrawn:
            self.assertIsNone(self.registration.github_api_read_grant)
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=self.access)
            self.assertFalse(self.publish())
            self.assertIsNone(self.lookup())

    @parameterized.expand([("posthog/hedgebox",), ("posthog/.github",), ("example/release..archive",)])
    def test_api_access_uses_declared_repository_names(self, repository: str) -> None:
        owner = repository.split("/")[0]
        IntegrationManager.github.oauth.update(
            self.team.id,
            self.integration.id,
            config_patch={"account": {"name": owner, "type": "Organization"}},
        )
        repositories = [f"{owner}/other", repository]
        self.repositories = dict(enumerate(repositories, 1))
        TaskRun.objects.filter(id=self.task_run.id).update(
            github_api_read_access={
                "repositories": [
                    {"repository": name, "repository_id": index, "operations": ["pull_request_get"]}
                    for index, name in enumerate(repositories, 1)
                ]
            }
        )
        self.assertTrue(self.publish())
        self.assertTrue(self.publish(initialize=False))
        self.assertTrue(all(self.lookup(name) is not None for name in repositories))

    @parameterized.expand([("second",), ("all",)])
    def test_unavailable_repositories_recover_without_reviving_withdrawn_grants(self, unavailable: str) -> None:
        self.assertTrue(self.publish())

        def mint(*args: object, **kwargs: object) -> MagicMock:
            body = cast(dict[str, object], kwargs["json_body"])
            if unavailable == "all" or body["repository_ids"] == [2]:
                response = MagicMock(status_code=422)
                response.json.return_value = {"message": "Synthetic repository unavailable"}
                return response
            return self.response(*args, **kwargs)

        self.mint.side_effect = mint
        self.assertTrue(self.publish(initialize=False))
        self.assertEqual(self.lookup() is not None, unavailable != "all")
        self.assertIsNone(self.lookup("example/second", "pull_request_files"))
        self.registration.refresh_from_db()
        self.assertIsNotNone(self.registration.github_api_read_grant)

        self.mint.side_effect = self.response
        self.assertTrue(self.publish(initialize=False))
        self.assertIsNotNone(self.lookup())
        self.assertIsNotNone(self.lookup("example/second", "pull_request_files"))
        self.registration.refresh_from_db()
        self.grants.clear(
            team_id=self.team.id,
            run_id=self.task_run.id,
            execution_id=self.execution_id,
            version=self.registration.github_api_read_grant_version,
        )
        self.assertFalse(self.publish(initialize=False))
        self.assertIsNone(self.lookup())
        self.assertIsNone(self.lookup("example/second", "pull_request_files"))

    @parameterized.expand(
        [
            ("missing",),
            ("empty",),
            ("duplicate",),
            ("duplicate_id",),
            ("missing_id",),
            ("unknown_operation",),
            ("extra_field",),
            ("read_disabled",),
            ("legacy_delivery",),
            ("legacy_state",),
            ("integration_access",),
        ]
    )
    def test_publication_requires_explicit_valid_access(self, invalid: str) -> None:
        if invalid == "integration_access":
            self.change_authority("integration_access")
        elif invalid == "missing":
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=None)
        elif invalid == "legacy_state":
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=None)
            TaskRun.update_state_atomic(self.task_run.id, updates={"github_api_read_access": self.access})
        elif invalid == "legacy_delivery":
            TaskRun.update_state_atomic(self.task_run.id, updates={"agent_egress_git_reads": False})
        elif invalid == "read_disabled":
            TaskRun.update_state_atomic(self.task_run.id, updates={"github_read_access": False})
        else:
            scope = self.access["repositories"][0]
            access = {
                "empty": {"repositories": []},
                "duplicate": {"repositories": [scope, {**scope, "repository": "EXAMPLE/REPO"}]},
                "duplicate_id": {"repositories": [scope, {**scope, "repository": "example/another"}]},
                "missing_id": {
                    "repositories": [{key: value for key, value in scope.items() if key != "repository_id"}]
                },
                "unknown_operation": {"repositories": [{**scope, "operations": ["push"]}]},
                "extra_field": {"repositories": [scope], "all_repositories": True},
            }[invalid]
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=access)
        self.assertFalse(self.publish())
        self.mint.assert_not_called()
        self.assertIsNone(self.lookup())

    @parameterized.expand(
        [
            ("repository",),
            ("repository_id",),
            ("operation",),
            ("disconnect",),
            ("cancel",),
            ("actor",),
            ("integration_access",),
        ]
    )
    def test_access_loss_denies_reads_before_refresh(self, change: str) -> None:
        self.assertTrue(self.publish())
        self.change_authority(change)
        self.assertIsNone(self.lookup())

    def change_authority(self, change: str) -> None:
        if change == "repository":
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access={"repositories": []})
        elif change == "narrow":
            TaskRun.objects.filter(id=self.task_run.id).update(
                github_api_read_access={
                    "repositories": [{**self.access["repositories"][0], "operations": ["pull_request_get"]}]
                }
            )
        elif change in {"expanded_repository", "expanded_operation"}:
            repositories = [dict(scope) for scope in self.access["repositories"]]
            if change == "expanded_repository":
                repositories.append(
                    {"repository": "example/third", "repository_id": 3, "operations": ["pull_request_get"]}
                )
            else:
                repositories[0]["operations"] = [
                    *cast(list[str], repositories[0]["operations"]),
                    "pull_request_files",
                ]
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access={"repositories": repositories})
        elif change == "repository_id":
            scope = self.access["repositories"][0]
            TaskRun.objects.filter(id=self.task_run.id).update(
                github_api_read_access={"repositories": [{**scope, "repository_id": 3}]}
            )
        elif change == "operation":
            TaskRun.objects.filter(id=self.task_run.id).update(
                github_api_read_access={
                    "repositories": [
                        {"repository": "example/repo", "repository_id": 1, "operations": ["pull_request_files"]}
                    ]
                }
            )
        elif change == "disconnect":
            IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
        elif change == "installation":
            IntegrationManager.github.oauth.change_external_id(self.team.id, self.integration.id, "456")
        elif change == "cancel":
            TaskRun.update_state_atomic(self.task_run.id, updates={"cancel_requested_at": timezone.now().isoformat()})
        elif change == "actor":
            User.objects.filter(id=self.actor.id).update(is_active=False)
        elif change == "integration_access":
            AccessControl.objects.create(
                team=self.team, resource="integration", resource_id=str(self.integration.id), access_level="none"
            )
        elif change == "withdraw":
            self.registration.refresh_from_db()
            self.grants.clear(
                team_id=self.team.id,
                run_id=self.task_run.id,
                execution_id=self.execution_id,
                version=self.registration.github_api_read_grant_version,
            )

    @parameterized.expand(
        [
            ("repository",),
            ("repository_id",),
            ("operation",),
            ("narrow",),
            ("disconnect",),
            ("installation",),
            ("cancel",),
            ("withdraw",),
            ("integration_access",),
        ]
    )
    def test_authority_change_during_mint_cannot_publish(self, change: str) -> None:
        def changed(*args: object, **kwargs: object) -> MagicMock:
            if self.mint.call_count == 1:
                self.change_authority(change)
            return self.response(*args, **kwargs)

        self.mint.side_effect = changed
        if change == "narrow":
            with self.assertRaises(GitHubGrantUnavailable):
                self.publish()
        elif change in ("cancel", "withdraw"):
            with self.assertRaises((ValueError, GitHubGrantConflict)):
                self.publish()
        else:
            self.assertFalse(self.publish())
        self.assertIsNone(self.lookup())
        self.registration.refresh_from_db()
        if change in ("cancel", "narrow"):
            self.assertEqual(self.registration.github_api_read_grant["credentials"], [])
            self.assertEqual(self.registration.github_api_read_grant["initial_access"], self.access)
        else:
            self.assertIsNone(self.registration.github_api_read_grant)
        self.mint.side_effect = self.response
        self.assertEqual(self.publish(initialize=False), change == "narrow")
        self.assertEqual(self.lookup() is not None, change == "narrow")
        self.assertIsNone(self.lookup("example/second", "pull_request_files"))

    @parameterized.expand(
        [
            (scope, failure)
            for scope in ("unchanged", "narrow", "expanded_repository", "expanded_operation")
            for failure in ("mint", "write_key")
        ]
    )
    def test_mint_outage_preserves_only_still_authorized_credentials(self, scope: str, failure: str) -> None:
        self.assertTrue(self.publish())

        def failed_mint(*args: object, **kwargs: object) -> MagicMock:
            self.change_authority(scope)
            raise RuntimeError("synthetic-private-upstream-response")

        if failure == "write_key":
            self.change_authority(scope)
        self.mint.side_effect = failed_mint
        key_settings = (
            override_settings(ENCRYPTION_SALT_KEYS=[settings.DEFAULT_ENCRYPTION_SALT_KEY, "x" * 32])
            if failure == "write_key"
            else nullcontext()
        )
        with key_settings, capture_logs() as logs:
            publish_agent_egress_github_grant(
                team_id=self.team.id,
                run_id=str(self.task_run.id),
                execution_id=str(self.execution_id),
                sandbox_id="sb-api-worker",
            )
        self.assertIn(
            {
                "event": "agent_egress_github_refresh_failed",
                "team_id": self.team.id,
                "run_id": str(self.task_run.id),
                "error_type": "GitHubGrantUnavailable",
                "log_level": "warning",
            },
            logs,
        )
        self.assertNotIn("synthetic-private-upstream-response", repr(logs))
        self.assertEqual(self.lookup() is not None, scope == "unchanged")
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant is not None, scope == "unchanged")
        if scope != "unchanged":
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=self.access)
            self.mint.side_effect = self.response
            self.assertFalse(self.publish(initialize=False))
            self.assertIsNone(self.lookup())

    @parameterized.expand([("mint_succeeded",), ("mint_failed",), ("execution_replaced",)])
    def test_withdrawal_after_concurrent_publication_targets_only_the_original_execution(self, case: str) -> None:
        self.assertTrue(self.publish())
        original = self.registration

        def concurrent_publication(*args: object, **kwargs: object) -> MagicMock:
            self.mint.side_effect = self.response
            if case == "execution_replaced":
                self.change_authority("expanded_repository")
                self.repositories[3] = "example/third"
                previous_execution_id = self.execution_id
                self.execution_id = uuid4()
                self.registration = self.registry.register(
                    team_id=self.team.id,
                    run_id=self.task_run.id,
                    execution_id=self.execution_id,
                    actor_id=self.actor.id,
                    authority="run-b.egress.example.com",
                    relay_key_sha256="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    sandbox_id="sb-api-worker",
                    previous_execution_id=previous_execution_id,
                )
                self.assertTrue(self.publish())
            else:
                self.assertTrue(self.publish(initialize=False))
                self.change_authority("repository")
            if case == "mint_failed":
                raise TimeoutError("synthetic mint unavailable")
            return self.response(*args, **kwargs)

        self.mint.side_effect = concurrent_publication
        if case == "mint_failed":
            with self.assertRaises(GitHubGrantUnavailable):
                self.publish(initialize=False)
        else:
            self.assertFalse(self.publish(initialize=False))
        original.refresh_from_db()
        self.assertIsNone(original.github_api_read_grant)
        if case == "execution_replaced":
            self.assertIsNotNone(self.lookup("example/third"))
            self.assertTrue(self.publish(initialize=False))
        else:
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=self.access)
            self.assertFalse(self.publish(initialize=False))
            self.assertIsNone(self.lookup())

    @parameterized.expand([("foreign_sandbox",), ("suspended",), ("foreign_owner",)])
    def test_ineligible_installations_and_sandboxes_cannot_mint(self, mismatch: str) -> None:
        if mismatch == "foreign_sandbox":
            self.assertFalse(self.publish(sandbox_id="sb-other"))
        elif mismatch == "suspended":
            IntegrationManager.github.oauth.update(
                self.team.id,
                self.integration.id,
                config_patch={"installation_unavailable_since": "2026-11-24T12:00:00Z"},
            )
            self.assertFalse(self.publish())
        else:
            TaskRun.objects.filter(id=self.task_run.id).update(
                github_api_read_access={
                    "repositories": [
                        {"repository": "foreign/repo", "repository_id": 4, "operations": ["pull_request_get"]}
                    ]
                }
            )
            response = MagicMock(status_code=200)
            response.json.return_value = {"account": {"login": "example", "type": "Organization"}}
            self.mint.side_effect = None
            self.mint.return_value = response
            self.assertTrue(self.publish())
            self.assertIsNone(self.lookup("foreign/repo"))
            self.assertTrue(all(call.kwargs.get("method") != "POST" for call in self.mint.call_args_list))
            return
        self.mint.assert_not_called()
