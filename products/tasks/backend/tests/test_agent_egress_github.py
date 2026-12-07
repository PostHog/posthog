from collections.abc import Callable
from datetime import timedelta
from typing import ClassVar, TypedDict
from uuid import UUID, uuid4

import time_machine

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from parameterized import parameterized
from pydantic import ValidationError

from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models import Organization, OrganizationMembership, Team, User

from products.security.backend.tests.helpers import seed_rules
from products.tasks.backend.logic.services.agent_egress import AgentEgressRegistry
from products.tasks.backend.logic.services.agent_egress_git import AgentEgressGitGrants, GitReadCredential, GitReadGrant
from products.tasks.backend.logic.services.agent_egress_github import (
    AgentEgressGitHubGrants,
    GitHubApiReadCredential,
    GitHubGrantConflict,
    GitHubGrantInvalidCredential,
    GitHubGrantUnavailable,
    GitHubReadOperation,
    github_api_read_access,
)
from products.tasks.backend.models import AgentEgressRegistration, Task, TaskRun


class EgressScope(TypedDict):
    team_id: int
    run_id: UUID
    execution_id: UUID


@time_machine.travel("2026-11-12T12:00:00Z", tick=False)
class TestAgentEgressGitHubGrants(TestCase):
    team: ClassVar[Team]
    other_team: ClassVar[Team]
    actor: ClassVar[User]
    task_run: ClassVar[TaskRun]
    integration: ClassVar[IntegrationRecord]

    @classmethod
    def setUpTestData(cls) -> None:
        organization = Organization.objects.create(name="GitHub grant tests")
        cls.team = Team.objects.create(organization=organization)
        cls.other_team = Team.objects.create(organization=organization)
        cls.actor = User.objects.create(email="github-grants@example.com")
        OrganizationMembership.objects.create(organization=organization, user=cls.actor)
        cls.integration = IntegrationManager.github.oauth.create(cls.team.id, external_id="123", config={})
        task = Task.objects.create(team=cls.team, created_by=cls.actor, title="Read pull requests")
        cls.task_run = TaskRun.objects.create(
            team=cls.team,
            task=task,
            status=TaskRun.Status.IN_PROGRESS,
            github_api_read_access={
                "repositories": [
                    {"repository": repository, "repository_id": index, "operations": list(GitHubReadOperation)}
                    for index, repository in enumerate(("example/repo", "example/second"), 1)
                ]
            },
            state={
                "sandbox_id": "sb-github",
                "sandbox_backend": "modal",
                "github_read_access": True,
                "agent_egress_git_reads": True,
            },
        )

    def setUp(self) -> None:
        seed_rules()
        self.registry = AgentEgressRegistry(region="test-us")
        self.grants = AgentEgressGitHubGrants(region="test-us")
        self.scope: EgressScope = {"team_id": self.team.id, "run_id": self.task_run.id, "execution_id": uuid4()}
        self.registration = self.registry.register(
            **self.scope,
            actor_id=self.actor.id,
            authority="run-a.egress.example.com",
            relay_key_sha256="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            sandbox_id="sb-github",
        )
        self.credential = GitHubApiReadCredential(
            repository="example/repo",
            repository_id=1,
            integration_ref=self.integration.reference,
            installation_id=123,
            operations=(GitHubReadOperation.PULL_REQUEST_LIST, GitHubReadOperation.PULL_REQUEST_GET),
            token="synthetic-api-token",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        self.version = uuid4()

    def publish(self) -> None:
        self.grants.publish(
            integration_ref=self.integration.reference,
            installation_id=123,
            **self.scope,
            credentials=(self.credential,),
            version=self.version,
            previous_version=None,
        )

    def lookup(self) -> tuple[AgentEgressRegistration, GitHubApiReadCredential] | None:
        return self.grants.lookup(
            **self.scope, repository="example/repo", operation=GitHubReadOperation.PULL_REQUEST_GET
        )

    def test_api_credential_cannot_be_published_as_a_git_grant(self) -> None:
        with self.assertRaises(ValidationError):
            GitReadGrant.model_validate({"credentials": [self.credential]})

    @parameterized.expand(
        [("git_only",), ("repository",), ("operation",), ("team",), ("run",), ("execution",), ("region",)]
    )
    def test_api_reads_require_their_own_scoped_grant(self, mismatch: str) -> None:
        git = AgentEgressGitGrants(region="test-us")
        git_credential = GitReadCredential(
            repository=self.credential.repository,
            token="synthetic-git-token",
            expires_at=self.credential.expires_at,
        )
        git.publish(**self.scope, credential=git_credential, version=uuid4(), previous_version=None)
        if mismatch != "git_only":
            self.publish()
            current = self.lookup()
            assert current is not None
            self.assertEqual(current[1], self.credential)

        scope: EgressScope = {**self.scope}
        repository = "example/other" if mismatch == "repository" else self.credential.repository
        operation = (
            GitHubReadOperation.PULL_REQUEST_FILES if mismatch == "operation" else GitHubReadOperation.PULL_REQUEST_GET
        )
        if mismatch == "team":
            scope["team_id"] = self.other_team.id
        elif mismatch == "run":
            scope["run_id"] = uuid4()
        elif mismatch == "execution":
            scope["execution_id"] = uuid4()
        elif mismatch == "region":
            self.grants = AgentEgressGitHubGrants(region="other-region")
        self.assertIsNone(self.grants.lookup(**scope, repository=repository, operation=operation))
        self.assertIsNotNone(git.lookup(**self.scope, repository=self.credential.repository))

    def test_rotation_replaces_the_whole_set_and_fences_old_writers(self) -> None:
        other = self.credential.model_copy(update={"repository": "example/second", "repository_id": 2})
        self.grants.publish(
            integration_ref=self.integration.reference,
            installation_id=123,
            **self.scope,
            credentials=(other, self.credential),
            version=self.version,
            previous_version=None,
        )
        reordered = GitHubApiReadCredential(
            **{**self.credential.model_dump(), "operations": self.credential.operations[::-1]}
        )
        self.grants.publish(
            integration_ref=self.integration.reference,
            installation_id=123,
            **self.scope,
            credentials=(reordered, other),
            version=self.version,
            previous_version=None,
        )
        rotated = GitHubApiReadCredential(
            **{
                **self.credential.model_dump(),
                "token": "synthetic-rotated-token",
                "operations": (GitHubReadOperation.PULL_REQUEST_GET,),
            }
        )
        version = uuid4()
        self.grants.publish(
            integration_ref=self.integration.reference,
            installation_id=123,
            **self.scope,
            credentials=(rotated,),
            version=version,
            previous_version=self.version,
        )
        for stale_version in (uuid4(), version):
            with self.assertRaises(GitHubGrantConflict):
                self.grants.publish(
                    integration_ref=self.integration.reference,
                    installation_id=123,
                    **self.scope,
                    credentials=(self.credential,),
                    version=stale_version,
                    previous_version=self.version,
                )
        current = self.lookup()
        assert current is not None
        self.assertEqual(current[1], rotated)
        self.assertEqual(current[0].github_api_read_grant_version, version)
        self.assertIsNone(
            self.grants.lookup(
                **self.scope, repository=other.repository, operation=GitHubReadOperation.PULL_REQUEST_GET
            )
        )
        self.assertIsNone(
            self.grants.lookup(
                **self.scope, repository=rotated.repository, operation=GitHubReadOperation.PULL_REQUEST_LIST
            )
        )
        self.assertFalse(self.grants.clear(**self.scope, version=self.version))
        self.assertIsNotNone(self.lookup())

    @parameterized.expand([(False, False), (True, False), (False, True), (True, True)])
    def test_withdrawal_fences_inflight_publication(self, published: bool, use_tombstone_version: bool) -> None:
        if published:
            self.publish()
        previous_version = self.version if published else None
        self.assertTrue(self.grants.clear(**self.scope, version=previous_version))
        if use_tombstone_version:
            self.registration.refresh_from_db()
            previous_version = self.registration.github_api_read_grant_version
            self.credential = self.credential.model_copy(update={"repository_id": 3})
            TaskRun.objects.filter(id=self.task_run.id).update(
                github_api_read_access={
                    "repositories": [
                        {"repository": "example/repo", "repository_id": 3, "operations": list(GitHubReadOperation)}
                    ]
                }
            )
        self.assertIsNone(self.lookup())
        with self.assertRaises(GitHubGrantConflict):
            self.grants.publish(
                integration_ref=self.integration.reference,
                installation_id=123,
                **self.scope,
                credentials=(self.credential,),
                version=uuid4(),
                previous_version=previous_version,
            )
        if published:
            with self.assertRaises(GitHubGrantConflict):
                self.publish()

    @parameterized.expand(
        [
            ("revoked",),
            ("replacement",),
            ("sandbox",),
            ("cancelled",),
            ("terminal",),
            ("actor",),
            ("lease",),
            ("organization_inactive",),
            ("organization_deleting",),
        ]
    )
    def test_grants_follow_execution_authority(self, change: str) -> None:
        self.publish()
        if change == "revoked":
            self.registry.revoke(**self.scope, reason="cancelled")
        elif change == "replacement":
            self.registry.register(
                team_id=self.team.id,
                run_id=self.task_run.id,
                execution_id=uuid4(),
                previous_execution_id=self.registration.execution_id,
                actor_id=self.actor.id,
                authority=self.registration.authority,
                relay_key_sha256=self.registration.relay_key_sha256,
                sandbox_id="sb-github",
            )
        elif change == "sandbox":
            TaskRun.update_state_atomic(self.task_run.id, updates={"sandbox_id": "sb-replacement"})
        elif change == "cancelled":
            TaskRun.update_state_atomic(self.task_run.id, updates={"cancel_requested_at": timezone.now().isoformat()})
        elif change == "terminal":
            TaskRun.objects.filter(id=self.task_run.id, team_id=self.team.id).update(status=TaskRun.Status.COMPLETED)
        elif change == "actor":
            User.objects.filter(id=self.actor.id).update(is_active=False)
        elif change.startswith("organization_"):
            Organization.objects.filter(id=self.team.organization_id).update(
                is_active=change != "organization_inactive", is_pending_deletion=change == "organization_deleting"
            )
        else:
            AgentEgressRegistration.objects.for_team(self.team.id).filter(id=self.registration.id).update(
                lease_expires_at=timezone.now()
            )
        self.assertIsNone(self.lookup())
        with self.assertRaises(ValueError):
            self.grants.publish(
                integration_ref=self.integration.reference,
                installation_id=123,
                **self.scope,
                credentials=(self.credential,),
                version=uuid4(),
                previous_version=self.version,
            )
        if change in ("revoked", "replacement", "sandbox"):
            self.registration.refresh_from_db()
            self.assertIsNone(self.registration.github_api_read_grant)

    @parameterized.expand(
        [("cancelled",), ("terminal",), ("deleted",), ("actor",), ("api_access",), ("provider",), ("task_policy",)]
    )
    def test_authority_loss_during_grant_read_is_denied(self, change: str) -> None:
        self.publish()

        def end_run_before_grant_read(
            execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
        ) -> object:
            if sql.startswith("SELECT") and '"github_api_read_grant"' in sql:
                runs = TaskRun.objects.filter(id=self.task_run.id, team_id=self.team.id)
                if change == "cancelled":
                    runs.update(state={**self.task_run.state, "cancel_requested_at": timezone.now().isoformat()})
                elif change == "deleted":
                    Task.objects.filter(id=self.task_run.task_id).update(deleted=True)
                elif change == "actor":
                    User.objects.filter(id=self.actor.id).update(is_active=False)
                elif change == "provider":
                    Task.objects.filter(id=self.task_run.task_id).update(repository_integration_id=self.integration.id)
                elif change == "task_policy":
                    Task.objects.filter(id=self.task_run.task_id).update(options={"github_access": "none"})
                elif change == "api_access":
                    runs.update(github_api_read_access={"repositories": []})
                else:
                    runs.update(status=TaskRun.Status.COMPLETED)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(end_run_before_grant_read):
            self.assertIsNone(self.lookup())

    @parameterized.expand(
        [
            (change, before_mint)
            for change in ("missing", "repository", "repository_id", "operation", "disabled")
            for before_mint in (False, True)
        ]
    )
    def test_publication_cannot_expand_run_access(self, change: str, before_mint: bool) -> None:
        access = github_api_read_access(self.task_run)
        if change == "missing":
            TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=None)
        elif change == "disabled":
            TaskRun.update_state_atomic(self.task_run.id, updates={"github_read_access": False})
        else:
            TaskRun.objects.filter(id=self.task_run.id).update(
                github_api_read_access={
                    "repositories": [
                        {
                            "repository": "example/other" if change == "repository" else "example/repo",
                            "repository_id": 2 if change == "repository_id" else 1,
                            "operations": ["pull_request_get"] if change == "operation" else list(GitHubReadOperation),
                        }
                    ]
                }
            )
        with self.assertRaisesRegex(GitHubGrantInvalidCredential, "access has changed"):
            if before_mint:
                self.grants.publish(
                    **self.scope,
                    integration_ref=self.integration.reference,
                    installation_id=123,
                    credentials=(),
                    version=self.version,
                    previous_version=None,
                    expected_access=access,
                )
            else:
                self.publish()
        self.assertIsNone(self.lookup())
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant_version)

    @parameterized.expand([("disconnect",), ("reconnect",), ("installation",), ("unavailable",)])
    def test_grants_require_the_original_project_connection(self, change: str) -> None:
        self.publish()
        shared = IntegrationManager.github.oauth.create(self.other_team.id, external_id="123", config={})
        if change == "unavailable":
            IntegrationManager.github.oauth.update(
                self.team.id,
                self.integration.id,
                config_patch={"installation_unavailable_since": "2026-11-12T11:00:00Z"},
            )
        elif change == "installation":
            IntegrationManager.github.oauth.change_external_id(self.team.id, self.integration.id, "456")
        else:
            IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
            if change == "reconnect":
                IntegrationManager.github.oauth.create(self.team.id, external_id="123", config={})
        self.assertIsNone(self.lookup())
        self.assertEqual(IntegrationManager.github.oauth.get(self.other_team.id, shared.id).integration_id, "123")
        with self.assertRaises(GitHubGrantInvalidCredential):
            self.publish()

    @parameterized.expand([("team",), ("kind",), ("installation",), ("unresolved",)])
    def test_publication_requires_a_matching_project_connection(self, mismatch: str) -> None:
        if mismatch == "team":
            other = IntegrationManager.github.oauth.create(self.other_team.id, external_id="123", config={})
            self.credential = self.credential.model_copy(update={"integration_ref": other.reference})
        elif mismatch == "kind":
            other = IntegrationManager.slack.oauth.create(self.team.id, external_id="123", config={})
            self.credential = self.credential.model_copy(update={"integration_ref": other.reference})
        elif mismatch == "installation":
            self.credential = self.credential.model_copy(update={"installation_id": 456})
        else:
            self.credential = self.credential.model_copy(update={"integration_ref": str(uuid4())})
        with self.assertRaises(GitHubGrantInvalidCredential):
            self.publish()
        self.assertIsNone(self.lookup())

    @parameterized.expand([("credentials", False), ("empty", True)])
    def test_publication_cannot_replace_the_initial_repository_id(self, _name: str, empty: bool) -> None:
        self.grants.publish(
            integration_ref=self.integration.reference,
            installation_id=123,
            **self.scope,
            credentials=() if empty else (self.credential,),
            version=self.version,
            previous_version=None,
        )
        replacement = self.credential.model_copy(update={"repository_id": 3})
        TaskRun.objects.filter(id=self.task_run.id).update(
            github_api_read_access={
                "repositories": [
                    {"repository": "example/repo", "repository_id": 3, "operations": list(GitHubReadOperation)}
                ]
            }
        )
        with self.assertRaises(GitHubGrantInvalidCredential):
            self.grants.publish(
                integration_ref=self.integration.reference,
                installation_id=123,
                **self.scope,
                credentials=(replacement,),
                version=uuid4(),
                previous_version=self.version,
            )
        self.assertIsNone(self.lookup())

    @parameterized.expand([("connection",), ("installation",)])
    def test_publication_cannot_replace_the_initial_connection(self, change: str) -> None:
        self.publish()
        integration = self.integration
        installation_id = 123
        if change == "connection":
            IntegrationManager.github.oauth.delete(self.team.id, integration.id)
            integration = IntegrationManager.github.oauth.create(self.team.id, external_id="123", config={})
        else:
            installation_id = 456
            IntegrationManager.github.oauth.change_external_id(self.team.id, integration.id, "456")
        credential = self.credential.model_copy(
            update={"integration_ref": integration.reference, "installation_id": installation_id}
        )
        with self.assertRaises(GitHubGrantInvalidCredential):
            self.grants.publish(
                integration_ref=integration.reference,
                installation_id=installation_id,
                **self.scope,
                credentials=(credential,),
                version=uuid4(),
                previous_version=self.version,
            )
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.github_api_read_grant_version, self.version)

    def test_renewal_does_not_extend_credential_expiry(self) -> None:
        self.credential = self.credential.model_copy(update={"expires_at": timezone.now() + timedelta(seconds=20)})
        self.publish()
        with time_machine.travel(timezone.now() + timedelta(seconds=15), tick=False) as clock:
            self.registry.renew(**self.scope)
            clock.shift(timedelta(seconds=5))
            self.assertIsNotNone(self.registry.lookup(**self.scope))
            self.assertIsNone(self.lookup())
            with self.assertRaises(GitHubGrantInvalidCredential):
                self.grants.publish(
                    integration_ref=self.integration.reference,
                    installation_id=123,
                    **self.scope,
                    credentials=(self.credential,),
                    version=uuid4(),
                    previous_version=self.version,
                )

    @parameterized.expand([("duplicate",), ("oversized",), ("long_lived",), ("copied",)])
    def test_invalid_replacement_preserves_the_grant(self, invalid: str) -> None:
        self.publish()
        credentials: tuple[GitHubApiReadCredential, ...] = (self.credential,)
        if invalid == "duplicate":
            credentials = (self.credential, self.credential)
        elif invalid == "oversized":
            credentials = tuple(
                self.credential.model_copy(update={"repository": f"example/repo-{index}", "repository_id": index + 10})
                for index in range(11)
            )
        elif invalid == "copied":
            credentials = (self.credential.model_copy(update={"repository": "Example/Repo"}),)
        else:
            credentials = (self.credential.model_copy(update={"expires_at": timezone.now() + timedelta(hours=2)}),)
        with self.assertRaises(GitHubGrantInvalidCredential):
            self.grants.publish(
                integration_ref=self.integration.reference,
                installation_id=123,
                **self.scope,
                credentials=credentials,
                version=uuid4(),
                previous_version=self.version,
            )
        current = self.lookup()
        assert current is not None
        self.assertEqual(current[1], self.credential)

    @parameterized.expand([("registry",), ("run",)])
    def test_cleanup_retry_erases_old_worker_payload_without_rewriting_audit(self, caller: str) -> None:
        self.publish()
        self.registration.refresh_from_db()
        payload = self.registration.github_api_read_grant
        self.registry.revoke(**self.scope, revoked_by="first-worker", reason="cancelled")
        self.registration.refresh_from_db()
        audit = (self.registration.revoked_at, self.registration.revoked_by, self.registration.revocation_reason)
        AgentEgressRegistration.objects.for_team(self.team.id).filter(id=self.registration.id).update(
            github_api_read_grant=payload
        )
        if caller == "registry":
            self.assertFalse(self.registry.revoke(**self.scope, revoked_by="retry-worker", reason="cleanup"))
        else:
            self.assertEqual(TaskRun.revoke_agent_egress_registrations(self.task_run.id, reason="cleanup"), 0)
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.github_api_read_grant)
        self.assertEqual(
            (self.registration.revoked_at, self.registration.revoked_by, self.registration.revocation_reason), audit
        )

    def test_grants_are_encrypted_and_not_loaded_by_registry_reads(self) -> None:
        self.publish()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT github_api_read_grant FROM posthog_agent_egress_registration WHERE team_id = %s AND execution_id = %s",
                [self.team.id, self.registration.execution_id],
            )
            encrypted = cursor.fetchone()[0]
        self.assertNotIn("synthetic-api-token", encrypted)
        self.assertNotIn("example/repo", encrypted)
        self.assertNotIn("synthetic-api-token", repr(self.credential))
        self.task_run.refresh_from_db()
        self.assertNotIn("synthetic-api-token", str(self.task_run.state))
        for registration in (
            self.registry.lookup(**self.scope),
            self.registry.latest(team_id=self.team.id, run_id=self.task_run.id),
        ):
            assert registration is not None
            self.assertIn("github_api_read_grant", registration.get_deferred_fields())
        self.assertIsNone(
            AgentEgressGitGrants(region="test-us").lookup(**self.scope, repository=self.credential.repository)
        )

    def test_invalid_stored_grant_is_unavailable_without_exposing_credentials(self) -> None:
        self.publish()
        AgentEgressRegistration.objects.for_team(self.team.id).filter(id=self.registration.id).update(
            github_api_read_grant={"credentials": [{"token": "synthetic-api-token"}]}
        )
        with self.assertRaises(GitHubGrantUnavailable) as error:
            self.lookup()
        self.assertNotIn("synthetic-api-token", str(error.exception))


class TestGitHubApiReadCredential(SimpleTestCase):
    @parameterized.expand(
        [
            ("operations", ()),
            ("operations", ("pull_request_get", "pull_request_get")),
            ("operations", ("pull_request_write",)),
            ("operations", ("*",)),
            ("repository", "example/*"),
            ("repository", "../repo"),
            ("repository_id", 0),
            ("repository_id", True),
            ("repository_id", "1"),
            ("installation_id", 0),
            ("installation_id", True),
            ("installation_id", "123"),
            ("integration_ref", ""),
            ("integration_ref", "0123"),
            ("integration_ref", 123),
            ("token", "synthetic\r\nAuthorization: token"),
        ]
    )
    def test_invalid_credentials_are_rejected_without_exposing_tokens(self, field: str, value: object) -> None:
        payload = {
            "repository": "example/repo",
            "repository_id": 1,
            "integration_ref": "123",
            "installation_id": 123,
            "operations": ("pull_request_get",),
            "token": "synthetic-api-token",
            "expires_at": "2026-11-12T12:10:00Z",
            field: value,
        }
        with self.assertRaises(ValidationError) as error:
            GitHubApiReadCredential.model_validate(payload)
        self.assertNotIn("synthetic-api-token", str(error.exception))
